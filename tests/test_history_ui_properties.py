"""Properties of the persisted dashboard, its delivery boundary and browser extensions."""
import itertools
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from localizer.web import DashboardServer, server
from localizer.web.collector import DashboardCollector, RunRef
from localizer.web.dashboard_server import render_dashboard_html


class DashboardProperties(unittest.TestCase):
    def test_publish_receipt_dominates_earlier_evidence_after_restart(self):
        # #26 (8d2aaf2). A completed task is not necessarily a successful publish.
        statuses = ("queued", "running", "completed", "failed", "unknown")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = RunRef("selected", root, None, root)
            path = root / "publish-result.json"
            for status, passed, n in itertools.product(statuses, (True, False, None), range(5)):
                targets = [{"status": "ok", "objects": [{"skipped": bool(i % 2)}]} for i in range(n)]
                if passed is False:
                    targets[::2] = [{"status": "failed"} for _ in targets[::2]]
                receipt = {"status": status, "result": {"passed": passed, "targets": targets}}
                path.write_text(json.dumps(receipt), encoding="utf-8")
                expected = "blocked"
                if status in {"queued", "running"}:
                    expected = "running"
                elif status == "completed" and passed:
                    expected = "done"
                for built, qa_ok in itertools.product((True, False), repeat=2):
                    with self.subTest(status=status, passed=passed, n=n, built=built, qa_ok=qa_ok):
                        fresh = object.__new__(DashboardCollector)
                        stage = fresh._current_stage(
                            ref, {}, {"available": True, "passed": qa_ok},
                            {"available": built}, fresh._publish_summary(ref),
                        )
                        self.assertEqual(("publish", expected), (stage["key"], stage["state"]))
                        if status == "completed" and passed is not None:
                            self.assertIn(f"{n if passed else (n + 1) // 2} 个 target", stage["note"])

    def test_public_handler_never_sends_a_partial_review_ui(self):
        # #48 (e0c4576). Exercise the public presentation handler, including after a good load.
        handler = object.__new__(DashboardServer.handler_class)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "static"
            shutil.copytree(server.STATIC_ROOT, root)
            assets = ("review-recovery.js", "project-history.js")
            with patch.object(server, "STATIC_ROOT", root):
                for states in itertools.product(("ok", "missing", "corrupt"), repeat=len(assets)):
                    with self.subTest(states=states):
                        for name, state in zip(assets, states):
                            path = root / name
                            if state == "missing":
                                path.unlink(missing_ok=True)
                            else:
                                path.write_bytes(b"\xff" if state == "corrupt" else name.encode())
                        handler._send, handler._json = Mock(), Mock()
                        handler._static("index.html", "text/html")
                        if all(state == "ok" for state in states):
                            handler._json.assert_not_called()
                            for name in assets:
                                self.assertTrue(name.encode() in handler._send.call_args.args[0], name)
                        else:
                            self.assertFalse(handler._send.called, "served a partial dashboard")
                            self.assertEqual(500, handler._json.call_args.kwargs["status"])
                            self.assertEqual("invalid_asset", handler._json.call_args.args[0]["error"])

    @unittest.skipUnless(shutil.which("node"), "Node.js required for dashboard extensions")
    def test_rendered_extensions(self):
        harness = Path(__file__).parent / "fixtures" / "dashboard-properties.js"
        result = subprocess.run(
            ["node", str(harness)], input=render_dashboard_html("<body></body>"),
            capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(0, result.returncode, result.stderr)
