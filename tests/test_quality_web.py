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
        return self.send(json.dumps({**body, **changes}), status, header)

    def send(self, raw, status=200, header=True):
        headers = {"Content-Type":"application/json"}
        if header:
            headers["X-Localizer-Action"] = "1"
        client = HTTPConnection(*self.server.address, timeout=10)
        try:
            client.request("POST", "/api/quality/evaluate", raw, headers)
            response = client.getresponse()
            data = json.loads(response.read())
            self.assertEqual(status, response.status, data)
            return data
        finally:
            client.close()

    def test_read_only(self):
        self.start(False)
        self.post(405)
        self.send('{"validate_only":true}', 405)

    def test_dynamic_fields_and_numbered_multiline_items_share_the_offline_path(self):
        self.start()
        item = case("placeholder_integrity", "%2$*1$d", syntax="printf")
        lines = case("protocol_complete", terminator="---END---")
        text = "Select:\n1) A\n2) B\n[5%] done"
        valid = [candidate(item, "%2$*1$d"), candidate(lines, text, raw_response=f"[1] {text}\n---END---")]
        cases = [item, lines]
        control = self.post(cases=cases, candidates=valid)
        self.assertTrue(control["gate_passed"])
        changed = [candidate(item, "7"), dict(valid[1], raw_response="[1] A\n[2] B\n---END---")]
        outcome = self.post(cases=cases, candidates=changed, baseline=control)
        self.assertFalse(outcome["gate_passed"])
        self.assertEqual({"placeholder_missing", "protocol_extra_item"},
                         {r["code"] for r in outcome["checks"]})
        self.assertFalse(self.tm.exists())

    def test_inconsistent_report_is_a_bad_request_and_allows_recovery(self):
        self.start()
        c = case("number_fidelity", "item 4")
        batch = dict(cases=[c], candidates=[candidate(c, "4", metrics={"cost": 2, "requests": 1})])
        report = self.post(**batch)
        report["metrics"]["cost"] = 2000
        for old in (report, json.dumps(report)):
            response = self.post(400, baseline=old, **batch)
            self.assertEqual("Inconsistent baseline metric: cost", response["message"])
        repaired = self.post(baseline=batch["candidates"], **batch)
        self.assertEqual(0, repaired["comparison"]["delta"]["cost"])
        self.assertFalse(self.tm.exists())

    def test_validation_only_and_evaluation_share_a_fingerprint_without_opening_a_tm(self):
        self.start()
        c = case("number_fidelity", "private 10")
        payload = dict(variant="live", validate_only=True, suite="locked", cases=json.dumps(c))
        with patch("localizer.application.quality_eval._score", side_effect=AssertionError), \
                patch("localizer.application.project_runner.ProjectRunner.plan", side_effect=AssertionError):
            info = self.send(json.dumps(payload))
            self.assertEqual((1, 1), (info["case_count"], info["assertion_count"]))
            self.assertNotIn("private", str(info))
            self.assertNotIn("gate_passed", info)
            self.send(json.dumps(payload), 403, header=False)
            for extra in ({"validate_only": "true"}, {"path": "file"}, {"baseline": []},
                          {"candidates": []}, {"variant": "missing"}):
                self.send(json.dumps({**payload, **extra}), 400)
        report = self.post(cases=payload["cases"], candidates=json.dumps(candidate(c, "10")), suite="locked")
        self.assertEqual(info["fingerprint"], report["fingerprint"])
        self.assertEqual(c["provenance"], report["case_results"][0]["provenance"])
        diff = self.post(cases=[c], candidates=[candidate(c, "11")], baseline=json.dumps(report), suite="locked")
        self.assertEqual(1, diff["comparison"]["delta"]["hard_failures"])
        self.assertFalse(self.tm.exists())

    def test_lossless_inputs_reject_duplicate_members_and_locate_invalid_records(self):
        self.start()
        c = case("number_fidelity", "sensitive source")
        raw = json.dumps(c)
        data = dict(variant="live", validate_only=True)
        for bad in (raw.replace('"schema_version": 1', '"schema_version": 1.0'),
                    raw.replace('{"id":', '{"id": "secret", "id":'), raw + "\n" + raw,
                    raw.replace('"source":', '"context": {"number": NaN}, "source":')):
            response = self.send(json.dumps(dict(data, cases=bad)), 400)
            self.assertNotIn("sensitive source", str(response))
            self.assertNotIn("secret", str(response))
        self.send('{"variant":"live","variant":"live","validate_only":true,"cases":[' + raw + ']}', 400)
        second = dict(c, id="valid.other", source_locale="bad_locale")
        res = self.send(json.dumps(dict(data, cases=raw + "\n\n" + json.dumps(second))), 400)
        self.assertIn("cases:3: $.source_locale", res["message"])
        self.assertFalse(self.tm.exists())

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
