"""Real HTTP boundaries of the optional TM maintenance action."""
from contextlib import closing
from http.client import HTTPConnection
import json
from unittest.mock import patch

from localizer.application.tm_audit import audit_tm
from localizer.web import DashboardServer
from localizer.web.server import build_collector
from tests.test_tm_audit import StoreCase


class AuditWebTests(StoreCase):
    def start(self, enabled=True):
        self.server = DashboardServer(build_collector(self.path, self.root), port=0,
                                      enable_tasks=enabled).start_background()
        self.addCleanup(self.server.stop)

    def post(self, payload, status=200, header=True):
        with closing(HTTPConnection(*self.server.address, timeout=8)) as client:
            headers = {"Content-Type": "application/json"}
            if header:
                headers["X-Localizer-Action"] = "1"
            client.request("POST", "/api/tm/audit", json.dumps(payload), headers)
            response = client.getresponse()
            result = json.load(response)
            self.assertEqual(status, response.status, result)
            return result

    def test_dashboard_returns_the_same_snapshot_and_writes_no_report(self):
        self.write(self.entry(translation=""))
        self.start()
        before = self.before()
        for scope in ("active", "tm", "all"):
            self.assertEqual(audit_tm(self.config, scope=scope), self.post({"scope": scope}))
        self.assertEqual(before, self.before())

    def test_only_a_configured_variant_and_known_scope_are_accepted(self):
        self.start()
        self.post({}, status=403, header=False)
        self.post({"scope": "x" * 1024}, status=413)
        for bad in ({"variant": "missing"}, {"scope": "repair"}, {"scope": []}, {"variant": []},
                    {"database": "elsewhere"}, {"report": "out.json"}, {"source": "."}, {"sql": "SELECT 1"}):
            self.post(bad, status=400)
        self.assertIn("store_missing", self.post({})["summary"]["findings_by_code"])
        self.assertFalse(self.db.exists())

    def test_duplicate_audit_does_not_block_or_start_another_scan(self):
        self.start()

        def simultaneous(config, *, scope):
            self.post({}, status=400)
            return audit_tm(config, scope=scope)

        with patch("localizer.application.tm_audit.audit_tm", side_effect=simultaneous) as run:
            self.post({})
            run.assert_called_once()
        self.post({})
        self.assertFalse(self.db.exists())

    def test_remote_dashboard_mode_has_no_maintenance_endpoint(self):
        self.start(False)
        self.post({}, status=405)
        self.assertFalse(self.db.exists())
