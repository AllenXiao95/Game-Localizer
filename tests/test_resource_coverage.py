"""Regression cases for embedded translations, project inventories and dashboard admissions."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, _retirement_candidates
from localizer.application.local_build import BuildMode
from localizer.application.project_init import initialize_project
from localizer.application.project_runner import ProjectRunner
from localizer.application.tm_onboarding import TMOnboarding
from localizer.config import load_project_config
from localizer.infrastructure.atomic_io import AtomicWriteError
from localizer.ports.provider import ProviderResponse
from localizer.web import DashboardServer
from localizer.web.server import build_collector


class CoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "data"
        self.config = self.root / "demo" / "project.yaml"

    def write(self, rel, text):
        path = self.data / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def init(self, adapter, **options):
        initialize_project(self.config.parent, source=self.data, project_id="demo", adapters=[adapter],
                           source_locale="en-US", target_locale="zh-Hans", adapter_options={adapter: options})
        return load_project_config(self.config)

    def test_paradox_stale_translation_is_not_used_after_retirement_or_failed_retry(self):
        original = 'l_english:\n MENU:0 "Start Game"\n'
        path = self.write("english/menu_l_english.yml", original)
        pair = self.write("simp_chinese/menu_l_simp_chinese.yml", 'l_simp_chinese:\n MENU:0 "开始游戏"\n')
        config = self.init("paradox_yml")
        onboarding = TMOnboarding(config)
        initial = onboarding.preview()
        self.assertEqual({"unverified_pair": 1}, initial.summary["plan"]["withheld_translations"])
        onboarding.apply(fingerprint=initial.summary["fingerprint"], accepted_by="test")
        runner = ProjectRunner(config)
        self.assertEqual(1, runner.plan().tm_hits)
        path.write_bytes(original.replace("Start Game", "Restart Game").encode())
        plan = runner.plan()
        self.assertEqual({"stale_embedded": 1}, plan.as_dict()["withheld_translations"])
        self.assertIsNone(plan.pending[0].translation)
        self.assertEqual({"protected": 1}, onboarding.preview().summary["counts"])
        with SQLiteTranslationMemory(config.tm.database) as tm:
            self.assertEqual(1, tm.retire_stale_formal_entries(_retirement_candidates(plan.resources)))
        self.assertEqual({"protected": 1}, onboarding.preview().summary["counts"])
        self.assertEqual(1, len(runner.plan().pending))
        provider = Mock()
        provider.translate.return_value = ProviderResponse("invalid answer")
        result = ProjectRunner(config, provider=provider).run(mode=BuildMode.PREVIEW, run_id="failed")
        self.assertEqual(1, result.failed_units)
        self.assertTrue(result.build.rendered)
        self.assertNotIn("开始游戏", result.build.rendered[0].read_text(encoding="utf-8-sig"))
        self.assertIn("开始游戏", pair.read_text(encoding="utf-8"))
        path.write_bytes(original.encode())
        self.assertEqual(1, runner.plan().tm_hits)
        self.assertEqual(["开始游戏"], list(runner.plan().translations.values()))

    def test_inline_translation_cannot_override_a_changed_source(self):
        def update(text):
            self.write("game.json", json.dumps([{"key": "A", "original": text, "translation": "开始"}]))
        update("Start")
        config = self.init("paratranz_json")
        onboarding = TMOnboarding(config)
        review = onboarding.preview()
        onboarding.apply(fingerprint=review.summary["fingerprint"], accepted_by="test")
        update("Restart")
        plan = ProjectRunner(config).plan()
        self.assertFalse(plan.translations)
        self.assertEqual({"stale_embedded": 1}, plan.as_dict()["withheld_translations"])
        self.assertEqual("protected", onboarding.preview().rows[0]["status"])

    def test_web_onboarding_shows_gaps_and_expires_review_on_inventory_change(self):
        self.write("en/menu.yaml", "title: Welcome\narray: [{id: 1, line: Hello}]\n")
        self.write("zh/menu.yaml", "title: 欢迎\n")
        self.write("en/empty.yml", "price: 3.50\n")
        self.write("en/unknown.yml", "unsupported\n")
        config = self.init("yaml", layout="paired", mapping={"source_directory": "en", "target_directory": "zh"})
        server = DashboardServer(build_collector(self.config, self.root), port=0, enable_tasks=True).start_background()
        self.addCleanup(server.stop)

        def post(action, data, status=200):
            client = HTTPConnection(*server.address, timeout=10)
            try:
                client.request("POST", "/api/tm/onboard/" + action, json.dumps(data).encode(),
                               {"Content-Type": "application/json", "X-Localizer-Action": "1"})
                response = client.getresponse()
                result = json.loads(response.read())
                self.assertEqual(status, response.status, result)
                return result
            finally:
                client.close()

        review = post("preview", {})
        coverage = review["plan"]["resource_coverage"]
        self.assertEqual(["en/empty.yml"], coverage["empty_files"])
        self.assertEqual(["en/unknown.yml"], coverage["unrecognized_files"])
        self.assertEqual(["zh/menu.yaml"], coverage["paired_files"])
        self.assertEqual(["en/menu.yaml · /array"], coverage["skipped_sections"])
        self.assertEqual({"candidate": 1}, review["counts"])
        self.write("en/other.yml", "another unsupported file\n")
        post("apply", {"fingerprint": review["fingerprint"], "accepted_by": "test"}, 400)
        self.assertFalse(config.tm.database.exists())
        updated = post("preview", {})
        self.assertEqual(1, post("apply", {"fingerprint": updated["fingerprint"], "accepted_by": "test"})["written"])
        self.assertEqual(1, post("preview", {})["plan"]["tm_hits"])

    def test_target_collision_blocks_planning_before_any_tm_or_model_write(self):
        self.write("a.yaml", "name: Hello\n")
        self.write("b.yaml", "name: Hello\n")
        config = self.init("yaml")
        with patch("localizer.adapters.resources.yaml_resource.YamlResourceAdapter.plan_destination",
                   return_value=self.root / "same.yml"), self.assertRaises(AtomicWriteError):
            ProjectRunner(config).plan()
        self.assertFalse(config.tm.database.exists())
