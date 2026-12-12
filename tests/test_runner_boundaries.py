"""Check lifecycle ordering across the real worker pool, checkpoint and TM."""
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.batch_orchestrator import BatchOrchestrator, JsonCheckpoint
from localizer.application.local_build import BuildMode, LocalBuildPipeline
from localizer.application.project_runner import StaleFormalEntryError
from localizer.application.translation_evidence import TranslationEvidenceStore
from tests.test_rebuild_from_run import _CountingProvider, _Project


class RunnerBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = _Project(Path(temp.name))
        source = self.project.po_path
        source.with_name("second.mo").write_bytes(source.read_bytes())
        self.provider = _CountingProvider()
        self.runner = self.project.runner(self.provider)
        self.plan = self.runner.plan()
        self.ids = [unit.stable_identity for unit in self.plan.pending]
        self.runs = self.runner.config.paths.workspace / "runs"

    def test_worker_failure_preserves_paid_results_but_defers_tm_and_build(self):
        original = BatchOrchestrator.run

        def stop_after_first(worker, group, **options):
            if options["resource_path"] == "second.mo":
                raise RuntimeError("worker interrupted")
            return original(worker, group, **options)

        with patch.object(BatchOrchestrator, "run", stop_after_first), \
                patch.object(SQLiteTranslationMemory, "upsert_many") as save, \
                patch.object(LocalBuildPipeline, "build") as build:
            with self.assertRaisesRegex(RuntimeError, "worker interrupted"):
                self.runner.run(mode=BuildMode.PREVIEW, run_id="retry", plan=self.plan)
            save.assert_not_called()
            build.assert_not_called()
        checkpoint = JsonCheckpoint(self.runs / "retry" / "checkpoint.json")
        self.assertEqual(set(self.provider.requested), set(checkpoint.units))
        self.assertEqual(len(self.project.KEYS), len(checkpoint.units))
        resumed = self.runner.run(mode=BuildMode.PREVIEW, run_id="retry", plan=self.plan)
        self.assertCountEqual(self.ids, self.provider.requested)
        self.assertEqual(len(self.ids), resumed.machine_successes)

    def test_reversed_completion_still_commits_in_plan_order_on_the_main_thread(self):
        self.runner.config.provider.concurrency = 2
        second_finished = threading.Event()
        original_run = BatchOrchestrator.run
        original_save = SQLiteTranslationMemory.upsert_many
        writes = []

        def second_first(worker, group, **options):
            if options["resource_path"] == "menu.mo":
                self.assertTrue(second_finished.wait(5), "second resource never finished")
            result = original_run(worker, group, **options)
            second_finished.set()
            return result

        def record(tm, rows):
            writes.append((threading.get_ident(), [row.stable_identity for row in rows]))
            return original_save(tm, rows)

        with patch.object(BatchOrchestrator, "run", second_first), \
                patch.object(SQLiteTranslationMemory, "upsert_many", record):
            self.runner.run(mode=BuildMode.PREVIEW, run_id="parallel", plan=self.plan)
        self.assertEqual([(threading.get_ident(), self.ids)], writes)
        self.assertEqual(self.ids[len(self.project.KEYS):], self.provider.requested[:len(self.project.KEYS)])

    def test_rejected_reuse_stops_before_evidence_or_rendering(self):
        self.runner.run(mode=BuildMode.PREVIEW, run_id="parent", plan=self.plan)
        self.provider.requested.clear()
        rejected = tuple(reversed(self.ids))
        with patch.object(SQLiteTranslationMemory, "upsert_many", return_value=rejected), \
                patch.object(TranslationEvidenceStore, "save") as evidence, \
                patch.object(LocalBuildPipeline, "build") as build:
            with self.assertRaises(StaleFormalEntryError) as error:
                self.runner.rebuild_from_run("parent", mode=BuildMode.RELEASE, run_id="child")
            self.assertEqual(rejected, error.exception.identities)
            self.assertEqual([], self.provider.requested)
            evidence.assert_not_called()
            build.assert_not_called()
        child = JsonCheckpoint(self.runs / "child" / "checkpoint.json")
        self.assertTrue(all(child.succeeded(key) for key in rejected))
