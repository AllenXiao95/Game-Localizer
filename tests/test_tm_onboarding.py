"""Game onboarding is offline and inserts only reviewed gaps into the configured TM."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import yaml
from typer.testing import CliRunner

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMGuardError
from localizer.application.local_build import BuildMode
from localizer.application.project_init import initialize_project
from localizer.application.project_runner import ProjectRunner
from localizer.application.tm_onboarding import TMOnboarding
from localizer.cli.main import app
from localizer.config import load_project_config
from localizer.ports.provider import ProviderResponse


def _item(key, source, translation=""):
    return {"key": key, "original": source, "translation": translation}


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "resources"
        self.source.mkdir()
        self.game = self.root / "game"
        self.resource = self.source / "ui.json"
        self.data = [_item("start", "Start", "开始"), _item("exit", "Exit")]
        self.write()
        self.init(self.game)
        self.path = self.game / "project.yaml"
        self.config = load_project_config(self.path)
        self.tm = self.config.tm.database
        self.service = TMOnboarding(self.config)

    def init(self, directory, project_id="sample"):
        return initialize_project(
            directory, project_id=project_id, source=self.source, source_locale="en-US",
            target_locale="zh-Hans", adapters=["gettext", "paratranz_json", "paradox_yml"],
        )

    def write(self):
        self.resource.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")

    def apply(self, review, seed=None):
        return self.service.apply(seed, accepted_by="tester", fingerprint=review.summary["fingerprint"])

    def test_partial_game_reuses_tm_and_only_translates_gaps(self):
        self.data.append(_item("another.start", "Start"))
        self.write()
        before = self.resource.read_bytes()
        review = self.service.preview()
        self.assertEqual({"candidate": 1, "pending": 2}, review.summary["counts"])
        self.assertEqual(1, review.summary["plan"]["embedded_translations"])
        self.assertFalse(self.tm.parent.exists())
        self.assertEqual(before, self.resource.read_bytes())
        receipt = self.apply(review)
        self.assertEqual(1, receipt["written"])
        self.assertIsNone(receipt["backup"])
        self.assertEqual(before, self.resource.read_bytes())
        self.assertFalse(self.config.paths.workspace.exists())
        self.data[0]["translation"] = ""
        self.write()
        again = self.service.preview()
        self.assertEqual({"covered": 2, "pending": 1}, again.summary["counts"])
        self.assertEqual({"coordinate_exact": 1, "reviewed_source_exact": 1},
                         again.summary["plan"]["by_match_scope"])
        self.assertFalse(again.summary["can_apply"])
        with self.assertRaisesRegex(ValueError, "inspect again"):
            self.apply(review)
        with self.assertRaisesRegex(ValueError, "no candidates"):
            self.apply(again)
        with SQLiteTranslationMemory(self.tm, read_only=True) as tm:
            row = tm.lookup(receipt["identities"][0])
            self.assertTrue(row.is_formal and row.human_authored)
            self.assertEqual("reviewed", row.review_state)
            saved, = tm.connection.execute("SELECT value FROM metadata WHERE key = ?",
                                           ("tm_onboard_" + receipt["receipt_id"],)).fetchone()
            self.assertEqual("tester", json.loads(saved)["accepted_by"])
        provider = Mock()
        provider.translate.return_value = ProviderResponse("[1] 退出\n---END---")
        result = ProjectRunner(self.config, provider=provider).run(mode=BuildMode.PREVIEW, run_id="demo")
        self.assertTrue(result.build.quality_gate.passed)
        self.assertEqual(2, result.tm_hits)
        provider.translate.assert_called_once()
        self.assertEqual(["exit"], [u.logical_key for u in provider.translate.call_args.args[1]])
        output = json.loads(result.build.rendered[0].read_text(encoding="utf-8"))
        self.assertEqual(["开始", "退出", "开始"], [row["translation"] for row in output])
        with SQLiteTranslationMemory(self.tm, read_only=True) as tm:
            self.assertFalse(tm.lookup(ProjectRunner(self.config).plan().pending[0].stable_identity))

    def test_explicit_seed_only_imports_its_exact_subset_and_builds_offline(self):
        template = self.service.preview().template()
        self.assertTrue(all(not row["translation"] for row in template["entries"]))
        template["entries"] = [dict(template["entries"][1], translation="退出")]
        seed = self.service.loader.load_payload(template)
        self.assertEqual(1, self.apply(self.service.preview(seed), seed)["written"])
        review = self.service.preview()
        self.assertEqual({"candidate": 1, "covered": 1}, review.summary["counts"])
        self.assertEqual(["start"], [x["logical_key"] for x in review.template()["entries"]])
        receipt = self.apply(review)
        self.assertTrue(Path(receipt["backup"]).is_file())
        with SQLiteTranslationMemory(Path(receipt["backup"]), read_only=True) as backup:
            self.assertIsNone(backup.lookup(receipt["identities"][0]))
            self.assertEqual("退出", backup.lookup(seed[0].stable_identity).translation)
        self.data[0]["translation"] = ""
        self.write()
        provider = Mock()
        result = ProjectRunner(self.config, provider=provider).run(mode=BuildMode.RELEASE, run_id="full")
        provider.translate.assert_not_called()
        self.assertEqual(2, result.tm_hits)
        self.assertTrue(result.build.quality_gate.passed)
        self.assertIsNotNone(result.build.bundle)

    def test_seed_coordinate_source_qa_and_duplicate_errors_block_the_whole_batch(self):
        template = self.service.preview().template()
        first, second = template["entries"]
        for code, rows in (
            ("unknown_coordinate", [dict(second, relative_path="archive.json")]),
            ("unknown_coordinate", [dict(second, adapter_id="gettext")]),
            ("unknown_coordinate", [dict(second, logical_key="missing")]),
            ("stale_source", [dict(second, source_text="Close")]),
            ("duplicate_coordinate", [second, second]),
            ("placeholder_mismatch", [dict(second, translation="退出 {extra}")]),
            ("invalid_control_character", [dict(second, translation="退出\x00")]),
        ):
            with self.subTest(code=code):
                template["entries"] = [dict(first, translation="开始"), *rows]
                seed = self.service.loader.load_payload(template)
                review = self.service.preview(seed)
                self.assertIn(code, review.summary["issue_counts"])
                self.assertEqual(1, len(review.entries))
                with self.assertRaisesRegex(ValueError, "blocking"):
                    self.apply(review, seed)
                self.assertFalse(self.tm.exists())

    def test_rule_filters_normalization_and_glossary_use_build_qa(self):
        self.data[1]["translation"] = "回去"
        self.data.append(_item("debug", "Debug {x}", "调试"))
        self.write()
        self.config.rules.file.write_text(
            "schema_version: 1\nfilter_rules:\n"
            "  - {id: debug, reason: internal, key_pattern: '^debug$'}\n"
            "normalization_rules:\n  - {id: tidy, pattern: 开始, replacement: 启动}\n",
            encoding="utf-8",
        )
        self.config.glossary.file.write_text(
            "schema_version: 1\nterms:\n  - {source: Exit, target: 退出, source_locale: en-US, "
            "target_locale: zh-Hans, match_mode: exact, status: reviewed, provenance: human}\n",
            encoding="utf-8",
        )
        review = self.service.preview()
        self.assertEqual({"candidate": 1, "filtered": 1, "blocked": 1}, review.summary["counts"])
        self.assertEqual({"glossary_violation": 1}, review.summary["issue_counts"])
        self.assertEqual("启动", review.entries[0].translation)
        self.assertEqual("开始", review.rows[0]["original_translation"])
        self.assertEqual(2, len(review.template()["entries"]))
        external = self.service.loader.load_payload({"schema_version": 1, "entries": [
            dict(review.template()["entries"][0], logical_key="debug", source_text="Debug {x}",
                 translation="调试 {x}")
        ]})
        self.assertEqual({"filtered_coordinate": 1}, self.service.preview(external).summary["issue_counts"])
        self.data[1]["translation"] = ""
        self.write()
        self.assertEqual(1, self.apply(self.service.preview())["written"])
        repeat = self.service.preview()
        self.assertEqual({"covered": 1, "pending": 1, "filtered": 1}, repeat.summary["counts"])
        self.assertEqual("开始", repeat.rows[0]["original_translation"])
        self.assertEqual("启动", repeat.rows[0]["translation"])
        self.assertFalse(repeat.summary["can_apply"])
        self.data[0]["translation"] = "进入游戏"
        self.write()
        self.assertEqual("conflict", self.service.preview().rows[0]["status"])

    def test_changed_source_seed_rules_and_variant_invalidate_approval(self):
        preview = self.service.preview()
        with self.assertRaisesRegex(ValueError, "accepted-by"):
            self.service.apply(fingerprint=preview.summary["fingerprint"], accepted_by=" ")
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            self.service.apply(fingerprint="", accepted_by="reviewer")
        self.data[0]["translation"] = "启动"
        self.write()
        with self.assertRaisesRegex(ValueError, "inspect again"):
            self.apply(preview)
        seed = self.service.loader.load_payload(self.service.preview().template())
        seed = (replace(seed[0], translation="启动"),)
        with self.assertRaisesRegex(ValueError, "inspect again"):
            self.apply(self.service.preview(seed), (replace(seed[0], translation="开始"),))
        preview = self.service.preview()
        self.config.rules.file.write_text("schema_version: 1\n# different revision\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "inspect again"):
            self.apply(preview)
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        source = raw["paths"].pop("source")
        raw["paths"]["sources"] = {"one": source, "two": source}
        self.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        base = load_project_config(self.path)
        first = TMOnboarding(base.for_variant("one")).preview()
        self.service = TMOnboarding(base.for_variant("two"))
        with self.assertRaisesRegex(ValueError, "inspect again"):
            self.apply(first)
        self.assertFalse(self.tm.exists())

    def test_current_locked_stale_and_cross_game_records_cannot_be_overwritten(self):
        self.data.extend([_item("next", "Next", "下一个"), _item("save", "Save", "保存")])
        self.write()
        first, second, _ = self.service.preview().entries
        locked = replace(first, origin="paratranz", review_state="locked", translation="启动")
        stale = replace(second, source_text="Before", source_fingerprint="stale", translation="之前")
        with SQLiteTranslationMemory(self.tm) as tm:
            tm.upsert_many([locked, stale])
        review = self.service.preview()
        self.assertEqual({"conflict": 1, "protected": 1, "candidate": 1, "pending": 1},
                         review.summary["counts"])
        self.assertEqual("启动", review.rows[0]["current_translation"])
        self.assertEqual(1, self.apply(review)["written"])
        with SQLiteTranslationMemory(self.tm, read_only=True) as tm:
            self.assertEqual(locked, tm.lookup(first.stable_identity))
            self.assertEqual(stale, tm.lookup(second.stable_identity))
        self.init(self.root / "second", "another")
        other = load_project_config(self.root / "second" / "project.yaml")
        self.assertNotEqual(other.tm.database, self.tm)
        other.tm.database = self.tm
        self.assertEqual(0, TMOnboarding(other).preview().summary["plan"]["tm_hits"])

    def test_race_after_preview_aborts_insertion_including_cross_coordinate_hits(self):
        review = self.service.preview()
        entry = review.entries[0]
        actual = SQLiteTranslationMemory.insert_reviewed_seed
        def race(tm, entries, **kwargs):
            with SQLiteTranslationMemory(tm.path) as other:
                other.upsert(replace(entry, stable_identity="other", logical_key="other"))
            return actual(tm, entries, **kwargs)
        with patch.object(SQLiteTranslationMemory, "insert_reviewed_seed", race):
            with self.assertRaisesRegex(ValueError, "inspect again"):
                self.apply(review)
        with SQLiteTranslationMemory(self.tm) as tm:
            self.assertIsNone(tm.lookup(entry.stable_identity))
            with self.assertRaises(TMGuardError):
                tm.insert_reviewed_seed([replace(entry, stable_identity="other")], confirm=Mock())
            self.assertFalse(tm.connection.execute(
                "SELECT 1 FROM metadata WHERE key LIKE 'tm_onboard_%'").fetchone())

    def test_receipt_failure_rolls_back_rows(self):
        review = self.service.preview()
        with SQLiteTranslationMemory(self.tm) as tm:
            tm.connection.execute(
                "CREATE TRIGGER reject_audit BEFORE INSERT ON metadata "
                "WHEN NEW.key LIKE 'tm_onboard_%' BEGIN SELECT RAISE(ABORT, 'audit failed'); END"
            )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "audit failed"):
            self.apply(review)
        self.assertEqual(review.summary, self.service.preview().summary)

    def test_mixed_adapters_reject_duplicate_source_and_ambiguous_sidecar(self):
        self.data.append(_item("start", "Another"))
        self.write()
        with self.assertRaisesRegex(ValueError, "duplicate resource"):
            self.service.preview()
        self.data.pop()
        self.write()
        (self.source / "ui.po").write_text(
            '#, fuzzy\nmsgid "Help"\nmsgstr "帮助"\n\nmsgid "Menu"\nmsgstr "菜单"\n',
            encoding="utf-8",
        )
        for locale, content in (("english", "Hello $PLAYER$"), ("simp_chinese", "你好 $PLAYER$")):
            folder = self.source / locale
            folder.mkdir()
            file = folder / f"map_l_{locale}.yml"
            file.write_text(f'l_{locale}:\n KEY:0 "{content}"\n', encoding="utf-8-sig")
        review = self.service.preview()
        self.assertEqual(3, review.summary["plan"]["files_total"])
        self.assertEqual({"candidate": 3, "blocked": 1, "pending": 1}, review.summary["counts"])
        self.assertEqual({"fuzzy_translation": 1}, review.summary["issue_counts"])
        file.write_text('l_simp_chinese:\n KEY:0 "你好"\n KEY:0 "您好"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate key"):
            self.service.preview()
        file.write_text('l_french:\n KEY:0 "Bonjour"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unexpected target language"):
            self.service.preview()

    def test_new_game_version_reuses_reviewed_tm_after_embedded_text_and_paths_change(self):
        po = self.source / "hud.po"
        po.write_text('msgid "Help"\nmsgstr "帮助"\n', encoding="utf-8")
        for locale, value in (("english", "Map of $LOCATION$"), ("simp_chinese", "$LOCATION$ 地图")):
            folder = self.source / locale
            folder.mkdir()
            sidecar = folder / f"map_l_{locale}.yml"
            sidecar.write_text(f'l_{locale}:\n MAP:0 "{value}"\n', encoding="utf-8-sig")
        self.data[1]["translation"] = "退出"
        self.write()
        self.assertEqual(4, self.apply(self.service.preview())["written"])

        po.write_text('msgid "Help"\nmsgstr ""\n', encoding="utf-8")
        sidecar.write_text('l_simp_chinese:\n MAP:0 ""\n', encoding="utf-8-sig")
        self.data = [_item("start", "Start"), _item("exit", "Exit")]
        self.write()
        self.resource.rename(self.source / "renamed.json")
        provider = Mock()
        runner = ProjectRunner(self.config, provider=provider)
        self.assertEqual({"coordinate_exact": 2, "reviewed_source_exact": 2},
                         runner.plan().by_match_scope)
        run = runner.run(mode=BuildMode.RELEASE, run_id="updated")
        provider.translate.assert_not_called()
        self.assertTrue(run.build.quality_gate.passed)
        rendered = {path.suffix: path.read_text(encoding="utf-8-sig") for path in run.build.rendered}
        self.assertIn('msgstr "帮助"', rendered[".po"])
        self.assertIn("$LOCATION$ 地图", rendered[".yml"])
        self.assertEqual(["开始", "退出"], [item["translation"] for item in json.loads(rendered[".json"])])

        po.write_text('msgid "Show help"\nmsgstr ""\n', encoding="utf-8")
        self.assertEqual(["Show help"], [unit.source_text for unit in runner.plan().pending])

    def test_cli_creates_isolated_project_and_round_trips_keyed_gettext_seed(self):
        source = self.root / "po"
        source.mkdir()
        (source / "ui.po").write_text('msgid "menu.start"\nmsgstr "Start"\n', encoding="utf-8")
        game = self.root / "other"
        args = ["project-init", str(game), "--project-id", "other", "--source", str(source),
                "--adapter", "gettext", "--gettext-layout", "keyed_source"]
        cli = CliRunner()
        init = cli.invoke(app, args)
        self.assertEqual(0, init.exit_code, init.output)
        self.assertFalse(Path(json.loads(init.stdout)["tm"]).exists())
        self.assertEqual(2, cli.invoke(app, args).exit_code)
        template = self.root / "seed.json"
        inspect = ["tm-onboard", str(game / "project.yaml")]
        result = cli.invoke(app, [*inspect, "--template", str(template)])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertEqual(2, cli.invoke(app, [*inspect, "--template", str(template)]).exit_code)
        payload = json.loads(template.read_text(encoding="utf-8"))
        entry, = payload["entries"]
        self.assertEqual("Start", entry["source_text"])
        entry["translation"] = "开始"
        template.write_text(json.dumps(payload), encoding="utf-8")
        seed = [*inspect, "--seed", str(template)]
        report = json.loads(cli.invoke(app, seed).stdout)
        self.assertTrue(report["can_apply"])
        result = cli.invoke(app, [*seed, "--apply", "--accepted-by", "reviewer",
                                  "--fingerprint", report["fingerprint"]])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertEqual(1, json.loads(result.stdout)["written"])
        self.assertEqual({"covered": 1}, json.loads(cli.invoke(app, inspect).stdout)["counts"])

    def test_no_overlap_or_empty_project_and_scan_honors_all_adapters(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            self.init(self.source / "bad")
        self.resource.unlink()
        with self.assertRaisesRegex(ValueError, "no supported"):
            self.init(self.root / "bad")
        self.assertFalse((self.root / "bad").exists())
        self.write()
        (self.source / "a.po").write_text('msgid "Help"\nmsgstr ""\n', encoding="utf-8")
        result = CliRunner().invoke(app, ["scan", str(self.path)])
        self.assertEqual(["a.po", "ui.json"], [
            item["relative_path"] for item in json.loads(result.stdout)["resources"]
        ])

    def test_custom_json_mapping_stable_numeric_keys_and_template_setup(self):
        self.data = [{"id": 71, "en": "Exit", "zh": "退出", "extra": {"color": "red"}}]
        self.write()
        target = self.root / "mapped"
        result = CliRunner().invoke(app, [
            "project-init", str(target), "--project-id", "mapped", "--name", "港湾",
            "--source", str(self.source), "--adapter", "paratranz_json",
            "--json-key", "id", "--json-source", "en", "--json-translation", "zh",
        ])
        self.assertEqual(0, result.exit_code, result.output)
        config = load_project_config(target / "project.yaml")
        self.assertEqual("港湾", config.project.name)
        self.service = TMOnboarding(config)
        preview = self.service.preview()
        self.assertEqual("71", preview.entries[0].logical_key)
        self.apply(preview)
        self.data[0]["zh"] = ""
        self.write()
        runner = ProjectRunner(config)
        run = runner.run(mode=BuildMode.PREVIEW, run_id="offline")
        rendered, = json.loads(run.build.rendered[0].read_text(encoding="utf-8"))
        self.assertEqual({**self.data[0], "zh": "退出"}, rendered)
        self.data[0]["en"] = "Quit"
        self.write()
        with self.assertRaisesRegex(ValueError, "provider.base_url"):
            runner.run(mode=BuildMode.PREVIEW, run_id="needs-provider")
        self.assertFalse((config.paths.output / "preview" / "needs-provider").exists())

    def test_untrusted_json_types_and_frontend_stage_protection(self):
        for field, value in (("key", None), ("original", {}), ("translation", [1])):
            with self.subTest(field=field):
                self.data = [{**_item("exit", "Exit"), field: value}]
                self.write()
                with self.assertRaisesRegex(ValueError, "ParaTranz item"):
                    self.service.preview()
        self.data = [dict(_item(str(n), f"Item {n}", "项目"), stage=n) for n in (-1, 2, 9)]
        self.write()
        preview = self.service.preview()
        self.assertEqual({"protected": 3}, preview.summary["counts"])
        self.assertEqual([], preview.template()["entries"])
        self.assertFalse(self.tm.exists())
