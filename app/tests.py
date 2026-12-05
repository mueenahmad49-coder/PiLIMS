from django.test import TestCase
from app.serializers import DynamicFormEntrySerializer
from app.models import (
    Analysis,
    Component,
    DynamicFormEntry,
    List,
    Product,
    ProductSamplingGrade,
    ProductSamplingGradeAnalysis,
    SampleComponent,
    SampleForm,
    Value,
)
from app.utility import (
    create_entry_analyses,
    get_packaging_material_grammage_analysis_ids,
)


class PackagingMaterialGrammageAnalysisTests(TestCase):
    def setUp(self):
        self.label_grammage_id = Analysis.objects.create(
            name="Grammage - Label"
        ).id
        self.fleece_grammage_id = Analysis.objects.create(
            name="Grammage - Fleece"
        ).id
        self.grammage_analysis_ids = {
            self.label_grammage_id,
            self.fleece_grammage_id,
        }
        self.grammage_component_names = [
            "Grammage - Label",
            "width",
            "Length",
            "weight2",
            "weight 3",
            "weight1",
        ]
        Component.objects.bulk_create([
            Component(
                name=name,
                type="Numeric",
                analysis_id=self.label_grammage_id,
            )
            for name in self.grammage_component_names
        ])
        Analysis.objects.create(name="Moisture")

    def test_packaging_material_includes_grammage_without_product_mapping(self):
        product = Product.objects.create(
            name="Unmapped packaging label",
            product_type="PACKAGING_MATERIALS",
        )
        analysis_ids = get_packaging_material_grammage_analysis_ids(
            "PACKAGING_MATERIALS",
            product_id=product.id,
        )

        self.assertEqual(analysis_ids, {self.label_grammage_id})

    def test_fallback_grammage_has_sample_components(self):
        product = Product.objects.create(
            name="Unmapped packaging label",
            product_type="PACKAGING_MATERIALS",
        )
        sampling_grade = ProductSamplingGrade.objects.create(product=product)
        label_analysis = Analysis.objects.create(name="Colour - Label")
        ProductSamplingGradeAnalysis.objects.create(
            product_sampling_grade=sampling_grade,
            analysis=label_analysis,
        )
        fallback_ids = get_packaging_material_grammage_analysis_ids(
            "PACKAGING_MATERIALS",
            product_id=product.id,
        )
        entry = DynamicFormEntry.objects.create(
            form=SampleForm.objects.create(sample_name="Test sample"),
            data={},
        )
        analysis_ids = {label_analysis.id}.union(fallback_ids)
        entry.analyses.set(Analysis.objects.filter(id__in=analysis_ids))

        create_entry_analyses(
            entry,
            analysis_ids,
            product_id=product.id,
            default_component_analysis_ids=fallback_ids,
        )

        entry_analysis = entry.analyses.through.objects.get(
            entry=entry,
            analysis_id=self.label_grammage_id,
        )
        self.assertCountEqual(
            entry_analysis.sample_components.values_list("name", flat=True),
            self.grammage_component_names,
        )
        analyses_data = DynamicFormEntrySerializer(entry).data["analyses_data"]
        grammage_data = next(
            item
            for item in analyses_data
            if item["analysis_name"] == "Grammage - Label"
        )
        self.assertCountEqual(
            [component["name"] for component in grammage_data["components"]],
            self.grammage_component_names,
        )

    def test_existing_product_grammage_analysis_is_not_added_again(self):
        product = Product.objects.create(
            name="Mapped packaging material",
            product_type="PACKAGING_MATERIALS",
        )
        sampling_grade = ProductSamplingGrade.objects.create(product=product)
        ProductSamplingGradeAnalysis.objects.create(
            product_sampling_grade=sampling_grade,
            analysis_id=next(iter(self.grammage_analysis_ids)),
        )

        analysis_ids = get_packaging_material_grammage_analysis_ids(
            "PACKAGING_MATERIALS",
            product_id=product.id,
        )

        self.assertEqual(analysis_ids, set())

    def test_packaging_material_list_value_id_is_supported(self):
        product_types = List.objects.create(
            name="Product Types",
            type="sample_form_field",
        )
        packaging_material = Value.objects.create(
            list=product_types,
            value="Packaging Materials",
        )

        analysis_ids = get_packaging_material_grammage_analysis_ids(
            str(packaging_material.id)
        )

        self.assertEqual(analysis_ids, self.grammage_analysis_ids)

    def test_other_product_types_do_not_include_grammage(self):
        self.assertEqual(
            get_packaging_material_grammage_analysis_ids("RAW_MATERIALS"),
            set(),
        )
