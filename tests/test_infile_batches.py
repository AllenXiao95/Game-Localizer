"""Bounded request admission, independent of timing and batch completion order."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest

from localizer.adapters.providers.openai_compatible import TransientProviderError
from localizer.application.batch_orchestrator import BatchOrchestrator, ExecutionBudget, JsonCheckpoint
from localizer.application.prompt import PromptComposer
from localizer.ports.provider import ProviderUsage
from tests.test_m3_batch_orchestration import ScriptedProvider, response, units


class InFileTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "checkpoint.json"
        self.checkpoint = JsonCheckpoint(self.path, min_flush_interval=0)

    def runner(self, callback, **kwargs):
        runner = BatchOrchestrator(ScriptedProvider(callback), PromptComposer("Translate"),
                                   self.checkpoint, sleep=lambda _: None, **kwargs)
        runner.batch_planner.MAX_UNITS_PER_BATCH = 1
        return runner

    def test_disjoint_lanes_and_source_order(self):
        overlap, finished = Barrier(2, timeout=6), Event()
        def submit(_, batch):
            overlap.wait()
            if batch[0].logical_key == "0":
                self.assertTrue(finished.wait(timeout=5))
                return response(["第一条"])
            finished.set()
            return response(["第二条"])
        runner = self.runner(submit, execution_budget=ExecutionBudget(2, 10000))
        result = runner.run(units(2), parallelism=2)
        self.assertEqual(["第一条", "第二条"], [row.translation for row in result.results])
        self.assertEqual(30, self.checkpoint.metrics["budget_tokens"])
        self.assertEqual(2, self.checkpoint.metrics["requests"])
        self.assertEqual(2, len(self.checkpoint.workers))
        self.assertTrue(all(row["state"] == "idle" for row in self.checkpoint.workers.values()))

    def test_single_limit_for_all_lanes_and_succeeded_only_recovery(self):
        runner = self.runner(lambda *_: response(["通过"]), max_requests=2)
        first = runner.run(units(7), parallelism=4)
        self.assertEqual((2, 5), (first.requests, len(first.failed)))
        self.assertTrue(all(r.issues[0].code == "budget_exceeded" for r in first.failed))
        self.checkpoint = JsonCheckpoint(self.path)
        resumed = self.runner(lambda *_: response(["继续"]))
        second = resumed.run(units(7), parallelism=2)
        self.assertEqual((5, 0), (second.requests, len(second.failed)))
        self.assertEqual(2, self.checkpoint.metrics["checkpoint_hits"])

    def test_retry_is_charged_even_on_transport_failure_and_missing_usage(self):
        def submit(n, batch):
            if n == 1:
                return TransientProviderError("simulated")
            return replace(response(["完成"]), usage=ProviderUsage())
        runner = self.runner(submit, max_requests=2, token_counter=lambda _: 10, max_output_tokens=50)
        result = runner.run(units(1))
        self.assertEqual(2, result.requests)
        self.assertEqual(2, self.checkpoint.metrics["estimated_requests"])
        self.assertEqual(120, self.checkpoint.metrics["budget_tokens"])
        self.assertFalse(result.failed)

    def test_global_token_limit_before_submission_and_after_resume(self):
        for budget in (ExecutionBudget(10, 55), ExecutionBudget(10, 100, charged=50),
                       ExecutionBudget(2, 1000, used=2)):
            runner = self.runner(lambda *_: self.fail("unexpected model call"), execution_budget=budget,
                                 token_counter=lambda _: 10, max_output_tokens=50)
            result = runner.run(units(2), parallelism=2)
            self.assertEqual(0, result.requests)
            self.assertEqual(2, len(result.failed))

    def test_debit_is_shared_across_workers_and_partial_usage_is_conservative(self):
        budget = ExecutionBudget(100, 120)
        for i in range(2):
            runner = self.runner(lambda *_: replace(response(["完成"]), usage=ProviderUsage(input_tokens=3)),
                                 execution_budget=budget, token_counter=lambda _: 10, max_output_tokens=50)
            rows = [replace(u, relative_path=f"resource{i}") for u in units(4)]
            result = runner.run(rows, parallelism=3)
            self.assertEqual(2 if i == 0 else 0, result.requests)
        self.assertEqual(120, budget.charged)
        self.assertEqual(0, budget.reserved)

    def test_only_changed_inputs_are_invalidated_and_no_text_persisted(self):
        inputs = {u.stable_identity: "digest" for u in units(2)}
        self.checkpoint.bind_inputs(inputs)
        self.runner(lambda *_: response(["通过"])).run(units(2))
        self.checkpoint = JsonCheckpoint(self.path)
        self.checkpoint.bind_inputs(dict(inputs, **{next(iter(inputs)): "changed"}))
        result = self.runner(lambda *_: response(["修改"])).run(units(2))
        self.assertEqual(1, result.requests)
        self.assertEqual(["修改", "通过"], [row.translation for row in result.results])
        self.assertNotIn("Translate", self.path.read_text(encoding="utf-8"))
