
import json
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from django.http import HttpResponse
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework import status
from datetime import datetime, date, time


class ExcelExportMixin:

    export_fields = None

    def prepare_excel_value(self, value):
        """
        Convert values into Excel-compatible formats.
        """

        if isinstance(value, datetime):
            # Remove timezone information
            if value.tzinfo is not None:
                value = value.replace(tzinfo=None)

            return value

        if isinstance(value, time):
            if value.tzinfo is not None:
                value = value.replace(tzinfo=None)

            return value

        if isinstance(value, date):
            return value

        if isinstance(value, (dict, list)):
            return json.dumps(
                value,
                ensure_ascii=False,
                default=str
            )

        return value

    
    def flatten_record(self, data, parent_key="", separator="_"):
        """
        Flatten nested dictionaries and lists into separate Excel columns.
        """

        flattened = {}

        if isinstance(data, dict):

            for key, value in data.items():

                new_key = (
                    f"{parent_key}{separator}{key}"
                    if parent_key
                    else str(key)
                )

                flattened.update(
                    self.flatten_record(
                        value,
                        new_key,
                        separator
                    )
                )

        elif isinstance(data, list):

            if all(isinstance(item, dict) for item in data):

                for index, item in enumerate(data, start=1):

                    new_key = f"{parent_key}_{index}"

                    flattened.update(
                        self.flatten_record(
                            item,
                            new_key,
                            separator
                        )
                    )

            else:
                flattened[parent_key] = json.dumps(
                    data,
                    ensure_ascii=False,
                    default=str
                )

        else:
            flattened[parent_key] = data

        return flattened

    @action(
        detail=False,
        methods=["POST"],
        url_path="export-excel"
    )
    def export_excel(self, request):

        selected_ids = request.data.get("ids", [])

        if not isinstance(selected_ids, list) or not selected_ids:
            return Response(
                {"error": "Please select at least one record."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Apply existing filters and permissions
        queryset = self.filter_queryset(self.get_queryset())

        queryset = queryset.filter(pk__in=selected_ids)

        if not queryset.exists():
            return Response(
                {"error": "No matching records found."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = self.get_serializer(queryset, many=True)
        records = serializer.data

        # Flatten all records
        flattened_records = [
            self.flatten_record(record)
            for record in records
        ]

        # Determine export columns
        if self.export_fields:
            fields = self.export_fields
        else:
            fields = list(
                dict.fromkeys(
                    key
                    for record in flattened_records
                    for key in record.keys()
                )
            )

        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Export"

        # Header row
        headers = [
            field.replace("_", " ").title()
            for field in fields
        ]

        worksheet.append(headers)

        # Header styling
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(
                start_color="2F5597",
                end_color="2F5597",
                fill_type="solid"
            )
            cell.alignment = Alignment(horizontal="center")

        # Data rows
        for record in flattened_records:

            row = []

            for field in fields:
                value = record.get(field, "")

                if value is None:
                    value = ""
                else:
                    value = self.prepare_excel_value(value)

                row.append(value)

            worksheet.append(row)

        # Adjust column widths
        for column in worksheet.columns:

            max_length = max(
                len(str(cell.value or ""))
                for cell in column
            )

            worksheet.column_dimensions[
                column[0].column_letter
            ].width = min(max_length + 3, 40)

        # Generate Excel response
        output = BytesIO()
        workbook.save(output)
        output.seek(0)

        model = self.get_queryset().model
        filename = f"{model.__name__}_export.xlsx"

        response = HttpResponse(
            output.getvalue(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            )
        )

        response["Content-Disposition"] = (
            f'attachment; filename="{filename}"'
        )

        return response
