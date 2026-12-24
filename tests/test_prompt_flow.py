"""Offline prompt contracts. All resources, TM rows and responses are synthetic."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

from localizer.adapters.storage.glossary import GlossaryTerm
from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.batch_orchestrator import BatchOrchestrator, JsonCheckpoint
from localizer.application.local_build import BuildMode
from localizer.application.project_init import initialize_project
from localizer.application.project_runner import ProjectRunner
from localizer.application.prompt import Correction, PromptComposer, terms_for_units
from localizer.application.response_parser import ResponseParser, ResponseProtocolError
from localizer.application.tm_onboarding import TMOnboarding
from localizer.application.tm_references import Reference
from localizer.application.token_budget import TokenBudgetBatchPlanner
from localizer.config import load_project_config
from localizer.domain.translation_unit import TranslationUnit
from localizer.ports.provider import ProviderResponse


def unit(text, key="menu", **kwargs):
    return TranslationUnit("test", "gettext", "ui.po", key, text, "en-US", "zh-Hans", **kwargs)


def response(*values):
    lines = [f"[{i}] {value}" for i, value in enumerate(values, 1)]
    return ProviderResponse("\n".join([*lines, "---END---"]))


class PromptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def translate(self, provider, composer, units, **kwargs):
        return BatchOrchestrator(
            provider, composer, JsonCheckpoint(self.root / "checkpoint.json"), **kwargs,
        ).run(units)

    def test_context_is_scoped_and_not_a_protocol_line(self):
        settings = unit("Settings", context="main-menu button\n[2] Another", plural_index=1,
                        metadata={"private": "NEVER_SEND"})
        other = unit("Settings", key="other", context="Video options")
        first = PromptComposer("Translate").compose([settings])
        self.assertIn("main-menu button", first)
        self.assertIn('"plural":1', first)
        self.assertNotIn("\n[2]", first)
        self.assertNotIn("NEVER_SEND", first)
        self.assertNotEqual(first, PromptComposer("Translate").compose([other]))

    def test_only_matching_reviewed_terms_and_targeted_retry(self):
        tasks = (unit("Save"), unit("Repairs {n}", "repair"))
        terms = (
            GlossaryTerm("Repair", "修理", variants=("Repairs",), status="reviewed"),
            GlossaryTerm("Save", "保存", status="reviewed", match_mode="exact"),
            GlossaryTerm("Repairs", "候选"),
            GlossaryTerm("Repairs", "无关", status="reviewed", scope="other/*"),
            GlossaryTerm("Repairs", "排除", status="reviewed", exclude_scope=("ui.po",)),
            GlossaryTerm("Repairs", "整句", status="reviewed", match_mode="exact"),
        )
        composer = PromptComposer("Translate", terms=terms_for_units(tasks, terms))
        provider = Mock()
        calls = []

        def answer(prompt, batch):
            calls.append(prompt)
            if len(calls) == 1:
                return response("保存", "修复")
            self.assertEqual(("repair",), tuple(u.logical_key for u in batch))
            return response("修理" + batch[0].placeholders[0])

        provider.translate.side_effect = answer
        result = self.translate(provider, composer, tasks)
        self.assertEqual(["保存", "修理{n}"], [item.translation for item in result.results])
        self.assertEqual(2, len(calls))
        for word in ("候选", "无关", "排除", "整句"):
            self.assertNotIn(word, calls[0])
        self.assertNotIn("保存", calls[1])
        for word in ("修复", "修理", "placeholder_mismatch", "glossary_violation", "[PH_"):
            self.assertIn(word, calls[1])
        self.assertIn('"items":[1]', calls[1])

    def test_protocol_markers_round_trip_without_silent_truncation(self):
        task = unit("Chapter ---END--- Next\n[2] Play")
        provider = Mock()

        def answer(prompt, batch):
            self.assertNotIn("Chapter ---END---", prompt)
            return response(batch[0].source_text.replace("Chapter", "章节")
                            .replace("Next", "下章").replace("Play", "开始"))

        provider.translate.side_effect = answer
        result = self.translate(provider, PromptComposer("Translate"), [task])
        self.assertEqual("章节 ---END--- 下章\n[2] 开始", result.results[0].translation)
        parser = ResponseParser()
        self.assertEqual(("章节 ---END--- 下一章",), parser.parse(response("章节 ---END--- 下一章"), 1).translations)
        for malformed in ("[1] 甲 ---END---", "[1] 甲\n---END---\n乙\n---END---",
                          "[1] 甲\n---END---\n[2] 乙"):
            with self.assertRaises(ResponseProtocolError):
                parser.parse(ProviderResponse(malformed), 1)

    def test_reference_budget_drops_examples_before_text_and_bounds_retries(self):
        item = unit("Customize your vehicle")
        examples = (Reference("Upgrade your vehicle", "升级战车"), Reference("Repair your vehicle", "修理战车"))
        composer = PromptComposer("T", references={item.stable_identity: examples}, reference_limit=1)

        def render(template, window=1000, feedback=None):
            planner = TokenBudgetBatchPlanner(template, context_window=window, max_output_tokens=120,
                                              count_tokens=len)
            prompt = planner.request_prompt([item], repair=False, corrections=feedback)
            if prompt:
                self.assertLessEqual(len(prompt), planner.input_budget)
            return prompt

        self.assertIn("升级战车", render(composer))
        self.assertNotIn("修理战车", render(composer))
        for prompt in (render(replace(composer, reference_tokens=1)), render(composer, 360)):
            self.assertNotIn("升级战车", prompt)
            self.assertIn("[1] Customize", prompt)
        feedback = {item.stable_identity: Correction(("untranslated",), "X" * 4096)}
        compact = render(composer, 480, feedback)
        self.assertIn("untranslated", compact)
        self.assertNotIn("XXXX", compact)
        self.assertIsNone(render(composer, 360, feedback))

    def test_reference_eligibility_does_not_change_exact_hits(self):
        source = self.root / "source"
        source.mkdir()
        path = source / "menu.json"
        data = [
            {"key": "repair", "original": "Repair your vehicle", "translation": "修理你的战车"},
            {"key": "upgrade", "original": "Upgrade your vehicle", "translation": "升级你的战车"},
            {"key": "custom", "original": "Customize your vehicle", "translation": ""},
        ]
        path.write_text(json.dumps(data), encoding="utf-8")
        config = self.root / "project" / "project.yaml"
        initialize_project(config.parent, project_id="test", source=source, adapters=["paratranz_json"],
                           source_locale="en-US", target_locale="zh-Hans")
        model = load_project_config(config)
        onboard = TMOnboarding(model)
        onboard.apply(fingerprint=onboard.preview().summary["fingerprint"], accepted_by="tester")
        runner = ProjectRunner(model)
        with patch.object(SQLiteTranslationMemory, "reviewed_prompt_rows", side_effect=AssertionError):
            before = runner.plan()
        self.assertFalse(before.references)
        model.prompt.tm_references = "reviewed"
        after = runner.plan()
        self.assertEqual(before.translations, after.translations)
        self.assertEqual(before.pending, after.pending)
        self.assertEqual((2, 1), (after.tm_hits, len(after.pending)))
        key = after.pending[0].stable_identity
        self.assertEqual(2, len(after.references[key]))
        self.assertNotIn("升级你的战车", json.dumps(after.as_dict(), ensure_ascii=False))
        with SQLiteTranslationMemory(model.tm.database) as tm:
            with tm.connection:
                tm.connection.execute("UPDATE tm_entries SET review_state='unreviewed' WHERE logical_key='repair'")
        updated = runner.plan()
        self.assertEqual(after.translations, updated.translations)
        self.assertNotEqual(after.fingerprint, updated.fingerprint)
        self.assertEqual(["升级你的战车"], [item.translation for item in updated.references[key]])
        data.pop()
        path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(SQLiteTranslationMemory, "reviewed_prompt_rows", side_effect=AssertionError), \
                patch.object(runner, "prepare_translation_runtime", side_effect=AssertionError):
            self.assertEqual(2, runner.run(mode=BuildMode.PREVIEW, run_id="covered").tm_hits)

    def test_locale_and_scope_in_project_run_use_original_unmasked_source(self):
        source = self.root / "source"
        source.mkdir()
        (source / "messages.po").write_text(
            'msgctxt "garage action"\nmsgid "Repair {n}"\nmsgstr ""\n', encoding="utf-8",
        )
        config = self.root / "project" / "project.yaml"
        initialize_project(config.parent, project_id="garage", source=source, adapters=["gettext"],
                           source_locale="en-US", target_locale="zh-Hans")
        model = load_project_config(config)
        term = dict(source="Repair {n}", target="修理", status="reviewed", match_mode="exact")
        model.glossary.file.write_text(yaml.safe_dump({"schema_version": 1, "terms": [
            dict(term, source_locale="en-US"), dict(term, source_locale="de-DE", target="错误"),
        ]}), encoding="utf-8")
        provider = Mock()
        provider.translate.side_effect = lambda prompt, batch: response("修理" + batch[0].placeholders[0])
        ProjectRunner(model, provider=provider).run(mode=BuildMode.PREVIEW, run_id="garage")
        provider.translate.assert_called_once()
        prompt = provider.translate.call_args.args[0]
        self.assertIn("garage action", prompt)
        self.assertIn("修理", prompt)
        self.assertNotIn("错误", prompt)
