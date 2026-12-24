"""Synthetic UTF-8 game resources, including mixed dialects and paired releases."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from localizer.adapters.resources import build_adapter
from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, _retirement_candidates
from localizer.application.local_build import BuildMode
from localizer.application.project_init import initialize_project
from localizer.application.project_runner import ProjectRunner
from localizer.application.tm_onboarding import TMOnboarding
from localizer.cli.main import app
from localizer.config import load_project_config
from localizer.ports.provider import ProviderResponse


PAIRED = {"layout": "paired", "mapping": {"source_directory": "en", "target_directory": "zh-CN"}}


class GameYamlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "resources"
        self.data.mkdir()

    def write(self, rel, text):
        path = self.data / rel
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def adapter(self, **options):
        return build_adapter("yaml", source_root=self.data, project_id="alpha",
                             source_locale="en-US", target_locale="zh-Hans", options=options)

    def init(self, options):
        project = self.root / "project"
        initialize_project(project, source=self.data, project_id="alpha", source_locale="en-US",
                           target_locale="zh-Hans", adapters=["yaml"], adapter_options={"yaml": options})
        return load_project_config(project / "project.yaml")

    def test_nested_projection_and_byte_preserving_patch(self):
        text = ('\ufeff# words\r\nmenu:\r\n  play: \'Play\' # note\r\n  id: SYS\r\n'
                '  count: 9\r\n  enabled: true\r\n  empty: null\r\n  skip: "Secret"\r\n'
                '  other: "More"\r\n"menu/play": Literal\r\n"menu~play": Slash\r\n')
        source = self.write("ui.yml", text)
        adapter = self.adapter(translate={"exclude_keys": ["id", "/menu/skip"]})
        units = adapter.extract(source)
        self.assertEqual(["/menu/play", "/menu/other", "/menu~1play", "/menu~0play"],
                         [u.logical_key for u in units])
        dest = self.root / "output.yml"
        adapter.render(units, source, dest)
        self.assertEqual(source.read_bytes(), dest.read_bytes())
        adapter.render([replace(units[0], translation="Let's go: #1")], source, dest)
        self.assertEqual(text.replace("'Play'", "'Let''s go: #1'").encode(), dest.read_bytes())
        self.assertEqual(text.encode(), source.read_bytes())
        self.assertEqual(2, len(self.adapter(layout="mapping").extract(source)))
        self.assertEqual(1, len(self.adapter(translate={"include_keys": ["other"]}).extract(source)))

    def test_keep_block_style_and_protect_plain_scalars_from_coercion(self):
        source = self.write("text.yml", "text: |- # note\n  One\n  Two\nfolded: >-\n  A long\n  phrase\n"
                            "enabled: Available\nexit: Quit\n")
        reader = self.adapter()
        values = ["第一行\n第二行", "折叠的句子", "false", "标题: #1"]
        out = self.root / "game.yml"
        reader.render([replace(u, translation=v) for u, v in zip(reader.extract(source), values)], source, out)
        result = out.read_text(encoding="utf-8")
        self.assertIn("|- # note\n  第一行\n  第二行", result)
        self.assertIn(">-\n  折叠的句子", result)
        self.assertEqual(values, list(yaml.safe_load(result).values()))

    def test_record_identity_reordering_and_output_field_creation(self):
        adapter = self.adapter(layout="records", records={
            "path": "story.lines[*]", "key": "id", "source": "text", "translation": "zh",
            "context": ["speaker", "scene"],
        })
        a = "    - id: npc01\n      speaker: Alice\n      text: Hello # dialogue\n"
        b = "    - {id: 2, text: Welcome, zh: null}\n"
        header = "story:\n  lines:\n"
        path = self.write("quest.yaml", header + a + b)
        units = adapter.extract(path)
        self.assertIn("Alice", units[0].context)
        self.assertEqual(["/story/lines/npc01", "/story/lines/2"], [u.logical_key for u in units])
        self.write("quest.yaml", header + b + a)
        self.assertEqual(units[0].stable_identity, adapter.extract(path)[1].stable_identity)
        out = self.root / "quest.yaml"
        adapter.render([replace(units[0], translation="你好"), replace(units[1], translation="欢迎")], path, out)
        rows = yaml.safe_load(out.read_bytes())["story"]["lines"]
        self.assertEqual(["欢迎", "你好"], [r["zh"] for r in rows])
        self.assertEqual("Hello", rows[1]["text"])
        self.assertIn("# dialogue", out.read_text(encoding="utf-8"))
        self.assertEqual((header + b + a).encode(), path.read_bytes())

    def test_block_chomping_can_change_without_dropping_the_comment(self):
        path = self.write("block.yml", "line: | # note\n  Goodbye\nnext: Go\n")
        reader = self.adapter()
        out = self.root / "draft.yml"
        reader.render([replace(reader.extract(path)[0], translation="再见")], path, out)
        self.assertEqual("line: |- # note\n  再见\nnext: Go\n", out.read_text(encoding="utf-8"))

    def test_flat_localization_with_punctuation_and_packed_companion(self):
        raw = ('"#garage:menu/play": "Играть"\n"#garage:menu/help": "Помощь %(name)s\\n<b>OK</b>"\n'
               '"label": ""\n')
        source = self.write("original/Strings/ru.yaml", raw)
        self.write("translated/Strings/ru.yaml", '"#garage:menu/help": "帮助 %(name)s\\n<b>OK</b>"\n'
                   '"#garage:menu/play": "开始游戏"\n')
        self.write("packed/Strings/ru.yaml.dvpl", "opaque")
        source_root = self.root / "blitz"
        result = initialize_project(
            source_root, source=self.data, project_id="fixture-ru", source_locale="ru-RU",
            target_locale="zh-Hans", adapters=["yaml"], adapter_options={"yaml": {"layout": "paired",
                "mapping": {"source_directory": "original", "target_directory": "translated"}}},
        )
        self.assertEqual(["packed/Strings/ru.yaml.dvpl"], result["resource_coverage"]["unrecognized_files"])
        cfg = load_project_config(source_root / "project.yaml")
        onboarding = TMOnboarding(cfg)
        review = onboarding.preview()
        self.assertEqual({"candidate": 2}, review.summary["counts"])
        self.assertEqual("/#garage:menu~1play", review.rows[0]["logical_key"])
        onboarding.apply(fingerprint=review.summary["fingerprint"], accepted_by="reviewer")
        provider = Mock()
        release = ProjectRunner(cfg, provider=provider).run(mode=BuildMode.RELEASE, run_id="fixture-ru")
        provider.translate.assert_not_called()
        self.assertTrue(release.build.quality_gate.passed)
        out, = release.build.rendered
        expected = raw.replace("Играть", "开始游戏").replace("Помощь", "帮助")
        self.assertEqual(expected.encode(), out.read_bytes())
        self.assertEqual(raw.encode(), source.read_bytes())

    def test_mixed_layout_refuses_unmatched_array_instead_of_translating_unrelated_text(self):
        with self.assertRaises(ValidationError):
            self.adapter(layout="mixed")
        path = self.write("one.yml", "title: Game\n")
        reader = self.adapter(layout="mixed", records={"path": "actors[*]"})
        self.assertEqual(((), ["actors[*]"]), reader.extract_with_diagnostics(path))
        with self.assertRaisesRegex(ValueError, "array"):
            reader.extract(self.write("one.yml", "title: Game\nactors: a string\n"))

    def test_multilingual_mixed_and_paired_arrays_use_stable_keys(self):
        path = self.write("menu.yml", 'start: {en: Play, zh: 开始, fr: Jouer}\nexit: {en: Exit}\n')
        reader = self.adapter(layout="multilingual", source_field="en", translation_field="zh")
        start, exit_item = reader.extract(path)
        self.assertEqual("开始", start.translation)
        out = self.root / "menu.yml"
        reader.render([replace(exit_item, translation="退出")], path, out)
        self.assertEqual({"en": "Exit", "zh": "退出"}, yaml.safe_load(out.read_bytes())["exit"])
        self.assertIn("fr: Jouer", out.read_text(encoding="utf-8"))
        mixed = self.write("en/mixed.yml", "title: Game\nitems:\n- {id: A, text: Apple}\n- {id: B, text: Pear}\n")
        records = {"path": "items[*]"}
        self.assertEqual(3, len(self.adapter(layout="mixed", records=records).extract(mixed)))
        self.write("zh-CN/mixed.yml", "items:\n- {id: B, text: 梨}\n- {id: A, text: 苹果}\n")
        paired = self.adapter(**PAIRED, records=records)
        self.assertEqual(["苹果", "梨"], [u.translation for u in paired.extract(mixed)])

    def test_pair_confirm_reuse_without_model_and_reject_stale_file_even_after_retirement(self):
        src = self.write("en/ui.yml", "menu:\n  play: Start Game\n  exit: Exit\n")
        target = self.write("zh-CN/ui.yml", "menu:\n  exit: 退出\n  play: 开始游戏\n")
        initial = src.read_bytes(), target.read_bytes()
        cfg = self.init(PAIRED)
        onboard = TMOnboarding(cfg)
        review = onboard.preview()
        self.assertEqual({"candidate": 2}, review.summary["counts"])
        self.assertEqual({"unverified_pair": 2}, review.summary["plan"]["withheld_translations"])
        self.assertEqual(2, review.summary["plan"]["pending_units"])
        self.assertFalse(cfg.tm.database.exists())
        onboard.apply(fingerprint=review.summary["fingerprint"], accepted_by="fixture")
        runner = ProjectRunner(cfg)
        with patch.object(runner, "prepare_translation_runtime", side_effect=AssertionError):
            result = runner.run(mode=BuildMode.RELEASE, run_id="full")
        self.assertEqual(2, result.tm_hits)
        out, = result.build.rendered
        self.assertEqual("zh-CN", out.parent.name)
        self.assertEqual("开始游戏", yaml.safe_load(out.read_bytes())["menu"]["play"])
        self.assertEqual(initial, (src.read_bytes(), target.read_bytes()))
        self.write("en/ui.yml", "menu:\n  play: Restart Game\n  exit: Exit\n")
        plan = runner.plan()
        self.assertEqual((1, 1), (plan.tm_hits, len(plan.pending)))
        self.assertEqual({"stale_embedded": 1}, plan.as_dict()["withheld_translations"])
        with SQLiteTranslationMemory(cfg.tm.database) as tm:
            self.assertEqual(1, tm.retire_stale_formal_entries(_retirement_candidates(plan.resources)))
        self.assertEqual({"covered": 1, "protected": 1}, onboard.preview().summary["counts"])
        self.assertEqual(1, len(runner.plan().pending))
        provider = Mock()
        provider.translate.return_value = ProviderResponse("[1] 重新开始游戏\n---END---")
        translated = ProjectRunner(cfg, provider=provider).run(mode=BuildMode.PREVIEW, run_id="new")
        provider.translate.assert_called_once()
        self.assertNotIn("开始游戏", provider.translate.call_args.args[0])
        self.assertEqual("重新开始游戏", yaml.safe_load(translated.build.rendered[0].read_bytes())["menu"]["play"])
        self.assertEqual(initial[1], target.read_bytes())

    def test_reject_ambiguous_dangerous_or_stale_edits_before_writing(self):
        for bad in ("k: First\nk: Other\n", "k: &x First\nother: *x\n",
                    "k: !!str Hello\n", "k: One\n---\nk: Two\n", "k: [unterminated"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.adapter().extract(self.write("bad.yml", bad))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.adapter(layout="records").extract(self.write("bad.yml", "- {id: A, text: One}\n- {id: A, text: Two}\n"))
        for folder in ("../escape", "C:/other", "/root", "en/nested", "en"):
            with self.subTest(folder=folder), self.assertRaises(ValidationError):
                self.adapter(layout="paired", mapping={"source_directory": "en", "target_directory": folder})
        path = self.write("value.yml", "k: Hello\n")
        adapter = self.adapter()
        unit, = adapter.extract(path)
        out = self.root / "output.yaml"
        out.write_bytes(b"existing")
        path.write_bytes(b"k: Changed\n")
        with self.assertRaisesRegex(ValueError, "changed"):
            adapter.render([replace(unit, translation="你好")], path, out)
        self.assertEqual(b"existing", out.read_bytes())

    def test_project_init_and_scan_include_unmatched_and_separate_companion(self):
        self.write("en/text.yaml", "title: Welcome\n")
        self.write("zh-CN/text.yaml", "title: 欢迎\n")
        self.write("unknown.yml", "not a dictionary\n")
        self.write("en/not-text.yml", "enabled: true\n")
        directory = self.root / "project"
        cli = CliRunner()
        result = cli.invoke(app, ["project-init", str(directory), "--source", str(self.data),
                                  "--project-id", "alpha", "--adapter", "yaml", "--yaml-layout", "paired",
                                  "--yaml-source-dir", "en", "--yaml-target-dir", "zh-CN"])
        self.assertEqual(0, result.exit_code, result.output)
        scan = cli.invoke(app, ["scan", str(directory / "project.yaml")])
        self.assertEqual(0, scan.exit_code, scan.output)
        coverage = json.loads(scan.stdout)["resource_coverage"]
        self.assertEqual(4, coverage["candidate_files"])
        self.assertEqual(2, coverage["recognized_files"])
        self.assertEqual(["unknown.yml"], coverage["unrecognized_files"])
        self.assertEqual(["en/not-text.yml"], coverage["empty_files"])
        self.assertEqual(["zh-CN/text.yaml"], coverage["paired_files"])
        self.assertEqual(json.loads(result.stdout)["resource_coverage"], coverage)
