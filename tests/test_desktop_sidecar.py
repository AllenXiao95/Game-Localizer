import json
import os
import queue
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import yaml

from localizer.config.loader import ConfigLoadError, load_project_config, read_project_config
from localizer.desktop_sidecar import DashboardCollector, _DesktopServer, main


ROOT = Path(__file__).resolve().parents[1]


class DesktopSidecarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        project = self.root / "projects" / "测试 project"
        shutil.copytree(ROOT / "projects" / "example", project)
        self.config = project / "project.yaml"
        # The regular loader would discover this invalid file from either variant.
        (self.root / "pyproject.toml").touch()
        (self.root / ".env").write_text("not a dotenv assignment", encoding="utf-8")

    def test_regular_loader_keeps_its_environment_behavior(self):
        self.assertEqual(read_project_config(self.config).project.id, "example-game")
        with self.assertRaises(ConfigLoadError):
            load_project_config(self.config)

    def test_project_config_requires_the_active_window_session(self):
        (self.root / ".env").write_text("# local fixture", encoding="utf-8")
        base = load_project_config(self.config)
        collector = DashboardCollector(base, self.config, self.root)
        original = self.config.read_bytes()
        with _DesktopServer(collector, base_config=base, writable=True) as server:
            for path in ("/api/config", "/api/config/tokenizer", "/api/config/tokenizer/download",
                         "/api/config/validate", "/api/config/save", "/api/tm/audit"):
                with self.subTest(path=path), closing(HTTPConnection(*server.address, timeout=5)) as http:
                    http.request("GET" if path in ("/api/config", "/api/config/tokenizer") else "POST", path, "{}", {
                        "Content-Type": "application/json", "X-Localizer-Action": "1",
                        "X-Localizer-Session": "other-window",
                    })
                    response = http.getresponse()
                    self.assertEqual(response.status, 403)
                    self.assertEqual(json.load(response), {"error": "desktop_session_required"})
            with closing(HTTPConnection(*server.address, timeout=5)) as http:
                http.request("GET", "/api/config", headers={"X-Localizer-Session": server.session.token})
                response = http.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)["project_id"], "example-game")
        self.assertEqual(original, self.config.read_bytes())

    def test_managed_project_creation_never_overwrites_or_reads_ambient_dotenv(self):
        source = self.root / "游戏资源"
        source.mkdir()
        (source / "menu.json").write_text(
            '[{"id":1,"en":"Play","zh":"开始"}]', encoding="utf-8"
        )
        projects = self.root / "projects"
        args = ["desktop-init", "--managed", "--project-root", str(projects)]
        spec = {
            "project_id": "harbor", "name": "港湾", "game_version": "1.0", "source": str(source),
            "source_locale": "en-US", "target_locale": "zh-Hans", "adapters": ["paratranz_json"],
            "adapter_options": {"paratranz_json": {
                "key_field": "id", "source_field": "en", "translation_field": "zh",
            }},
        }

        def attempt(settings, start="start\n"):
            data = start + json.dumps(settings, ensure_ascii=False) + "\n"
            with patch("sys.stdin", StringIO(data)), patch("sys.stdout", new_callable=StringIO) as out:
                code = main(args)
                return code, out.getvalue().strip()

        self.assertEqual((1, ""), attempt(spec, "shutdown\n"))
        for change in ({"project_id": "../escape"}, {"project_id": "CON"},
                       {"directory": str(self.root)}, {"source_locale": "zh-Hans"},
                       {"adapters": ["missing"]}):
            self.assertEqual((2, "invalid"), attempt({**spec, **change}))
        self.assertEqual((2, "overlap"), attempt({**spec, "source": str(projects)}))
        self.assertFalse((self.root / "escape").exists())
        self.assertFalse((projects / "harbor").exists())
        self.assertEqual((0, "created"), attempt(spec))
        path = projects / "harbor" / "project.yaml"
        created = load_project_config(path)
        self.assertEqual("港湾", created.project.name)
        self.assertTrue(created.provider.needs_setup)
        self.assertFalse(created.tm.database.exists())
        self.assertEqual((2, "exists"), attempt({**spec, "name": "changed"}))
        self.assertEqual("港湾", read_project_config(path).project.name)

    def test_invalid_config_emits_no_handshake_or_input_values(self):
        self.config.write_text("project: [private-test-value", encoding="utf-8")
        with patch("sys.stdout", new_callable=StringIO) as out, patch(
            "sys.stderr", new_callable=StringIO
        ) as err:
            self.assertEqual(main(["desktop-server", "--config", str(self.config)]), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("project YAML", err.getvalue())
        self.assertNotIn("private-test-value", err.getvalue())

    def test_managed_child_rechecks_selected_path(self):
        wrong_type = self.config.with_suffix(".txt")
        wrong_type.write_bytes(self.config.read_bytes())
        folder = self.root / "folder.yaml"
        folder.mkdir()
        for path in (wrong_type, folder, self.root / "gone.yaml"):
            with self.subTest(path=path), patch("sys.stdin", StringIO("start\n")), patch(
                "sys.stdout", new_callable=StringIO
            ) as out, patch("sys.stderr", new_callable=StringIO) as err:
                self.assertEqual(main(["desktop-server", "--managed", "--config", str(path)]), 2)
                self.assertEqual(out.getvalue(), "")
                self.assertTrue(err.getvalue())
        # The original console entry accepts a YAML configuration with a custom filename.
        with patch("sys.stdin", StringIO("shutdown\n")), patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(main(["desktop-server", "--config", str(wrong_type)]), 0)

    def test_unavailable_adapter_has_a_specific_redacted_startup_diagnostic(self):
        data = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        data["resources"]["adapters"][0]["type"] = "private-project-adapter"
        self.config.write_text(yaml.safe_dump(data), encoding="utf-8")
        with patch("sys.stdin", StringIO("start\n")), patch("sys.stdout", new_callable=StringIO) as out, patch(
            "sys.stderr", new_callable=StringIO
        ) as err:
            self.assertEqual(main(["desktop-server", "--managed", "--config", str(self.config)]), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue().strip(), "Invalid or unavailable resource adapter type.")

    def test_directory_selection_is_rechecked_by_the_child(self):
        other = self.root / "other"
        other.mkdir()
        for root, success in [(other, False), (self.config, False), (self.root / "gone", False), (self.root, True)]:
            with self.subTest(root=root), patch("sys.stdin", StringIO("start\nshutdown\n")), patch(
                "sys.stdout", new_callable=StringIO
            ) as out, patch("sys.stderr", new_callable=StringIO) as err:
                code = main(["desktop-server", "--managed", "--project-root", str(root), "--config", str(self.config)])
                if success:
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(out.getvalue())["config_path"], str(self.config.resolve()))
                else:
                    self.assertEqual(code, 2)
                    self.assertEqual(out.getvalue(), "")
                    self.assertIn("selected directory", err.getvalue())

    def test_managed_child_requires_its_parent_before_reading_the_project(self):
        with patch("sys.stdin", StringIO("")), patch("localizer.desktop_sidecar._serve") as serve:
            self.assertEqual(main(["desktop-server", "--managed", "--config", str(self.config)]), 1)
            serve.assert_not_called()
        with patch("sys.stdin", StringIO("start\nshutdown\n")), patch("sys.stdout", new_callable=StringIO) as out:
            self.assertEqual(main(["desktop-server", "--managed", "--config", str(self.config)]), 0)
        self.assertEqual(json.loads(out.getvalue())["config_path"], str(self.config.resolve()))

    def test_browser_launcher_opens_the_ready_dashboard(self):
        def open_dashboard(url):
            address = urlsplit(url)
            self.assertEqual((address.scheme, address.hostname, address.path), ("http", "127.0.0.1", "/"))
            with closing(HTTPConnection(address.hostname, address.port, timeout=5)) as connection:
                connection.request("GET", "/api/health")
                with connection.getresponse() as response:
                    self.assertEqual(json.load(response), json.loads(out.getvalue()))
            return True

        with patch("sys.stdin", StringIO("shutdown\n")), patch("sys.stdout", new_callable=StringIO) as out, patch(
            "sys.stderr", new_callable=StringIO
        ) as err, patch("localizer.desktop_sidecar.webbrowser.open", side_effect=open_dashboard) as browser:
            self.assertEqual(main(["desktop-server", "--config", str(self.config), "--open-browser"]), 0)
        browser.assert_called_once()
        self.assertIn(browser.call_args.args[0], err.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 1)

    def test_multivariant_handshake_read_only_and_parent_exit(self):
        settings = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        source = settings["paths"].pop("source")
        settings["paths"].update(sources={"live": source, "test": source}, default_variant="live")
        self.config.write_text(yaml.safe_dump(settings), encoding="utf-8")
        # SQLite normally creates -wal and -shm on the first read of a closed WAL database.
        database = read_project_config(self.config).for_variant("test").tm.database
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE sample (value TEXT)")
            db.commit()
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "localizer.desktop_sidecar", "desktop-server",
             "--config", str(self.config), "--port", "0"],
            cwd=self.root, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        with process:
            try:
                startup = queue.Queue()
                threading.Thread(target=lambda: startup.put(process.stdout.readline()), daemon=True).start()
                hello = json.loads(startup.get(timeout=20))
                # On Windows a venv can launch the serving interpreter via a redirector.
                # The packaged-process verifier checks the executable's exact PID.
                self.assertGreater(hello["pid"], 0)
                self.assertEqual(hello["project_id"], "example-game")
                self.assertEqual(hello["protocol_version"], 1)
                self.assertEqual(hello["mode"], "read_only")
                http = HTTPConnection("127.0.0.1", hello["port"], timeout=5)
                try:
                    http.request("GET", "/api/health")
                    self.assertEqual(json.load(http.getresponse()), hello)
                    http.request("GET", "/api/overview?variant=test")
                    overview = json.load(http.getresponse())
                    self.assertEqual(overview["project"]["active_variant"], "test")
                    self.assertTrue(overview["tm"]["live_stats_disabled"])
                    for endpoint in ("task-profiles", "tasks/run", "tasks/publish", "review/commit",
                                     "config/validate", "config/save", "config/tokenizer/download", "tm/audit"):
                        http.request("POST", "/api/" + endpoint, "{}", {
                            "Content-Type": "application/json", "X-Localizer-Action": "1",
                        })
                        response = http.getresponse()
                        self.assertEqual(response.status, 405, endpoint)
                        self.assertEqual(response.getheader("Connection"), "close")
                        response.read()
                    http.request("GET", "/api/health")
                    self.assertEqual(json.load(http.getresponse()), hello)
                finally:
                    http.close()
                process.stdin.close()
                self.assertEqual(process.wait(timeout=10), 0)
                self.assertEqual(process.stdout.read(), "")
                with self.assertRaises(OSError):
                    socket.create_connection(("127.0.0.1", hello["port"]), timeout=1).close()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
        after = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute the Dashboard script")
    def test_read_only_notice_survives_polling(self):
        html = (ROOT / "src/localizer/web/static/index.html").read_text("utf-8")
        start = html.index("function renderTaskStatus()")
        end = html.index("\nfunction ", start + 1)
        script = html[start:end] + """
const element = {textContent: ""};
const $ = () => element;
const tasks = [];
const selectedVariant = "";
const variantLabel = () => "example";
const readOnlyTaskNotice = "desktop read-only";
renderTaskStatus();
renderTaskStatus();
if (element.textContent !== readOnlyTaskNotice) process.exit(1);
"""
        subprocess.run([shutil.which("node"), "-e", script], check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute the Dashboard script")
    def test_publish_receipt_stays_read_only(self):
        source = (ROOT / "src/localizer/web/static/workflow-publish-ux.js").read_text("utf-8")
        start = source.index("function decoratePublish()")
        end = source.index("\n  if (window.LocalizerDashboard)", start)
        script = source[start:end] + """
const activeTab = "artifact", readOnlyTaskNotice = "desktop read-only";
const detail = {publish: {available: true, status: "completed", passed: true}};
const button = {disabled: false}, message = {};
const $ = (id) => ({publishRelease: button, publishMessage: message})[id];
const receiptPanel = () => "";
decoratePublish();
if (!button.disabled || message.textContent !== readOnlyTaskNotice) process.exit(1);
"""
        subprocess.run([shutil.which("node"), "-e", script], check=True, timeout=10)
