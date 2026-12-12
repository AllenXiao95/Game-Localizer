"""Offline dashboard reads and durable review commits. Run with PYTHONPATH=src:."""
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from localizer.web.collector import DashboardCollector
from localizer.web.dashboard_server import DashboardServer
from tests.test_history_tm_properties import review_service
from tests.test_web_dashboard import _config
from tests.test_web_review import _Project


def measure(label, operation, count=5):
    expected = operation()
    samples = []
    for _ in range(count):
        start = perf_counter()
        actual = operation()
        samples.append(perf_counter() - start)
        if actual != expected:
            raise RuntimeError(f"unstable output for {label}")
    print(f"{label} median of {count}: {median(samples) * 1000:.3f} ms", flush=True)


def main(root):
    config = _config(root)
    collector = DashboardCollector(config, root / "project.yaml", root)
    runs = config.paths.workspace / "runs"
    for i in range(3):
        (runs / f"empty-{i}").mkdir(parents=True)
    measure("3 empty runs", collector.list_runs)
    run = runs / "mixed"
    run.mkdir()
    (run / "task-request.json").write_text('{"status":"completed"}', encoding="utf-8")
    checkpoint = {
        "units": {i: {"state": "failed" if i % 3 else "succeeded", "translation": "你好" * 8}
                  for i in range(10000)},
        "batches": [{"batch_id": str(i // 4), "input_tokens": i,
                     "state": ("planned", "submitted", "failed", "succeeded")[i % 4]} for i in range(20000)],
        "metrics": {"requests": 5000},
    }
    (run / "checkpoint.json").write_text(json.dumps(checkpoint), encoding="utf-8")
    measure("10k units, 20k events", lambda: collector.run_detail("mixed"))
    reports = config.paths.output / "preview" / "mixed" / "reports"
    reports.mkdir(parents=True)
    issues = [{"relative_path": str(i), "code": "abc", "message": "wrong", "details": {"i": i}}
              for i in range(25000)]
    (reports / "qa-report.json").write_text(json.dumps({"issues": issues}), encoding="utf-8")
    measure("25k QA, first page", lambda: collector.qa_issues("mixed"))

    handler = object.__new__(DashboardServer.handler_class)
    page = []
    handler._send = lambda data, mime: page.append(data)
    def render():
        handler._static("index.html", "text/html")
        return page.pop()
    measure("warm static handler", render, 51)
    for size in (1, 100):
        with TemporaryDirectory() as folder:
            cases = [("menu.mo", f"k{i}", f"Экран {i}", "") for i in range(size)]
            project = _Project(Path(folder), cases)
            service = review_service(project.config)
            edits = {u.stable_identity: "屏幕" for u in project.units}
            def commit():
                result = service.commit(project.RUN_ID, edits, reason="verify")
                if result.written != size:
                    raise RuntimeError("review batch was refused")
                return result.committed_target_ids
            measure(f"commit {size} edits", commit, 11)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        main(Path(folder))
