
from django.core.mail import send_mail
from project import settings
from rest_framework.response import Response
from rest_framework import status
from smtplib import SMTPException
import logging
from app import models
import json
import os
import tempfile
from io import BytesIO

from django.db import connection
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from jinja2 import Template as JinjaTemplate
import re
from datetime import datetime
import traceback
import qrcode
from datetime import timedelta
from django.utils import timezone
try:
    from weasyprint import HTML, CSS
except OSError:
    HTML = None
    CSS = None
import os,base64
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from jinja2 import Environment, ChainableUndefined



# -----------------------------------------------------------------
# Lenient Jinja rendering for report templates
# -----------------------------------------------------------------
class LenientUndefined(ChainableUndefined):
    """
    Undefined that never raises: attribute/item access chains, and
    calling it (e.g. ``{{ none_value.title() }}``) renders as empty.
    """

    def __call__(self, *args, **kwargs):
        return self


class DateStr(str):
    """
    A str that also supports ``.strftime()`` when it holds a parseable
    date / datetime, so templates calling ``value.strftime(...)`` on
    JSON/SQL string dates keep working. Renders exactly like the
    original string otherwise.
    """

    _FORMATS = (
        "%Y-%m-%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%m/%d/%Y",
    )

    def _to_datetime(self):
        text = self.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            pass
        for fmt in self._FORMATS:
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    def strftime(self, fmt):
        dt = self._to_datetime()
        return dt.strftime(fmt) if dt else str(self)


def _wrap_report_values(value):
    """Recursively wrap strings so templates can call .strftime() on them."""
    if isinstance(value, str) and not isinstance(value, DateStr):
        return DateStr(value)
    if isinstance(value, dict):
        return {k: _wrap_report_values(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_wrap_report_values(v) for v in value]
    return value


_report_jinja_env = Environment(undefined=LenientUndefined)


def render_report_html(html_content, context):
    """Render a report Jinja template without crashing on missing data."""
    safe_context = {
        key: _wrap_report_values(val) for key, val in context.items()
    }
    return _report_jinja_env.from_string(html_content or "").render(
        safe_context
    )


# paginate queryset generic function
def paginate_queryset(request, view, queryset, serializer_class):
    page = view.paginate_queryset(queryset)
    if page is not None:
        serializer = serializer_class(page, many=True, context={"request": request})
        return view.get_paginated_response(serializer.data)
    serializer = serializer_class(queryset, many=True, context={"request": request})
    return Response(serializer.data)



def _create_default_analysis_components(entry_analysis, analysis):
    from app import models

    components = list(
        analysis.components
        .select_related("unit", "custom_function")
        .prefetch_related("function_parameters")
    )
    entry_analysis.components.add(*components)

    component_to_sample_component = {}
    for component in components:
        sample_component, _ = models.SampleComponent.objects.get_or_create(
            entry_analysis=entry_analysis,
            component=component,
            defaults={
                "type": "Numeric" if component.calculated else component.type,
                "name": component.name,
                "unit": component.unit,
                "minimum": component.minimum,
                "maximum": component.maximum,
                "decimal_places": component.decimal_places,
                "rounding": component.rounding,
                "spec_limits": component.spec_limits,
                "description": component.description,
                "optional": component.optional,
                "calculated": component.calculated,
                "custom_function": component.custom_function,
                "acceptance_criteria": component.acceptance_criteria,
                "default_result": component.default_result,
            },
        )
        component_to_sample_component[component.id] = sample_component

    for component in components:
        if not component.calculated:
            continue

        sample_component = component_to_sample_component[component.id]
        for parameter in component.function_parameters.all():
            mapped_sample_component = component_to_sample_component.get(
                parameter.mapped_component_id
            )
            if mapped_sample_component:
                models.SampleComponentFunctionParameter.objects.get_or_create(
                    sample_component=sample_component,
                    parameter=parameter.parameter,
                    defaults={
                        "mapped_sample_component": mapped_sample_component
                    },
                )


def create_entry_analyses(
    entry,
    analysis_ids,
    product_id=None,
    default_component_analysis_ids=None,
):
    from app import models

    default_component_analysis_ids = set(default_component_analysis_ids or ())

    if not product_id:
        for analysis in models.Analysis.objects.filter(
            id__in=analysis_ids
        ):
            entry_analysis, _ = models.DynamicFormEntryAnalysis.objects.get_or_create(
                entry=entry,
                analysis=analysis
            )
            if analysis.id in default_component_analysis_ids:
                _create_default_analysis_components(entry_analysis, analysis)
        return

    # Get analyses in product display order
    product_analyses = (
        models.ProductSamplingGradeAnalysis.objects
        .filter(
            product_sampling_grade__product_id=product_id,
            analysis_id__in=analysis_ids
        )
        .select_related("analysis")
        .order_by("display_order")
    )

    for pa in product_analyses:
        analysis = pa.analysis

        ea, created = (
            models.DynamicFormEntryAnalysis.objects.get_or_create(
                entry=entry,
                analysis=analysis,
                defaults={
                    "display_order": pa.display_order
                }
            )
        )

        # Keep display order in sync
        if not created and ea.display_order != pa.display_order:
            ea.display_order = pa.display_order
            ea.save(update_fields=["display_order"])

        # ---------------------------------------------
        # GET PRODUCT SAMPLE COMPONENTS (TEMPLATE)
        # ---------------------------------------------
        product_components = (
            models.SampleComponent.objects.filter(
                product_sampling_grade_analyses=pa
            )
            .select_related("component", "custom_function")
            .prefetch_related("component__function_parameters")
            .distinct()
        )

        ea.components.set(
            product_components.values_list("component_id", flat=True)
        )

        old_to_new_map = {}
        component_to_new_map = {}

        # ---------------------------------------------
        # CLONE ALL SAMPLE COMPONENTS FIRST
        # ---------------------------------------------
        for comp in product_components:
            sc = models.SampleComponent.objects.create(
                entry_analysis=ea,
                component=comp.component,

                type="Numeric" if comp.calculated else comp.type,

                name=comp.name,
                unit=comp.unit,
                minimum=comp.minimum,
                maximum=comp.maximum,
                decimal_places=comp.decimal_places,
                rounding=comp.rounding,
                spec_limits=comp.spec_limits,
                description=comp.description,
                optional=comp.optional,
                calculated=comp.calculated,
                custom_function=comp.custom_function,
                acceptance_criteria=comp.acceptance_criteria,
            )

            # Template SampleComponent ID -> new SampleComponent
            old_to_new_map[comp.id] = sc

            # Component ID -> new SampleComponent
            component_to_new_map[comp.component_id] = sc

        # ---------------------------------------------
        # CLONE FUNCTION PARAMETERS AFTER ALL COMPONENTS
        # EXIST
        # ---------------------------------------------
        for comp in product_components:
            if not comp.calculated:
                continue

            new_sc = old_to_new_map.get(comp.id)
            if not new_sc:
                continue

            for param in comp.component.function_parameters.all():
                mapped_component_id = param.mapped_component_id

                if not mapped_component_id:
                    continue

                mapped_sc = component_to_new_map.get(
                    mapped_component_id
                )

                if not mapped_sc:
                    continue

                models.SampleComponentFunctionParameter.objects.update_or_create(
                    sample_component=new_sc,
                    parameter=param.parameter,
                    defaults={
                        "mapped_sample_component": mapped_sc
                    }
                )

    for analysis in models.Analysis.objects.filter(
        id__in=default_component_analysis_ids
    ):
        entry_analysis, _ = models.DynamicFormEntryAnalysis.objects.get_or_create(
            entry=entry,
            analysis=analysis,
        )
        _create_default_analysis_components(entry_analysis, analysis)
             

def get_packaging_material_grammage_analysis_ids(product_type, product_id=None):
    from app import models

    if product_type in (None, ""):
        return set()

    product_type = str(product_type).strip()
    if product_type.isdigit():
        product_type = (
            models.Value.objects
            .filter(pk=int(product_type))
            .values_list("value", flat=True)
            .first()
            or product_type
        )

    product_type_code = product_type.upper().replace(" ", "_")
    if product_type_code not in {
        "PACKAGING_MATERIAL",
        "PACKAGING_MATERIALS",
    }:
        return set()

    grammage_analyses = list(
        models.Analysis.objects
        .filter(name__icontains="grammage")
        .values_list("id", "name")
    )
    grammage_analysis_ids = {
        analysis_id for analysis_id, _ in grammage_analyses
    }
    if product_id and models.ProductSamplingGradeAnalysis.objects.filter(
        product_sampling_grade__product_id=product_id,
        analysis_id__in=grammage_analysis_ids,
    ).exists():
        return set()

    if not product_id:
        return grammage_analysis_ids

    product_name = (
        models.Product.objects
        .filter(pk=product_id)
        .values_list("name", flat=True)
        .first()
        or ""
    )
    linked_analysis_names = models.ProductSamplingGradeAnalysis.objects.filter(
        product_sampling_grade__product_id=product_id
    ).values_list("analysis__name", flat=True)
    product_context = " ".join(
        [product_name, *linked_analysis_names]
    ).casefold()

    matching_analysis_ids = set()
    for analysis_id, analysis_name in grammage_analyses:
        descriptor = analysis_name.casefold().split(
            "grammage", 1
        )[-1].strip(" -_")
        if descriptor and descriptor in product_context:
            matching_analysis_ids.add(analysis_id)

    return matching_analysis_ids or grammage_analysis_ids


# def create_entry_analyses(entry, analysis_ids):
#     from app import models

#     for analysis in models.Analysis.objects.filter(id__in=analysis_ids):

#         ea, _ = models.DynamicFormEntryAnalysis.objects.get_or_create(
#             entry=entry,
#             analysis=analysis
#         )

#         # ---------------------------------------------------
#         # STEP 1: GET PRODUCT SAMPLE COMPONENTS ONLY
#         # ---------------------------------------------------
#         product_components = models.SampleComponent.objects.filter(
#             product_sampling_grade_analyses__analysis=analysis
#         ).distinct()

#         # ---------------------------------------------------
#         # STEP 2: LINK TO ENTRY (NO CREATION)
#         # ---------------------------------------------------
#         ea.sample_components.set(product_components)

#         # also keep old structure consistent (if needed for frontend)
#         ea.components.set(
#             product_components.values_list("component", flat=True)
#         )

#         old_to_new_map = {
#             sc.component_id: sc for sc in product_components
#         }

#         for sc in product_components:
#             comp = sc.component
#             if not comp or not comp.calculated:
#                 continue

#             for param in comp.function_parameters.all():
#                 mapped_sc = old_to_new_map.get(param.mapped_component.id)

#                 if mapped_sc:
#                     models.SampleComponentFunctionParameter.objects.get_or_create(
#                         sample_component=sc,
#                         parameter=param.parameter,
#                         mapped_sample_component=mapped_sc
#                     )


def update_status_with_history(entry, new_status, user,reason=None):
    """
    Centralized status update with history creation.
    Only creates history if status actually changes.
    """
    if entry.status != new_status:
        old_status = entry.status
        entry.status = new_status
        entry.save(update_fields=["status"])

        models.StatusHistory.objects.create(
            entry=entry,
            old_status=old_status,
            new_status=new_status,
            updated_by=user,
            reason=reason
        )



def generate_report(template_id, sample_id, request):
    temp_path = None
    report = None

    try:
        template_obj = models.QueryReportTemplate.objects.get(
            id=template_id
        )

        entry = models.DynamicFormEntry.objects.get(id=sample_id)

        params = {"sample_id": int(sample_id)}

        # Execute SQL
        with connection.cursor() as cursor:
            cursor.execute(template_obj.sql_query, params)

            columns = [col[0] for col in cursor.description]

            result = [
                dict(zip(columns, row))
                for row in cursor.fetchall()
            ]

        if not result:
            print(f"No report data found for entry {sample_id}")
            return None

        # Parse JSON
        parsed_data = {}

        if "data" in result[0]:
            raw_data = result[0]["data"]

            try:
                if isinstance(raw_data, str):
                    parsed_data = json.loads(raw_data)
                elif isinstance(raw_data, dict):
                    parsed_data = raw_data
            except (ValueError, TypeError) as e:
                print(f"JSON parsing error: {e}")

        # Get existing report or create new one
        report, created = models.GeneratedReport.objects.get_or_create(
            sample=entry,
            template=template_obj
        )

        context_data = {
            "rows": result,
            "entry": entry,
            "data": parsed_data,
            "sample_text_id": entry.sample_text_id,
            "created_at": entry.created_at,
            "report_number": report.id,
        }

        # Render Jinja HTML
        html_content = template_obj.jinja_html_content or ""
        css_content = template_obj.css_content or ""

        rendered_html = render_report_html(html_content, context_data)

        # Add report number
        report_html = f"""
        <div class="report-number">
            Report No: {report.id}
        </div>
        """

        import re

        if re.search(r"</body\s*>", rendered_html, re.IGNORECASE):
            rendered_html = re.sub(
                r"</body\s*>",
                report_html + "</body>",
                rendered_html,
                count=1,
                flags=re.IGNORECASE
            )
        else:
            rendered_html += report_html

        # Default CSS
        default_css = """
        .report-number {
            position: fixed;
            top: 5px;
            right: 5px;
            font-size: 10px;
            font-weight: bold;
        }
        """

        combined_css = f"""
        {css_content}

        {default_css}
        """

        # Create temporary PDF file
        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".pdf"
        ) as temp_pdf:
            temp_path = temp_pdf.name

        # Generate PDF only once
        html_document = HTML(
            string=rendered_html,
            base_url=request.build_absolute_uri("/")
        )

        html_document.write_pdf(
            target=temp_path,
            stylesheets=[
                CSS(string=combined_css)
            ]
        )

        # Save PDF
        with open(temp_path, "rb") as f:
            file_content = ContentFile(f.read())

        pdf_filename = f"{template_obj.name}_entry_{sample_id}.pdf"

        pdf_path = default_storage.save(
            f"reports/{pdf_filename}",
            file_content
        )

        pdf_url = default_storage.url(pdf_path)

        # Update existing report
        report.pdf_url = pdf_url

        report.save(update_fields=["pdf_url"])

        print(
            f"[REPORT SUCCESS] Entry {sample_id}, "
            f"Template: {template_obj.name}, URL: {pdf_url}"
        )

        return pdf_url

    except Exception as e:
        import traceback

        print(
            f"[REPORT ERROR] Entry {sample_id}, "
            f"Template {template_id}: {str(e)}"
        )

        traceback.print_exc()

        return None

    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


import csv
IGNORE_COLUMNS = {
    "#",
    "Sample Set Id",
    "Result Set Id",
    "SampleName",
    "Name",
}
import re
IGNORE_COLUMNS = {
    "#",
    "Sample Set Id",
    "Result Set Id",
    "SampleName",
    "Name",
}


def clean(value):
    if value is None:
        return ""
    return str(value).strip().strip("'").strip('"')


def parse_line(line):
    return [clean(x) for x in re.findall(r"'([^']*)'", line)]


def import_component_summary(file_path):
    """
    Reads Component Summary Blend table dynamically and stores
    each analysis/result as a separate database row.
    """

    with open(file_path, "r", encoding="cp1252") as f:
        rows = [parse_line(line) for line in f if line.strip()]

    header_index = None
    headers = None

    signoff_datetime = None

    # -------------------------------------------------
    # Find first Sign Off date
    # -------------------------------------------------
    for i, row in enumerate(rows):

        if "Full Name" in row and "Date" in row:

            for data_row in rows[i + 1:]:

                if not data_row:
                    continue

                if data_row[0] == "Result Sign Off":
                    break

                if len(data_row) >= 6:

                    date_string = data_row[-1]

                    if date_string:

                        try:
                            date_string = date_string.replace(" +03", "")

                            signoff_datetime = datetime.strptime(
                                date_string,
                                "%m/%d/%Y %I:%M:%S %p",
                            )

                            break

                        except Exception:
                            pass

            break

    # -------------------------------------------------
    # Find Blend header
    # -------------------------------------------------
    for i, row in enumerate(rows):

        if (
            "Sample Set Id" in row
            and "SampleName" in row
            and "Result Set Id" in row
        ):
            header_index = i
            headers = row
            break

    if headers is None:
        raise Exception("Component Summary Blend table not found.")

    analysis_columns = [
        h
        for h in headers
        if h and h not in IGNORE_COLUMNS
    ]

    print("Detected Analyses:", analysis_columns)

    data_start = header_index + 2

    for row in rows[data_start:]:

        if not row:
            continue

        first = row[0]

        if first in {
            "Min",
            "Max",
            "Mean",
            "% RSD",
            "Result Sign Off",
        }:
            break

        if not first.isdigit():
            continue

        if len(row) > len(headers):
            row = row[: len(headers)]

        if len(row) < len(headers):
            row.extend([""] * (len(headers) - len(row)))

        data = dict(zip(headers, row))

        sample_id = data.get("Sample Set Id", "")
        product_name = data.get("SampleName", "")

        for analysis in analysis_columns:

            result = data.get(analysis, "").strip()

            if result == "":
                continue

            models.SampleAnalysisResult.objects.create(
                sample_id=sample_id,
                product_name=product_name,
                analysis_name=analysis,
                result=result,
                unit=None,
                time=signoff_datetime,
            )

    print("Import Completed.")




IGNORE_POUCH_COLUMNS = {
    "Pouch Number",
    "Status",
    "Processing Start Time",
    "Processing End Time",
}


def clean_pouch(value):
    if value is None:
        return ""
    return str(value).strip().strip('"').strip("'")


def import_pouch_report(file_path):
    """
    Import pouch report.
    Stores only Mean values for each analysis.
    """

    # -------------------------------------
    # Detect delimiter automatically
    # -------------------------------------
    with open(file_path, "r", encoding="cp1252", newline="") as f:

        sample = f.read(4096)
        f.seek(0)

        try:
            dialect = csv.Sniffer().sniff(
                sample,
                delimiters=",;\t",
            )
        except csv.Error:
            dialect = csv.excel

        rows = list(csv.reader(f, dialect))

    print("First 10 rows:")
    for i, row in enumerate(rows[:10]):
        print(i, row)

    sample_id = None
    product_name = None
    processed_time = None

    header_index = None
    headers = None

    # -------------------------------------
    # Read report metadata
    # -------------------------------------
    for i, row in enumerate(rows):

        row = [clean_pouch(x) for x in row]

        if row and row[0] == "Sample ID":

            if i + 1 < len(rows):

                values = [clean_pouch(x) for x in rows[i + 1]]

                if len(values) > 0:
                    sample_id = values[0]

                if len(values) > 4:
                    product_name = values[4]

                if len(values) > 8:
                    processed_time = values[8]

        if "Pouch Number" in row:
            header_index = i
            headers = row
            break

    if header_index is None:
        raise Exception("Pouch table not found.")

    analysis_columns = [
        h for h in headers
        if h and h not in IGNORE_POUCH_COLUMNS
    ]

    print("Detected Analyses:", analysis_columns)

    processed_datetime = None

    if processed_time:
        try:
            processed_datetime = datetime.strptime(
                processed_time,
                "%d/%m/%Y %H:%M:%S",
            )
        except Exception:
            pass

    # -------------------------------------
    # Find Mean row
    # -------------------------------------
    mean_row = None

    for row in rows[header_index + 1:]:

        row = [clean_pouch(x) for x in row]

        if len(row) < len(headers):
            row.extend([""] * (len(headers) - len(row)))

        # Mean row has "Mean" in column index 3
        if len(row) > 3 and row[3].strip().lower() == "mean":
            mean_row = dict(zip(headers, row))
            break

    if mean_row is None:
        raise Exception("Mean row not found.")

    # -------------------------------------
    # Save one record per analysis
    # -------------------------------------
    for analysis in analysis_columns:

        value = mean_row.get(analysis)

        if value in ("", None):
            continue

        models.SampleAnalysisResult.objects.create(
            sample_id=sample_id,
            product_name=product_name,
            analysis_name=analysis,
            result=value,
            unit=None,
            time=processed_datetime,
        )

    print("Pouch Report Imported Successfully.")


import pandas as pd
def to_float(value):
    try:
        return float(value)
    except:
        return None
    
def normalize(col):
    if not col:
        return ""
    return str(col).strip().lower()

def get_product(product_name):
    if not product_name:
        return None

    return models.Product.objects.filter(
        name__iexact=str(product_name).strip()
    ).first()

# ----------------------------------
# FIELD AUTO-FILL RULES (configured per SampleField.auto_fill)
# ----------------------------------
# Rule shape (stored on the target field, managed from the Sample Form builder):
#   {"type": "date_offset", "source_field": "Manufacturing Date",
#    "years": 1, "months": 0, "days": 0, "editable": true}
# editable=true  -> value is pre-filled but the user may override it
# editable=false -> value is always computed (FE should render it read-only)
AUTO_FILL_TYPES = {
    "date_offset": "Date = another date field + years/months/days",
}
DATE_OFFSET_UNITS = ("years", "months", "days")


def validate_auto_fill_rule(rule, target_name, form_fields):
    """Return an error string, or None if the rule is valid.

    form_fields: {field_name: field_property} for all fields of the same form.
    """
    if not isinstance(rule, dict):
        return "auto_fill must be an object."
    if rule.get("type") not in AUTO_FILL_TYPES:
        return f"auto_fill.type must be one of: {', '.join(AUTO_FILL_TYPES)}."

    source = rule.get("source_field")
    if not source or source not in form_fields:
        return f"auto_fill.source_field '{source}' is not a field of this form."
    if source == target_name:
        return "auto_fill.source_field cannot be the field itself."

    if rule["type"] == "date_offset":
        date_props = ("date", "date_time")
        if form_fields.get(target_name) not in date_props or form_fields.get(source) not in date_props:
            return "date_offset can only be used between date fields."
        for unit in DATE_OFFSET_UNITS:
            if not isinstance(rule.get(unit, 0), int):
                return f"auto_fill.{unit} must be an integer."
        if not any(rule.get(unit) for unit in DATE_OFFSET_UNITS):
            return "date_offset needs at least one of years, months or days."
    if not isinstance(rule.get("editable", True), bool):
        return "auto_fill.editable must be true or false."
    return None


def compute_auto_fill(rule, source_value):
    """Compute the target value from the source value, or None if not possible."""
    if source_value in (None, ""):
        return None
    if rule.get("type") == "date_offset":
        from dateutil.relativedelta import relativedelta
        try:
            if hasattr(source_value, "year"):
                base = source_value
            else:
                base = datetime.strptime(str(source_value).strip()[:10], "%Y-%m-%d")
        except ValueError:
            return None
        # relativedelta clamps month ends: 29 Feb + 1 year -> 28 Feb
        result = base + relativedelta(**{u: rule.get(u, 0) for u in DATE_OFFSET_UNITS})
        return result.strftime("%Y-%m-%d")
    return None


def apply_auto_fill(fields, data, old_data=None):
    """Apply every field's auto_fill rule to `data` (in place) and return it.

    fields:   the form's SampleField objects (in form order).
    old_data: previous entry data on update, None on create.

    A computed value is written when the rule is not editable, when the target
    is empty, or (on update) when the source changed and the user left the
    target untouched.
    """
    for field in fields:
        rule = field.auto_fill
        if not rule:
            continue
        target, source = field.field_name, rule.get("source_field")
        value = compute_auto_fill(rule, data.get(source))
        if value is None:
            continue

        source_changed = old_data is not None and data.get(source) != old_data.get(source)
        target_untouched = old_data is not None and data.get(target) == old_data.get(target)

        if (
            not rule.get("editable", True)
            or not data.get(target)
            or (source_changed and target_untouched)
        ):
            data[target] = value
    return data


def build_entry_data(row, product):

    clean_data = {}

    # Product ID
    if product:
        clean_data["Product"] = product.id
        clean_data["Product Type"] = product.product_type

    # Batch
    clean_data["Batch Number"] = row.get("Batch#") or row.get("Batch Number")

    # Date fix (IMPORTANT)
    date_val = row.get("Date")
    clean_data["Manufacturing Date"] = (
        date_val.strftime("%Y-%m-%d") if hasattr(date_val, "strftime") else str(date_val)
    )

    return clean_data


def process_excel_file(file, user, sample_form):

    sheets = pd.read_excel(file, sheet_name=None)
    form_fields = list(sample_form.fields.all())

    all_entries = []

    for sheet_name, df in sheets.items():

        df.columns = [str(c).strip() for c in df.columns]
        df = df.fillna("")

        for _, row in df.iterrows():

            product_name = row.get("Product Name")
            product = get_product(product_name)

            entry = models.DynamicFormEntry.objects.create(
                form=sample_form,
                data={},
                logged_by=user
            )

            # -------------------------
            # CLEAN DATA BUILD
            # -------------------------
            clean_data = build_entry_data(row, product)
            apply_auto_fill(form_fields, clean_data)

            entry.data = clean_data
            entry.save()

            # -------------------------
            # ANALYSIS PROCESSING
            # -------------------------
            handle_analyses(entry, row)

            all_entries.append({
                "entry_id": entry.id,
                "data": clean_data
            })

    return {"created_entries": all_entries}

def handle_analyses(entry, row):

    analysis_cache = {}

    for column, value in row.items():

        col = str(column).strip()

        if col in ["Sr.", "Product Name", "Batch#", "Date"]:
            continue

        if not col:
            continue

        analysis = models.Analysis.objects.filter(name__iexact=col).first()

        if not analysis:
            continue

        if analysis.id not in analysis_cache:
            entry.analyses.add(analysis)

            entry_analysis, _ = models.DynamicFormEntryAnalysis.objects.get_or_create(
                entry=entry,
                analysis=analysis
            )

            analysis_cache[analysis.id] = entry_analysis
        else:
            entry_analysis = analysis_cache[analysis.id]

        # -------------------------
        # COMPONENTS
        # -------------------------
        for component in analysis.components.all():

            sample_component = models.SampleComponent.objects.create(
                entry_analysis=entry_analysis,
                component=component,
                name=component.name,
                type=component.type,
                unit=component.unit,
                minimum=component.minimum,
                maximum=component.maximum,
                decimal_places=component.decimal_places,
                rounding=component.rounding,
                spec_limits=component.spec_limits,
                optional=component.optional,
                calculated=component.calculated,
                default_result=component.default_result,
                acceptance_criteria=component.acceptance_criteria,
            )

            numeric = to_float(value)
            text_value = value if value != "" else None

            models.ComponentResult.objects.create(
                entry=entry,
                sample_component=sample_component,
                value=str(text_value),
                numeric_value=numeric
            )





def generate_qc_label(request, sample_id, inspection):
    try:
        sample = models.DynamicFormEntry.objects.get(id=sample_id)

        logo_path = os.path.join(
            settings.BASE_DIR,
            "static",
            "images",
            "badciel.png"
        )

        html = f"""
        <!DOCTYPE html>
        <html>
        <head>

        <style>

        @page {{
            size:A4;
            margin:15mm;
        }}

        body {{
            font-family: Arial, Helvetica, sans-serif;
            border:4px solid black;
            padding:25px;
            height:95%;
            position:relative;
        }}

        .header {{
            display:flex;
            align-items:center;
        }}

        .logo {{
            width:120px;
        }}

        .title {{
            flex:1;
            text-align:center;
            font-size:34px;
            font-weight:bold;
            margin-right:100px;
        }}

        .field {{
            border:2px solid black;
            margin-top:30px;
            padding:8px;
            font-size:22px;
        }}

        .field-small {{
            width:80%;
        }}

        .footer {{
            position:absolute;
            bottom:30px;
            right:30px;
            border:2px solid black;
            padding:8px 18px;
            font-size:20px;
        }}

        </style>

        </head>

        <body>

        <div class="header">

            <img src="file://{logo_path}" class="logo">

            <div class="title">
                QC SAMPLED
            </div>

        </div>

        <div class="field">
            Materials name :
            <b>{inspection.material.name if inspection.material else ""}</b>
        </div>

        <div class="field">
            Batch Number :
            <b>{inspection.vendor_lot_number or ""}</b>
        </div>

        <div class="field">
            Container No :
            <b>{inspection.number_of_containers_to_be_opened or ""}</b>
        </div>

        <div class="field">
            Sampled Quantity :
            <b>{inspection.sampled_quantity or ""}</b>
        </div>

        <div class="field">
            Sampled By :
            <b>{inspection.sampled_by or inspection.checked_by or ""}</b>
        </div>

        <div class="field field-small">
            Sign / Date :
            <b>{inspection.checked_sign_date or ""}</b>
        </div>

        <div class="footer">
            BC-GRC-IMS-SOP-25-F-07
        </div>

        </body>

        </html>
        """

        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as pdf:
            temp_path = pdf.name

        HTML(
            string=html,
            base_url=request.build_absolute_uri("/")
        ).write_pdf(
            target=temp_path
        )

        filename = (
            f"QC_LABEL_{inspection.inspection_sheet_no}.pdf"
        )

        with open(temp_path, "rb") as f:
            pdf_path = default_storage.save(
                f"qc_labels/{filename}",
                ContentFile(f.read())
            )

        pdf_url = default_storage.url(pdf_path)

        os.remove(temp_path)

        return pdf_url

    except Exception:
        traceback.print_exc()
        raise



def process_inspection( inspection, request):
        """
        Create sample and IMS report if decision is accepted/partial.
        Safe to call multiple times.
        """

        if inspection.decision not in ["accepted", "partial"]:
            return

        sample_id = create_sample_from_inspection(
            inspection,
            request.user
        )

        if sample_id:
            if not inspection.qc_label_url:
                pdf_url = generate_qc_label(
                    request,
                    sample_id,
                    inspection
                )

                inspection.qc_label_url = pdf_url
                inspection.save(update_fields=["qc_label_url"])

        return sample_id

        # generated_report_url = None

        # if sample_id:
        #     report = generate_ims_report(request, sample_id)

        #     if report:
        #         generated_report_url = report.pdf_url

        #         inspection.generated_report_url = generated_report_url
        #         inspection.save(update_fields=["generated_report_url"])

            # TODO
            # generate sample label
            # generate inspection label

        # return sample_id


def _grn_key(sample_form):
    """Use the form's own GRN field name if it has one, else "GRN Number"."""
    for field in sample_form.fields.all():
        if field.field_name.strip().lower() in ("grn number", "grn no", "grn no.", "grn"):
            return field.field_name
    return "GRN Number"


def create_sample_from_inspection(inspection, user):
    try:

        existing_entry = models.DynamicFormEntry.objects.filter(
            inspection=inspection
        ).first()

        if existing_entry:
            data = existing_entry.data or {}
            grn_key = _grn_key(existing_entry.form)
            if data.get(grn_key) != inspection.grn_number:
                data[grn_key] = inspection.grn_number
                existing_entry.data = data
                existing_entry.save(update_fields=["data"])
            return existing_entry.id

        sample_form = models.SampleForm.objects.filter(
            sample_name__icontains="DZRT"
        ).first()

        if not sample_form:
            raise ValueError("SampleForm containing 'DZRT' not found.")

        entry = models.DynamicFormEntry.objects.create(
            form=sample_form,
            data={},
            logged_by=user,
            inspection=inspection
        )

        clean_data = {}
        auto_analysis_ids = set()

        product = inspection.material
        product_id = product.id if product else None

        today = timezone.now().date()
        expiry = today + timedelta(days=30)

        for field in sample_form.fields.all():

            name = field.field_name.strip().lower()

            if (
                field.field_property == "link_to_table"
                and field.link_to_table == "app_product"
            ):

                clean_data[field.field_name] = product_id

                if product_id:
                    analysis_ids = (
                        models.ProductSamplingGradeAnalysis.objects
                        .filter(
                            product_sampling_grade__product_id=product_id
                        )
                        .values_list("analysis_id", flat=True)
                        .distinct()
                    )

                    auto_analysis_ids.update(analysis_ids)

            elif name == "product type":
                clean_data[field.field_name] = inspection.material_type

            elif name == "batch number":
                clean_data[field.field_name] = inspection.vendor_lot_number

            elif name == "manufacturing date":
                manufacturing_date = inspection.manufacturing_actual_date

                clean_data[field.field_name] = (
                    manufacturing_date.isoformat()
                    if manufacturing_date
                    else None
                )

            elif name == "expiry date":
                expiry_date = inspection.expiry_actual_date

                clean_data[field.field_name] = (
                    expiry_date.isoformat()
                    if expiry_date
                    else None
                )

            else:
                clean_data[field.field_name] = None

        # Inspection samples always carry the GRN number in data
        clean_data[_grn_key(sample_form)] = inspection.grn_number

        apply_auto_fill(sample_form.fields.all(), clean_data)
        product_type = inspection.material_type
        if product_type in (None, "") and product:
            product_type = product.product_type
        packaging_grammage_analysis_ids = (
            get_packaging_material_grammage_analysis_ids(
                product_type,
                product_id=product_id,
            )
        )
        auto_analysis_ids.update(packaging_grammage_analysis_ids)

        entry.data = clean_data
        entry.save()

        if auto_analysis_ids:
            entry.analyses.set(
                models.Analysis.objects.filter(
                    id__in=auto_analysis_ids
                )
            )

            create_entry_analyses(
                entry,
                auto_analysis_ids,
                product_id,
                default_component_analysis_ids=packaging_grammage_analysis_ids,
            )

        return entry.id

    except Exception:
        traceback.print_exc()
        raise

    
def generate_ims_report( request, sample_id):
    try:
        sample = models.DynamicFormEntry.objects.get(id=sample_id)

        # IMS Template
        template = models.QueryReportTemplate.objects.get(
            name__iexact="ims"
        )

        # Execute SQL
        result = execute_query(
            template.sql_query,
            {"sample_id": int(sample_id)}
        )

        if not result:
            raise Exception("No data returned from SQL.")

        parsed_data = {}

        if "data" in result[0]:
            try:
                parsed_data = json.loads(result[0]["data"])
            except Exception:
                parsed_data = {}

        report = models.GeneratedReport.objects.create(
            sample=sample,
            template=template
        )

        context = {
            "rows": result,
            "entry": sample,
            "data": parsed_data,
            "sample_text_id": sample.sample_text_id,
            "created_at": sample.created_at,
            "report_number": report.id,
        }

        # QR Code
        qr_url = (
            f"{settings.FRONTEND_BASE_URL}/sample-details/{sample_id}"
        )

        qr = qrcode.QRCode(box_size=3, border=1)
        qr.add_data(qr_url)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")

        buffer = BytesIO()
        img.save(buffer, format="PNG")

        context["qr_code"] = (
            "data:image/png;base64,"
            + base64.b64encode(buffer.getvalue()).decode()
        )

        context["sample_url"] = qr_url

        rendered_html = render_report_html(
            template.jinja_html_content, context
        )

        default_css = """
        @page { size:A4; margin:10mm; }

        body{
            font-family:Arial,sans-serif;
        }

        table{
            width:100%;
            border-collapse:collapse;
        }

        th,td{
            border:1px solid black;
            padding:6px;
            font-size:12px;
        }

        .qr-footer{
            position:fixed;
            bottom:0;
            right:0;
        }

        .qr-footer img{
            width:35px;
            height:35px;
        }

        .report-number{
            position: fixed;
            top: 5px;
            right: 5px;
            font-size: 10px;
            font-weight: bold;
        }
        """

        css = default_css + (template.css_content or "")

        rendered_html += f"""
            <div class="report-number">
                Report No: {context["report_number"]}
            </div>

            <div class="qr-footer">
                <img src="{context['qr_code']}">
            </div>
            """

        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".pdf"
        ) as temp_pdf:

            temp_path = temp_pdf.name

        HTML(
            string=rendered_html,
            base_url=request.build_absolute_uri("/")
        ).write_pdf(
            target=temp_path,
            stylesheets=[CSS(string=css)]
        )

        filename = f"IMS_{sample.sample_text_id}.pdf"

        with open(temp_path, "rb") as f:
            pdf_path = default_storage.save(
                f"reports/{filename}",
                ContentFile(f.read())
            )

        pdf_url = default_storage.url(pdf_path)

        os.remove(temp_path)

        report.pdf_url = pdf_url
        report.save(update_fields=["pdf_url"])

        return report

    except Exception:
        traceback.print_exc()
        raise

def execute_query(sql_query, params):
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute(sql_query, params)
        columns = [col[0] for col in cursor.description]
        rows = [
            dict(zip(columns, row))
            for row in cursor.fetchall()
        ]

    return rows


# Generic activity logger used throughout the system (see app/activity.py).
# Signature: log_activity(user=None, action, model_name, object_id=None,
#                         description=None, changes=None, extra=None, on_commit=False)
from app.activity import log_activity  # noqa: E402,F401

# def generate_atr_number(entry):
#     if not entry.atr_number:
#         date_str = entry.created_at.strftime("%d-%m-%Y")
#         entry.atr_number = f"ATR-{date_str}-{entry.id}"
#         entry.save(update_fields=["atr_number"])

#     return entry.atr_number
