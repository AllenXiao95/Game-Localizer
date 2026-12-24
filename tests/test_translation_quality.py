"""Metamorphic tests of the TM-first decision boundary across coordinates and locales."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from localizer.adapters.storage.sqlite_tm import HUMAN_REVIEW_FIELDS, SQLiteTranslationMemory, TMEntry
from localizer.application.local_build import ResourceBuild
from localizer.application.prompt import PromptComposer
from localizer.application.token_budget import TokenBudgetBatchPlanner
from localizer.application.translation_plan import TranslationPlanner
from localizer.domain.translation_unit import TranslationUnit
from localizer.rules.validation import ValidationRule


class ReuseTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "fixture"
        self.path.write_bytes(b"fixture")
        self.tm = SQLiteTranslationMemory(self.path.with_suffix(".db"))
        self.tm.__enter__()
        self.addCleanup(self.tm.__exit__, None, None, None)
        self.unit = TranslationUnit("p", "yaml", "labels.yaml", "menu/save", "Save", "en-US", "zh-Hans")

    def approve(self, u, value="保存"):
        self.tm.upsert(TMEntry(u.stable_identity, u.project_id, u.adapter_id, u.relative_path,
                               u.logical_key, u.source_text, u.source_fingerprint, value, **HUMAN_REVIEW_FIELDS))

    def plan(self, *units, policy="contextual", match="reviewed_only", neighbors=False):
        planner = TranslationPlanner(self.tm, validation_rule=ValidationRule(), context_policy=policy,
                                     global_exact_match=match, neighbor_context=neighbors)
        return planner.build([ResourceBuild(object(), self.path, units)])

    def test_language_and_format_independent_context_decision(self):
        for text, locale, adapter, sep in (("Open", "en", "paratranz_json", "."),
                                           ("開く", "ja", "yaml", "~1"),
                                           ("Пуск", "ru", "paradox_yml", ":"),
                                           ("Charge", "fr", "yaml", "/")):
            with self.subTest(adapter=adapter, locale=locale):
                u = replace(self.unit, adapter_id=adapter, logical_key="a"+sep+"x",
                            source_text=text, source_locale=locale)
                self.approve(u)
                same = replace(u, logical_key="a"+sep+"y")
                other = replace(u, logical_key="b"+sep+"x", translation="旧值")
                modern = self.plan(u, same, other)
                old = self.plan(u, same, other, policy="classic")
                self.assertEqual((2, 3), (modern.tm_hits, old.tm_hits))
                self.assertEqual(old.tm_hits, modern.reuse_analysis["classic"]["hits"])
                self.assertEqual(1, old.reuse_analysis["contextual"]["pending"])
                self.assertEqual("group_shift", modern.decisions[other.stable_identity].reason)
                self.assertIsNone(modern.pending[0].translation)
                self.assertNotIn(other.stable_identity, modern.translations)

    def test_explicit_context_is_stronger_than_path_and_cross_format(self):
        u = replace(self.unit, context="verb")
        self.approve(u)
        for adapter, ctx, expected in [("gettext", " VERB ", "reuse"), ("yaml", "noun", "reference"),
                                       ("yaml", None, "reference")]:
            v = replace(u, adapter_id=adapter, relative_path="new", context=ctx)
            self.assertEqual(expected, self.plan(u, v).decisions[v.stable_identity].action)

    def test_opaque_coordinates_unknown_context_and_coordinate_priority(self):
        u = replace(self.unit, logical_key="k1")
        self.approve(u)
        unknown = replace(u, logical_key="k2")
        self.assertEqual("missing_context", self.plan(u, unknown).decisions[unknown.stable_identity].reason)
        self.assertEqual(2, self.plan(u, replace(u, relative_path="renamed")).tm_hits)
        self.assertEqual(1, self.plan(u, unknown, match="disabled").tm_hits)
        self.assertEqual(0, self.plan(replace(u, project_id="q")).tm_hits)
        self.assertEqual(0, self.plan(replace(u, source_text="New")).tm_hits)

    def test_conflicts_need_review_but_never_displace_exact_coordinates(self):
        a, b, c = (replace(self.unit, logical_key="menu/"+key) for key in ("a", "b", "c"))
        self.approve(a)
        self.approve(b, "存档")
        plan = self.plan(a, b, replace(c, translation="旧值"))
        self.assertEqual(2, plan.tm_hits)
        self.assertEqual("review", plan.decisions[c.stable_identity].action)
        self.assertEqual(1, plan.requires_review)
        with self.assertRaises(ValueError):
            plan.require_resolved_reviews()
        self.approve(c)
        ready = self.plan(a, b, c)
        self.assertEqual(3, ready.tm_hits)
        ready.require_resolved_reviews()

    def test_neighbors_are_opt_in_and_dropped_before_mandatory_input(self):
        a = self.unit
        b = replace(a, logical_key="menu/exit", source_text="Exit")
        c = replace(a, logical_key="other/title", source_text="Title")
        self.assertFalse(self.plan(a, b, c).neighbors)
        plan = self.plan(a, b, c, neighbors=True)
        prompt = PromptComposer("Translate", neighbors=plan.neighbors)
        self.assertFalse(list(prompt.hints([a, b])))
        self.assertNotIn(c.stable_identity, plan.neighbors)
        self.assertNotIn(a.stable_identity, self.plan(a, replace(b, source_text="Exit {user}"), neighbors=True).neighbors)
        def render(size):
            return TokenBudgetBatchPlanner(prompt, context_window=size, max_output_tokens=60,
                                           count_tokens=len).request_prompt([a], repair=False, corrections=None)
        self.assertIn("Exit", render(1000))
        self.assertEqual(prompt.compose([a]), render(len(prompt.compose([a])) + 96))
