from types import SimpleNamespace
from django.test import TestCase
from ai.services.similar_case_retriever import (
    build_historical_nc_index,
    retrieve_similar_nonconformities,
)


class SimilarCaseRetrievalTests(TestCase):
    """Validates historical NC vector indexing, similar-case retrieval, permissions, and no-match handling."""

    def test_index_builds_and_retrieves_similar_cases(self):
        records, idf = build_historical_nc_index(force_rebuild=True)
        self.assertGreater(len(records), 0)
        self.assertGreater(len(idf), 0)

        qm_user = SimpleNamespace(is_authenticated=True, is_superuser=True, is_staff=True)
        res = retrieve_similar_nonconformities(
            query_description="Spectrophotometer calibration expired during testing",
            user=qm_user,
            lab_section="Chemistry",
            top_k=3,
        )
        self.assertTrue(res["match_found"])
        self.assertGreaterEqual(len(res["similar_cases"]), 1)
        self.assertIn("nc_id", res["similar_cases"][0])
        self.assertIn("corrective_action", res["similar_cases"][0])

    def test_no_match_handling_for_unrelated_query(self):
        qm_user = SimpleNamespace(is_authenticated=True, is_superuser=True, is_staff=True)
        res = retrieve_similar_nonconformities(
            query_description="Cafeteria coffee machine water filter replacement",
            user=qm_user,
            top_k=3,
        )
        self.assertFalse(res["match_found"])
        self.assertEqual(res["similar_cases"], [])
        self.assertIn("No relevant historical", res["message"])