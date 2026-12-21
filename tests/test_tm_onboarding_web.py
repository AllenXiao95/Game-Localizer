from __future__ import annotations

import json
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import yaml

from localizer.application.project_init import initialize_project
from localizer.web import DashboardServer
from localizer.web.server import build_collector


class OnboardingAPI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.config = root / "game" / "project.yaml"
        for variant in ("live", "test"):
            folder = root / variant
            folder.mkdir()
            (folder / "ui.json").write_text(json.dumps([
                {"key": "one", "original": "Hello", "translation": "你好"},
                {"key": "two", "original": "Bye", "translation": ""},
            ]), encoding="utf-8")
        initialize_project(
            self.config.parent, project_id="demo", source=root / "live",
            adapters=["paratranz_json"], source_locale="en-US", target_locale="zh-Hans",
        )
        data = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        del data["paths"]["source"]
        data["paths"].update(sources={v: str(root / v) for v in ("live", "test")}, default_variant="live")
        self.config.write_text(yaml.safe_dump(data), encoding="utf-8")
        self.collector = build_collector(self.config, self.root)
        self.tm = self.collector.config.tm.database

    def start(self, enabled=True):
        self.server = DashboardServer(self.collector, port=0, enable_tasks=enabled).start_background()
        self.addCleanup(self.server.stop)

    def post(self, payload, *, action="preview", status=200, header=True):
        client = HTTPConnection(*self.server.address, timeout=10)
        try:
            headers = {"Content-Type": "application/json"}
            if header:
                headers["X-Localizer-Action"] = "1"
            client.request("POST", f"/api/tm/onboard/{action}", json.dumps(payload).encode(), headers)
            response = client.getresponse()
            result = json.loads(response.read())
            self.assertEqual(status, response.status, result)
            return result
        finally:
            client.close()

    def test_read_only_rejects_both_routes(self):
        self.start(False)
        self.post({}, status=405)
        self.post({}, action="apply", status=405)
        self.assertFalse(self.tm.exists())

    def test_scoped_preview_and_admission_protects_shared_tm(self):
        self.start()
        self.post({}, header=False, status=403)
        for bad in ({"variant": "missing"}, {"source_path": str(self.root)}, {"seed": None},
                    {"seed": "local.json"}, {"seed": {"schema_version": 1, "entries": [], "project_id": "bad"}}):
            self.post(bad, status=400)
        review = self.post({"variant": "live"})
        self.assertEqual("live", review["variant"])
        self.assertEqual({"candidate": 1, "pending": 1}, review["counts"])
        approve = {"variant": "live", "accepted_by": "reviewer", "fingerprint": review["fingerprint"]}
        self.post({**approve, "variant": "test"}, action="apply", status=400)
        self.post({**approve, "accepted_by": ""}, action="apply", status=400)
        self.post({**approve, "fingerprint": ""}, action="apply", status=400)
        with patch.object(self.server.task_services["test"], "_local_busy", return_value=True):
            self.post(approve, action="apply", status=400)
        self.assertFalse(self.tm.exists())
        result = self.post(approve, action="apply")
        self.assertEqual(1, result["written"])
        self.post(approve, action="apply", status=400)
        self.assertEqual(1, self.post({"variant": "test"})["plan"]["tm_hits"])

    def test_round_trip_uploaded_template_and_expired_preview(self):
        self.start()
        check = self.post({})
        request = {"template": True, "fingerprint": check["fingerprint"]}
        template = self.post(request)
        self.assertEqual(["", ""], [row["translation"] for row in template["entries"]])
        template["entries"][1]["translation"] = "再见"
        preview = self.post({"seed": template})
        self.assertTrue(preview["can_apply"])
        self.assertEqual("seed", preview["input"])
        commit = {"fingerprint": preview["fingerprint"], "accepted_by": "tester", "seed": template}
        template["entries"][1]["translation"] = "再会"
        self.post(commit, action="apply", status=400)
        self.assertFalse(self.tm.exists())
        template["entries"][1]["translation"] = "再见"
        self.assertEqual(1, self.post(commit, action="apply")["written"])
        self.post(request, status=400)
        latest = self.post({})
        self.assertEqual(0, latest["plan"]["pending_units"])
        self.assertEqual({"candidate": 1, "covered": 1}, latest["counts"])
