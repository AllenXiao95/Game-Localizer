"""The offline evaluator is scoped to the existing local task boundary."""
from http.client import HTTPConnection
import json
import unittest
from unittest.mock import patch

from tests import test_tm_onboarding_web as fixtures
from tests.test_quality_eval import case, candidate


class QualityAPI(unittest.TestCase):
    setUp = fixtures.OnboardingAPI.setUp
    start = fixtures.OnboardingAPI.start

    def post(self, status=200, header=True, **changes):
        c = case("number_fidelity", "数値 100")
        body = dict(variant="live", cases=[c], candidates=[candidate(c, "数值 100")])
        headers = {"Content-Type":"application/json"}
        if header:
            headers["X-Localizer-Action"] = "1"
        client = HTTPConnection(*self.server.address, timeout=10)
        try:
            client.request("POST", "/api/quality/evaluate", json.dumps({**body, **changes}), headers)
            response = client.getresponse()
            data = json.loads(response.read())
            self.assertEqual(status, response.status, data)
            return data
        finally:
            client.close()

    def test_read_only(self):
        self.start(False)
        self.post(405)

    def test_locked_baseline_flags_outer_field_mutations_without_opening_tm(self):
        self.start()
        for syntax, source, text in (("icu", "{amount, number}", "数值"),
                                     ("python", "{amount:{width}}", "{price:{width}}")):
            with self.subTest(syntax=syntax):
                c = case("placeholder_integrity", source, syntax=syntax)
                baseline = self.post(suite="locked", cases=[c], candidates=[candidate(c, source)])
                self.assertTrue(baseline["gate_passed"])
                result = self.post(suite="locked", cases=[c], candidates=[candidate(c, text)], baseline=baseline)
                self.assertFalse(result["gate_passed"])
                self.assertEqual(1, len(result["comparison"]["regressions"]))
        self.assertFalse(self.tm.exists())

    def test_review_uses_project_threshold_without_relaxing_hard_checks(self):
        self.start()
        c = case("number_fidelity", "Item 12")
        c["context"] = {"semantic_review": [{"kind": "item", "accept": ["Box"]}]}
        data = self.post(cases=[c], candidates=[candidate(c, "Other 11")])
        self.assertFalse(data["gate_passed"])
        review = data["semantic_review"]
        self.assertEqual((80, 1, 0), (review["threshold"], review["below_or_equal"], review["review_cases"]))
        self.assertFalse(review["checks"][0]["needs_review"])

    def test_inline_only_no_model_or_tm_access(self):
        self.start()
        self.post(403, header=False)
        self.post(400, path=str(self.config))
        self.post(400, variant="unknown")
        self.post(400, candidates=[])
        with patch("localizer.application.project_runner.ProjectRunner.plan", side_effect=AssertionError):
            value = self.post(suite="locked")
        self.assertTrue(value["gate_passed"])
        self.post(400, baseline=value, suite="dev")
        self.assertFalse(self.tm.exists())
