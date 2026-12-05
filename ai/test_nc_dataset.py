import json
import os
from django.conf import settings
from django.test import SimpleTestCase

ALLOWED_6M_CATEGORIES = {"Man", "Machine", "Method", "Material", "Measurement", "Environment"}
ALLOWED_SEVERITIES = {"Low", "Minor", "Major", "Critical"}


class LabeledNonconformityDatasetTests(SimpleTestCase):
    """S1-17: Validates that labeled nonconformity benchmark records are complete and ISO-compliant."""

    def test_labeled_samples_schema_and_labels(self):
        dataset_path = os.path.join(settings.BASE_DIR, "ai", "data", "nc_labeled_samples.json")
        self.assertTrue(os.path.exists(dataset_path), "nc_labeled_samples.json must exist in ai/data/")

        with open(dataset_path, "r", encoding="utf-8") as f:
            records = json.load(f)

        self.assertGreaterEqual(len(records), 6, "Dataset must cover all 6M categories.")
        seen_categories = set()

        for rec in records:
            self.assertIn("sample_id", rec)
            self.assertTrue(rec.get("description", "").strip(), f"Empty description in {rec.get('sample_id')}")
            category = rec.get("expected_category")
            severity = rec.get("expected_severity")

            self.assertIn(category, ALLOWED_6M_CATEGORIES, f"Invalid category '{category}' in {rec['sample_id']}")
            self.assertIn(severity, ALLOWED_SEVERITIES, f"Invalid severity '{severity}' in {rec['sample_id']}")
            seen_categories.add(category)

        self.assertEqual(seen_categories, ALLOWED_6M_CATEGORIES, "All 6M categories must be represented.")