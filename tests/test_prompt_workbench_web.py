"""The real Dashboard transport and the managed WebView share one prompt workflow."""
import json
import shutil
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import yaml

from localizer.application.prompt_proposal import PromptProject
from localizer.application.prompt_workbench import compare
from localizer.config import load_project_config
from localizer.desktop_sidecar import _DesktopServer
from localizer.web import DashboardServer
from localizer.web.server import build_collector


class PromptWebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.game = self.root / "game"
        shutil.copytree(Path(__file__).resolve().parents[1] / "projects/example", self.game,
                        ignore=shutil.ignore_patterns(".localizer", "__pycache__"))
        self.path = self.game / "project.yaml"
        config = yaml.safe_load(self.path.read_bytes())
        config["environment"]["auto_discover"] = False
        self.path.write_text(yaml.safe_dump(config), encoding="utf-8")
        self.case = {"schema_version": 1, "id": "game.start", "source_locale": "en-US",
                     "target_locale": "zh-Hans", "domain": "ui", "source": "Start %s",
                     "references": ["开始 %s"],
                     "provenance": {"kind": "synthetic", "license": "CC0"},
                     "assertions": [{"name": "placeholder_integrity", "severity": "hard"}]}
        self.inputs = dict(suite="dev", cases=json.dumps(self.case),
                           before=json.dumps({"case_id": "game.start", "text": "开始"}),
                           after=json.dumps({"case_id": "game.start", "text": "开始 %s"}))
        self.headers = {"Content-Type": "application/json", "X-Localizer-Action": "1"}
        self.decision = {"reviewer": "tester", "confirm": True}

    def start(self, *, desktop=False, writable=True):
        collector = build_collector(self.path, self.root)
        if desktop:
            self.server = _DesktopServer(collector, base_config=load_project_config(self.path), writable=writable)
        else:
            self.server = DashboardServer(collector, port=0, enable_tasks=writable)
        self.server.start_background()
        self.addCleanup(self.server.stop)

    def post(self, action, status=200, *, headers=None, raw=None, **payload):
        with closing(HTTPConnection(*self.server.address, timeout=15)) as connection:
            content = json.dumps(payload) if raw is None else raw
            connection.request("POST", "/api/prompt/" + action, content, {**self.headers, **(headers or {})})
            response = connection.getresponse()
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def draft(self):
        snapshot = self.post("inspect")["snapshot"]
        proposal = self.post("scaffold", snapshot=snapshot, style="Concise UI verbs.", samples=0)
        return dict(snapshot=snapshot, proposal=proposal)

    def test_inspect_edit_evaluate_lock_and_detect_drift(self):
        self.start()
        source = PromptProject(self.path)
        with patch("localizer.application.prompt_proposal.inspect_resources", side_effect=AssertionError):
            inventory = self.post("inspect")
        self.assertEqual(inventory["bundle"], source.manifest)
        self.assertNotIn("originals", inventory)
        snapshot = inventory["snapshot"]
        materials = self.post("materials", snapshot=snapshot, proposal=None)["originals"]
        self.assertEqual({k: v.encode() for k, v in materials.items()}, source.files)
        changes = {k: text + "\n# Candidate\n" for k, text in materials.items()}
        proposal = self.post("propose", snapshot=snapshot, materials=changes)
        self.assertEqual(set(proposal["patches"]), set(changes))
        self.assertEqual(proposal, self.post("review", snapshot=snapshot, proposal=json.dumps(proposal)))
        draft = dict(snapshot=snapshot, proposal=proposal)
        self.assertEqual(self.post("materials", **draft)["changes"], changes)
        report = self.post("evaluate", **draft, **self.inputs)
        files = {}
        for key in ("cases", "before", "after"):
            path = self.root / (key + ".json")
            path.write_text(self.inputs[key], encoding="utf-8")
            files[key] = [path] if key == "cases" else path
        self.assertEqual(report, compare(source, proposal, **files))
        self.assertTrue(report["gate_passed"])
        self.assertEqual(report["comparison"]["delta"]["hard_failures"], -1)
        self.assertFalse(source.directory.exists())
        self.assertEqual(PromptProject(self.path).files, source.files)
        record = self.post("accept", **draft, **self.inputs, **self.decision, review_id=report["review_id"])
        self.assertEqual(record["baseline_id"], self.post("inspect")["baseline"]["baseline_id"])
        self.assertEqual(PromptProject(self.path).editable_materials(), changes)
        self.post("accept", 409, **draft, **self.inputs, **self.decision, review_id=report["review_id"])
        source.paths["background"].write_text("External edit", encoding="utf-8")
        self.assertEqual(self.post("inspect")["baseline"]["status"], "drift")

    def test_blocked_forged_changed_and_busy_decisions_never_write(self):
        self.start()
        draft = self.draft()
        review = self.post("evaluate", **draft, **self.inputs)["review_id"]
        bad = {**self.inputs, "after": self.inputs["before"], "before": self.inputs["after"]}
        failed = self.post("evaluate", **draft, **bad)
        self.assertFalse(failed["gate_passed"])
        self.assertTrue(failed["comparison"]["regressions"])
        self.post("accept", 400, **draft, **bad, **self.decision, review_id=failed["review_id"])
        data = dict(**draft, **self.inputs, **self.decision, review_id=review)
        for update in ({"confirm": 1}, {"review_id": "x"}, {"reviewer": ""},
                       {"after": self.inputs["before"]}, {"gate_passed": True}):
            self.post("accept", 400, **{**data, **update})
        with patch.object(self.server.tasks, "_local_busy", return_value=True):
            self.post("accept", 409, **data)
            self.post("reject", 409, **draft, **self.decision)
        self.assertFalse(PromptProject(self.path).directory.exists())
        self.post("reject", **draft, **self.decision)
        self.post("accept", 400, **data)
        self.assertEqual(self.post("inspect")["baseline"]["status"], "unlocked")

    def test_no_paths_secret_echo_locked_answers_or_duplicate_fields(self):
        self.start()
        draft = self.draft()
        secret = "password: do-not-return-this"
        for args in ({"materials": {"prompt": secret}}, {"materials": {"../rules": "x"}},
                     {"path": str(self.path)}, {"materials": {"prompt": []}}):
            self.assertNotIn(secret, str(self.post("propose", 400, snapshot=draft["snapshot"], **args)))
        self.post("inspect", 400, raw='{"variant":"","variant":""}')
        self.post("scaffold", 400, snapshot=draft["snapshot"], samples=True, style="safe")
        self.post("evaluate", 400, **draft, **{**self.inputs, "cases": str(self.path)})
        locked = {**self.inputs, "suite": "locked"}
        safe = self.post("evaluate", **draft, **locked)
        self.assertNotIn(self.case["references"][0], str(safe))
        copied = self.post("propose", snapshot=draft["snapshot"], materials={"prompt": self.case["references"][0]})
        self.post("evaluate", 400, **{**draft, "proposal": copied}, **locked)
        (self.game / "prompt.md").write_text(secret, encoding="utf-8")
        info = self.post("inspect")
        self.assertFalse(info["valid"])
        self.assertNotIn(secret, str(info))
        self.assertNotIn(secret, str(self.post("materials", 400, snapshot=info["snapshot"], proposal=None)))
        self.post("propose", 409, snapshot=draft["snapshot"], materials={"prompt": "safe"})

    def test_project_snapshot_and_environment_cannot_be_silently_rebound(self):
        raw = yaml.safe_load(self.path.read_bytes())
        raw["paths"]["sources"] = {"a": raw["paths"].pop("source"), "b": "other"}
        raw["paths"]["default_variant"] = "a"
        self.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        self.start()
        other = self.post("inspect", variant="b")["snapshot"]
        self.post("scaffold", 409, snapshot=other, samples=1, style="Short.", variant="a")
        snapshot = self.post("inspect", variant="a")["snapshot"]
        self.post("scaffold", snapshot=snapshot, samples=1, style="Short.", variant="a")
        self.post("inspect", 400, variant="not-a-variant")
        self.path.write_bytes(self.path.read_bytes() + b"\n# edit\n")
        self.post("propose", 409, snapshot=snapshot, materials={"prompt": "New."})
        raw["project"]["id"] = "another-project"
        self.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        self.post("inspect", 409)

    def test_origin_host_and_action_headers_required(self):
        self.start()
        for headers in ({"Host": "untrusted.invalid"}, {"Origin": "https://untrusted.invalid"},
                        {"X-Localizer-Action": ""}):
            self.post("inspect", 403, headers=headers)
        self.post("inspect", 415, headers={"Content-Type": "text/plain"})

    def test_read_only_denied(self):
        self.start(writable=False)
        self.post("inspect", 405)
        self.post("accept", 405)

    def test_desktop_rejects_uploads_without_parsing_or_waiting_for_the_body(self):
        self.start(desktop=True)
        with patch("localizer.web.server_impl.prompt_request", side_effect=AssertionError) as dispatch:
            # The window can still be uploading a patch when the session check fails.
            self.post("accept", 403, raw="invalid input" * 4000)
            with closing(HTTPConnection(*self.server.address, timeout=5)) as connection:
                connection.putrequest("POST", "/api/prompt/accept")
                connection.putheader("Content-Length", "16384")
                connection.endheaders()
                response = connection.getresponse()
                self.assertEqual(403, response.status)
                self.assertEqual("close", response.getheader("Connection"))
                self.assertEqual({"error": "desktop_session_required"}, json.load(response))
            dispatch.assert_not_called()

    def test_managed_desktop_uses_session_for_entire_workflow(self):
        self.start(desktop=True)
        self.post("inspect", 403)
        self.headers["X-Localizer-Session"] = self.server.session.token
        draft = self.draft()
        review = self.post("evaluate", **draft, **self.inputs)
        data = dict(**draft, **self.inputs, **self.decision, review_id=review["review_id"])
        self.post("accept", 403, headers={"X-Localizer-Session": "wrong"}, **data)
        self.server.session.closing = True
        self.post("accept", 409, **data)
        self.server.session.closing = False
        record = self.post("accept", **data)
        self.assertEqual(self.post("inspect")["baseline"]["baseline_id"], record["baseline_id"])
