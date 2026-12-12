"""Cross-check run summaries against the source snapshots under refresh and pagination."""
import json
import unittest
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from localizer.application.local_build import BuildMode
from localizer.cli import main as cli
from localizer.infrastructure.atomic_io import AtomicIO
from localizer.web.collector import DashboardCollector
from localizer.web.tasks import TaskService
from tests.test_web_dashboard import _config


class SharedViews(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.collector = DashboardCollector(_config(root), root / "project.yaml", root)
        self.run = self.collector.workspace / "runs" / "demo"
        self.run.mkdir(parents=True)
        AtomicIO.write_json(self.run / "task-request.json", {})

    def test_cli_and_task_counts_keep_each_wire_format(self):
        config = self.collector.config
        service = TaskService(config)
        self.addCleanup(service.shutdown)
        bundle = SimpleNamespace(artifact=self.run / "game.zip", manifest=self.run / "game.json")
        for size, artifact in product((0, 1, 10000), (None, bundle)):
            build = SimpleNamespace(
                mode=BuildMode.PREVIEW, output_root=self.run, qa_json=self.run / "qa.json",
                quality_gate=SimpleNamespace(passed=True, error_count=0, failed_unit_count=0),
                bundle=artifact,
            )
            result = SimpleNamespace(
                build=build, extracted_units=size, tm_hits=size // 3,
                machine_successes=size - size // 3, failed_units=0,
            )
            with (
                patch.object(cli, "_run_config", return_value=config),
                patch.object(cli, "ProjectRunner") as runner,
                patch.object(cli, "_echo_json") as echo,
            ):
                runner.return_value.run.return_value = result
                cli.build_project(self.collector.config_path, build.mode, "demo", None)
            output = echo.call_args.args[0]
            task = service._run_result(result)
            self.assertNotIn("units", task)
            self.assertNotIn("extracted_units", output)
            self.assertEqual(size, output["units"])
            self.assertEqual(size, task["extracted_units"])
            for key in ("tm_hits", "machine_successes", "failed_units", "artifact", "manifest"):
                self.assertEqual(output[key], task[key])

    def test_progress_batches_and_runtime_use_one_fresh_checkpoint_per_request(self):
        revisions = iter(range(1, 20))
        read = AtomicIO.read_text

        def changing(path):
            if path.name != "checkpoint.json":
                return read(path)
            n = next(revisions)
            return json.dumps({
                "units": {str(i): {"state": "succeeded"} for i in range(n)},
                "batches": [{"size": n}],
                "metrics": {"translation_units_total": n},
            })

        with patch.object(AtomicIO, "read_text", changing):
            for n in range(1, 6):
                detail = self.collector.run_detail("demo")
                self.assertEqual(n, detail["progress"]["succeeded"])
                self.assertEqual(n, detail["batches"]["rows"][0]["size"])
                self.assertEqual(n, detail["runtime"]["translation_units_total"])

    def test_recent_event_window_does_not_truncate_attempts_or_legacy_batches(self):
        for count in (0, 1, 98, 99, 100, 135):
            events = [{"identities": ["x"]}, {"batch_id": "b", "size": 3}]
            for i in range(count):
                events.extend([{"batch_id": "b", "state": "submitted", "input_tokens": i}, None])
            AtomicIO.write_json(self.run / "checkpoint.json", {"batches": events})
            batches = self.collector.run_detail("demo")["batches"]
            current, legacy = batches["rows"]
            self.assertEqual((1, "legacy-0"), (legacy["size"], legacy["batch_id"]))
            self.assertEqual((3, count), (current["size"], current["attempts"]))
            self.assertEqual(sum(range(count)), current["input_tokens"])
            indexes = [i for i, event in enumerate(events) if event]
            self.assertEqual(indexes[::-1][:100], [e["index"] for e in batches["recent_events"]])

    def test_qa_page_is_slice_of_filtered_legacy_and_current_records(self):
        report = self.collector.output / "preview" / "demo" / "reports" / "qa-report.json"
        records = [{"code": "a", "relative_path": str(i)} for i in range(17)]
        records[3]["provenance"] = "machine"
        AtomicIO.write_json(report, {"issues": [None, {"code": "b"}, *records]})
        for limit in (-1, 1, 5, 1001):
            for offset in (-4, 0, 2, 17, 18):
                result = self.collector.qa_issues("demo", code="a", limit=limit, offset=offset)
                window = records[offset:offset + max(1, min(limit, 1000))]
                self.assertEqual(len(records), result["total"])
                self.assertEqual(
                    [(r["relative_path"], r.get("provenance", "unknown")) for r in window],
                    [(r["relative_path"], r["provenance"]) for r in result["issues"]],
                )
