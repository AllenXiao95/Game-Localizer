"""Strict advisory threshold, deterministic gates and recovery boundaries. Refs #9, #30."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from localizer.application.batch_orchestrator import BatchOrchestrator, ExecutionBudget, JsonCheckpoint
from localizer.application.local_build import ResourceBuild
from localizer.application.prompt import PromptComposer
from localizer.application.quality_eval import evaluate
from localizer.application.reuse_policy import review_variants
from localizer.config.models import TranslationMemorySection
from localizer.infrastructure.atomic_io import AtomicIO, AtomicWriteError
from tests.test_context_evidence import item
from tests.test_m3_batch_orchestration import ScriptedProvider, response, units
from tests.test_quality_eval import case, candidate


class ReviewConfidence(unittest.TestCase):
    def test_threshold_is_strict_and_separate_from_baseline_and_gate(self):
        c = case("number_fidelity", source="Buy 4")
        c["context"] = {"semantic_review": [dict(kind="action", match="contains",
                                                accept=["acheter"], avoid=["vendre"])]}
        values = [candidate(c, "vendre 3")]
        report = evaluate([c], values, review_threshold=94)
        self.assertFalse(report["gate_passed"])
        self.assertEqual(1, report["semantic_review"]["review_cases"])
        for cutoff in (95, 100):
            new = evaluate([c], values, baseline=report, review_threshold=cutoff)
            s = new["semantic_review"]
            self.assertEqual((1, 0, 95), (s["below_or_equal"], s["review_cases"], s["checks"][0]["confidence"]))
            self.assertFalse(s["checks"][0]["needs_review"])
            self.assertEqual([], s["comparison"]["new_flags"])
            self.assertFalse(new["gate_passed"])
        clean = evaluate([c], [candidate(c, "acheter 4")], review_threshold=0)
        self.assertEqual(0, clean["semantic_review"]["review_cases"])

    def test_invalid_thresholds_are_not_coerced(self):
        c = case("number_fidelity")
        for value in (-1, 101, "80", True, None, 80.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                evaluate([c], [candidate(c, "ok")], review_threshold=value)
            with self.assertRaises(ValueError):
                TranslationMemorySection(database=Path("db"), review_threshold=value)

    def test_variants_keep_totals_but_hide_equal_and_lower_scores(self):
        def score(texts, cutoff=80, explicit=None):
            rows = [item("a/" + str(n), role=explicit) for n in range(len(texts))]
            return review_variants([ResourceBuild(None, Path("test"), rows)],
                                   dict(zip([r.stable_identity for r in rows], texts)), cutoff)
        for texts, role, confidence in [(["Ok", "OK!"], "menu", 20), (["one", "two"], None, 55),
                                        (["one", "two"], "menu", 90), (["one"]*4+["two"], None, 85)]:
            hidden = score(texts, confidence, role)
            self.assertEqual((1, 0, []), (hidden["same_context_groups"], hidden["review_groups"], hidden["examples"]))
            visible = score(texts, confidence-1, role)
            self.assertEqual(1, visible["review_groups"])
            self.assertEqual(confidence, visible["examples"][0]["confidence"])

    def test_protocol_never_approves_an_empty_decoded_translation(self):
        c = case("protocol_complete", expected_items=1)
        report = evaluate([c], [candidate(c, " ", raw_response="[1] value\n---END---")])
        self.assertFalse(report["gate_passed"])
        self.assertEqual("empty_translation", report["checks"][0]["code"])

    def test_inflight_request_is_charged_on_disk_before_provider_handoff(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.json"
            at_submission = []
            def submit(_, batch):
                at_submission.append(JsonCheckpoint(path))
                return response(["完成"])
            cp = JsonCheckpoint(path, min_flush_interval=99)
            p = ScriptedProvider(submit)
            BatchOrchestrator(p, PromptComposer("Translate"), cp, execution_budget=ExecutionBudget(1, 10000)).run(units(1))
            m = at_submission[0].metrics
            self.assertEqual(1, m["requests"])
            self.assertGreater(m["budget_tokens"], cp.metrics["budget_tokens"])
            recovered = ExecutionBudget(1, 10000, used=m["requests"], charged=m["budget_tokens"])
            second = BatchOrchestrator(p, PromptComposer("Translate"), at_submission[0], execution_budget=recovered)
            self.assertEqual(1, len(second.run(units(1)).failed))
            self.assertEqual(1, len(at_submission))

    def test_reservation_write_failure_prevents_provider_call(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.json"
            cp = JsonCheckpoint(path)
            original = AtomicIO.write_json
            def persist(path, state, *args, **kwargs):
                if state["metrics"]["requests"]:
                    raise AtomicWriteError("fixture")
                return original(path, state, *args, **kwargs)
            runner = BatchOrchestrator(ScriptedProvider(lambda *_: self.fail("provider called")),
                                       PromptComposer("Translate"), cp)
            with patch.object(AtomicIO, "write_json", side_effect=persist), self.assertRaises(AtomicWriteError):
                runner.run(units(1))
            self.assertEqual(0, cp.metrics["requests"])
