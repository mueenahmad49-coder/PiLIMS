"""
Query optimizations (select_related / prefetch_related) for read endpoints.

These only change HOW data is loaded (fewer SQL queries), never WHAT is
returned. Serializers read the same relations; with the prefetches below the
rows are already in memory instead of being fetched once per object (N+1).

Prefetch objects are built by functions (not module constants) so every
request gets fresh querysets.
"""

from django.db.models import Prefetch

from app import models

# Viewset actions that only read and serialize objects.
READ_ACTIONS = {"list", "retrieve", "export_excel"}

# Templates generated on release, in generation order. Keep the report
# serializer's prefetch filter in sync so each generated ATR is linked.
RELEASE_REPORT_TEMPLATES_BY_PRODUCT_TYPE = {
    "FINISHED_GOODS": ("ATR for FG & BLEND", "COA New"),
    "BLEND": ("ATR for FG & BLEND", "COA New"),
    "PACKAGING_MATERIALS": ("ATR for Packaging Material", "COA New"),
}
ENTRY_REPORT_TEMPLATES = sorted({
    template_name
    for template_names in RELEASE_REPORT_TEMPLATES_BY_PRODUCT_TYPE.values()
    for template_name in template_names
})


def user_groups_with_users(prefix=""):
    """For UserGroupSerializer (users + names)."""
    return [f"{prefix}user_groups__users"]


def component_prefetch(lookup="components"):
    """For ComponentSerializer (unit, listname, function, parameters)."""
    return Prefetch(
        lookup,
        queryset=models.Component.objects.select_related(
            "unit", "listname", "custom_function"
        # No JOIN here: ComponentFunctionParameter has no ordering, so keep
        # the same query shape as instance.function_parameters.all().
        ).prefetch_related("function_parameters__mapped_component"),
    )


def analysis_prefetches(prefix=""):
    """For AnalysisSerializer, optionally nested under `prefix`."""
    p = prefix
    return [
        f"{p}prep",
        f"{p}attachments",
        component_prefetch(f"{p}components"),
        *user_groups_with_users(p),
        f"{p}test_method",
        *user_groups_with_users(f"{p}test_method__"),
        f"{p}trainings",
        f"{p}instruments",
    ]


def sample_form_prefetches(prefix=""):
    """For SampleFormSerializer, optionally nested under `prefix`."""
    p = prefix
    return [
        f"{p}fields",
        *user_groups_with_users(p),
        f"{p}group_analysis_list",
        *analysis_prefetches(f"{p}group_analysis_list__"),
    ]


def consumptions_prefetch(lookup="consumptions"):
    """For StockSerializer.consumptions (consumed_by_name)."""
    return Prefetch(
        lookup,
        queryset=models.StockConsumption.objects.select_related("consumed_by"),
    )


def stocks_with_consumptions_prefetch():
    """For InventorySerializer.stocks."""
    return Prefetch(
        "stocks",
        queryset=models.Stock.objects.prefetch_related(consumptions_prefetch()),
    )


def sample_component_parameters_prefetch():
    """For SampleComponentSerializer.get_parameters."""
    return Prefetch(
        "function_parameters",
        queryset=models.SampleComponentFunctionParameter.objects.select_related(
            "mapped_sample_component__component"
        ),
    )


def request_field_attachments_prefetch():
    """For DynamicRequestEntrySerializer.get_request_form_attachments."""
    return Prefetch(
        "attachments",
        queryset=models.DynamicRequestAttachment.objects.filter(
            field__field_property="attachment"
        ),
        to_attr="_prefetched_field_attachments",
    )


def product_sampling_grades_prefetch():
    """For ProductSerializer.to_representation (analyses_data)."""
    return Prefetch(
        "sampling_grades",
        queryset=models.ProductSamplingGrade.objects.select_related(
            "sampling_point", "grade"
        ).prefetch_related(
            Prefetch(
                "analyses",
                # analysis via a separate query (no JOIN) to keep the same
                # row order as psg.analyses.all() for equal display_order.
                queryset=models.ProductSamplingGradeAnalysis.objects.prefetch_related(
                    "analysis", "sample_components"
                ),
            )
        ),
    )


def user_trainings_prefetch():
    """For TrainingSerializer.user_trainings (str(user))."""
    return Prefetch(
        "usertraining_set",
        queryset=models.UserTraining.objects.select_related("user"),
    )


def inspection_samples_prefetch():
    """For IncomingMaterialSampleInspectionSerializer.sample_created / sample_id."""
    # Default DynamicFormEntry ordering (-id) is kept, so [0] == .first().
    return Prefetch(
        "samples",
        queryset=models.DynamicFormEntry.objects.only("id", "inspection"),
        to_attr="_prefetched_sample_ids",
    )


def entry_analyses_queryset():
    """DynamicFormEntryAnalysis rows as DynamicFormEntrySerializer shows them."""
    # Model ordering is ["display_order"]; "id" makes ties deterministic
    # (same order the per-entry query returned).
    return models.DynamicFormEntryAnalysis.objects.select_related(
        "analysis__test_method"
    ).prefetch_related(
        Prefetch(
            "sample_components",
            queryset=models.SampleComponent.objects.select_related(
                "unit"
            ).order_by("id"),
        )
    ).order_by("display_order", "id")


def entry_reports_queryset():
    """GeneratedReport rows as DynamicFormEntrySerializer.get_reports shows them."""
    return models.GeneratedReport.objects.filter(
        template__name__in=ENTRY_REPORT_TEMPLATES
    ).select_related("template").order_by("id")


def optimize_entry_queryset(queryset):
    """
    For DynamicFormEntrySerializer: loads everything its to_representation
    reads (form + fields, users, analyses with components, reports).
    """
    return queryset.select_related(
        "form", "analyst", "logged_by", "parent_sample"
    ).prefetch_related(
        "form__fields",
        Prefetch(
            "dynamicformentryanalysis_set",
            queryset=entry_analyses_queryset(),
            to_attr="_prefetched_entry_analyses",
        ),
        Prefetch(
            "generated_reports",
            queryset=entry_reports_queryset(),
            to_attr="_prefetched_reports",
        ),
    )


def related_ids(manager):
    """
    Same result as list(manager.values_list("id", flat=True)) but uses the
    prefetch cache when the relation was prefetched (values_list always
    hits the DB). Ordering is identical: both use the model's default
    ordering.
    """
    return [obj.pk for obj in manager.all()]


class ReadOptimizedViewSetMixin:
    """
    Apply `read_select_related` / `get_read_prefetches()` to the queryset of
    read actions (list / retrieve / export). Hooked into filter_queryset so
    it also works for viewsets that override get_queryset().
    """

    read_select_related = ()

    def get_read_prefetches(self):
        return []

    def optimize_read_queryset(self, queryset):
        if self.read_select_related:
            queryset = queryset.select_related(*self.read_select_related)
        prefetches = self.get_read_prefetches()
        if prefetches:
            queryset = queryset.prefetch_related(*prefetches)
        return queryset

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if getattr(self, "action", None) in READ_ACTIONS:
            queryset = self.optimize_read_queryset(queryset)
        return queryset
