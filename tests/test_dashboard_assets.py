"""The assembled Dashboard always reflects the current on-disk assets."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from localizer.web import DashboardServer, server


class DashboardAssets(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "static"
        shutil.copytree(server.STATIC_ROOT, self.root)
        assets = patch.object(server, "STATIC_ROOT", self.root)
        assets.start()
        self.addCleanup(assets.stop)

    def page(self, error=None):
        handler = object.__new__(DashboardServer.handler_class)
        handler._json, handler._send = Mock(), Mock()
        handler._static("index.html", "text/html")
        if error:
            handler._send.assert_not_called()
            self.assertEqual(500, handler._json.call_args.kwargs["status"])
            self.assertEqual(error, handler._json.call_args.args[0]["error"])
        else:
            handler._json.assert_not_called()
            return handler._send.call_args.args[0]

    def test_every_asset_is_live_even_after_same_size_same_timestamp_edits(self):
        # e0c4576: never serve a previous success when a required file changes.
        baseline = self.page()
        for path in self.root.iterdir():
            with self.subTest(asset=path.name):
                original = path.read_bytes()
                probe = (b'{"phrases":[["probe","probe0"]]}' if path.suffix == ".json"
                         else b"/* probe0 */\n" + original)
                path.write_bytes(probe)
                stamp = path.stat().st_mtime_ns
                self.assertIn(b"probe0", self.page())
                path.write_bytes(probe.replace(b"probe0", b"probe1"))
                os.utime(path, ns=(stamp, stamp))
                self.assertIn(b"probe1", self.page())
                path.write_bytes(b"\xff")
                self.page("invalid_asset")
                path.unlink()
                self.page("missing_asset" if path.name == "index.html" else "invalid_asset")
                path.write_bytes(original)
                self.assertEqual(baseline, self.page())

    def test_invalid_catalogs_do_not_escape_the_asset_error_contract(self):
        path = self.root / "workflow-i18n.json"
        self.page()
        for broken in (b"[", b"[]", b'{"phrases":1}', b'{"phrases":[["orphan"]]}',
                       br'{"phrases":[["probe","\ud800"]]}'):
            with self.subTest(broken=broken):
                path.write_bytes(broken)
                self.page("invalid_asset")

    @unittest.skipUnless(shutil.which("node"), "Node.js required for locale behavior")
    def test_locale_round_trips_keep_pending_edits_and_ordered_substitutions(self):
        # 6f5b0ce, 71627f2: overlapping phrases, translated fragments and changing labels.
        (self.root / "workflow-i18n.json").write_text(
            '{"phrases":[["甲乙丙","丁戊"],["甲乙","short"],["丁戊","long"],["戊","tail"]]}',
            encoding="utf-8",
        )
        script = """
const assert = require('node:assert/strict');
const labels = Array.from({length: 700}, (_, i) => ({
  parentElement: {closest: () => null}, nodeValue: '甲乙丙 ' + i + ' 条',
}));
const pending = [];
const env = {
  navigator: {language: 'zh'}, Element: class {}, Node: {TEXT_NODE: 3}, NodeFilter: {SHOW_TEXT: 4},
  MutationObserver: class {observe() {} takeRecords() {return pending.splice(0)}},
  CustomEvent: class {}, document: {
    documentElement: {}, getElementById() {}, querySelector() {}, dispatchEvent() {},
    createTreeWalker() {let i = 0; return {nextNode: () => labels[i++]};}
  }
};
env.window = env;
require('node:vm').runInNewContext(require('node:fs').readFileSync(0, 'utf8'), env);
const api = env.LocalizerI18n;
for (const phrase of ['甲乙', '甲乙丙', '甲乙']) {
  api.setLocale('en-US');
  labels.forEach((node, i) => {
    assert.equal(node.nodeValue, (node.expected || 'long') + ' ' + i + ' items');
    node.nodeValue = phrase + ' ' + i + ' 条';
    node.expected = phrase === '甲乙' ? 'short' : 'long';
    pending.push({target: node, type: 'characterData'});
  });
  api.setLocale('zh-CN');
  labels.forEach((node, i) => assert.equal(node.nodeValue, phrase + ' ' + i + ' 条'));
}
"""
        runtime = self.page().split(b"<script>", 1)[1].split(b"</script>", 1)[0]
        result = subprocess.run(["node", "-e", script], input=runtime, capture_output=True, timeout=20)
        self.assertEqual(0, result.returncode, result.stderr.decode("utf-8"))
