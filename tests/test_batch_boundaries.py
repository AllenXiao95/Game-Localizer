"""Compatibility of partial batches, durable observations and resource outcomes."""

from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from localizer.adapters.providers.openai_compatible import PermanentProviderError, ReadTimeoutError
from localizer.application.batch_orchestrator import BatchOrchestrator, JsonCheckpoint, UnitResult
from localizer.application.prompt import PromptComposer
from tests.test_m3_batch_orchestration import ScriptedProvider, response, units


class BatchBoundaries(unittest.TestCase):
    def test_budget_mid_split_preserves_left_half_and_resumes_only_right(self):
        # The parent can fail to return even after a child has paid for a result.
        for kind, size in product(("timeout", "oversize", "truncated", "numbering"), (3, 8)):
            with self.subTest(kind=kind, size=size), TemporaryDirectory() as tmp:
                path = Path(tmp) / "progress.json"
                source = units(size)
                ids = [unit.stable_identity for unit in source]
                midpoint = size // 2

                def script(_, batch):
                    if len(batch) < size:
                        return response(["成功"] * len(batch))
                    if kind == "timeout":
                        return ReadTimeoutError("timeout")
                    if kind == "oversize":
                        return PermanentProviderError("413")
                    if kind == "truncated":
                        return response(["译文"], finish_reason="length")
                    return response(["数量不符"])

                provider = ScriptedProvider(script)
                limit = 3 if kind == "numbering" else 2
                runner = BatchOrchestrator(
                    provider, PromptComposer("Translate"), JsonCheckpoint(path),
                    max_requests=limit, max_transient_retries=0,
                )
                first = runner.run(source)
                self.assertEqual(limit, first.requests)
                self.assertEqual(ids[midpoint:], [row.stable_identity for row in first.failed])
                self.assertTrue(all(row.issues[0].code == "budget_exceeded" for row in first.failed))

                checkpoint = JsonCheckpoint(path)
                summary = checkpoint.batch_summary()
                self.assertEqual(3, summary["planned"])
                self.assertEqual(int(kind == "numbering"), summary["retryable"])
                self.assertEqual(int(kind != "oversize"), summary["split_required"])
                self.assertEqual(ids[midpoint:], checkpoint.batches[-1]["identities"])
                resource = checkpoint.resources[source[0].relative_path]
                self.assertEqual("completed_with_failures", resource["state"])

                resumed = BatchOrchestrator(provider, PromptComposer("Translate"), checkpoint)
                second = resumed.run(source)
                self.assertEqual(1, second.requests)
                self.assertEqual(tuple(ids[midpoint:]), provider.calls[-1][1])
                self.assertEqual(ids, [row.stable_identity for row in second.results])
                self.assertEqual((size, 0), (resource["units_succeeded"], resource["units_failed"]))
                self.assertEqual("completed", resource["state"])

    def test_over_budget_local_plan_records_failures_before_planning(self):
        with TemporaryDirectory() as tmp:
            source = units(1)
            checkpoint = JsonCheckpoint(Path(tmp) / "progress.json", min_flush_interval=float("inf"))
            snapshots = []

            def capture(_, data):
                events = [event["state"] for event in data["batches"]]
                count = data["resources"][source[0].relative_path]["units_failed"]
                snapshots.append((events, count))

            provider = ScriptedProvider(lambda *_: AssertionError("local rejection must not call out"))
            runner = BatchOrchestrator(
                provider, PromptComposer("Translate"), checkpoint, context_window=8, max_output_tokens=3,
            )
            with patch("localizer.application.batch_orchestrator.AtomicIO.write_json", capture):
                result = runner.run(source)
            self.assertEqual(0, result.requests)
            self.assertEqual(
                [([], 0), (["planned"], 1), (["planned", "failed"], 1), (["planned", "failed"], 1)],
                snapshots,
            )

    def test_reconfiguration_recounts_unit_replacements_after_fingerprint_changes(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.json"
            ids = ("first", "second", "third")
            params = dict(translation_units_total=3, translation_files_total=1, resource_units={"a": ids})
            cp = JsonCheckpoint(path)
            cp.configure_run(**params, unit_fingerprints=dict.fromkeys(ids, "old"))
            for states in product(("succeeded", "failed"), repeat=3):
                for identity, state in zip(ids, states):
                    cp.record_result(UnitResult(identity, "译" if state == "succeeded" else None, state))
                cp.flush_now()
                cp = JsonCheckpoint(path)
                fp = "new" if cp.unit_fingerprints["first"] == "old" else "old"
                cp.configure_run(**params, unit_fingerprints={"first": fp})
                resource = cp.resources["a"]
                self.assertEqual(states[1:].count("succeeded"), resource["units_succeeded"])
                self.assertEqual(states.count("failed"), resource["units_failed"])
                self.assertIsNone(cp.succeeded("first"))
