"""Cross-format, cross-language evidence and data boundaries. Refs #30, #34, #35."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import polib

from localizer.adapters.resources.gettext import GettextAdapter
from localizer.adapters.storage.sqlite_tm import HUMAN_REVIEW_FIELDS, SQLiteTranslationMemory, TMEntry
from localizer.application.local_build import ResourceBuild
from localizer.application.prompt import PromptComposer
from localizer.application.reuse_policy import catalog_hint, group, neighbor_hints, review_variants
from localizer.application.token_budget import TokenBudgetBatchPlanner
from localizer.application.translation_plan import TranslationPlanner
from localizer.domain.translation_unit import TranslationUnit
from localizer.rules.validation import ValidationRule


def item(key, source="Open", path="ui/menu.mo", role=None):
    return TranslationUnit("demo", "gettext", path, key, source, "en", "fr", context=role,
                           metadata={"gettext_layout": "keyed_source", "msgid": key})


class ContextEvidence(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "test.po"
        self.file.write_bytes(b"fixture")
        self.tm = SQLiteTranslationMemory(self.file.with_suffix(".sqlite"))
        self.tm.__enter__()
        self.addCleanup(self.tm.__exit__, None, None, None)

    def store(self, unit, text="Ouvrir", legacy=False, classification="legacy_clean"):
        fields = (dict(origin="legacy", review_state="unreviewed", match_scope="legacy_coordinate_exact",
                       classification=classification) if legacy else HUMAN_REVIEW_FIELDS)
        self.tm.upsert(TMEntry(unit.stable_identity, unit.project_id, unit.adapter_id, unit.relative_path,
                               unit.logical_key, unit.source_text, unit.source_fingerprint, text, **fields))

    def plan(self, *units, contextual=True):
        planner = TranslationPlanner(self.tm, validation_rule=ValidationRule(),
                                     context_policy="contextual" if contextual else "classic",
                                     global_exact_match="reviewed_or_legacy_converged")
        return planner.build([ResourceBuild(object(), self.file, units)])

    def test_actual_po_mo_keyed_vs_standard_no_identity_migration(self):
        catalog = polib.POFile()
        catalog.metadata = {"Content-Type": "text/plain; charset=UTF-8"}
        catalog.append(polib.POEntry(msgid="画面/dialog.open", msgstr="Ouvrir"))
        catalog.save(str(self.file))
        catalog.save_as_mofile(str(self.file.with_suffix(".mo")))
        for file in (self.file, self.file.with_suffix(".mo")):
            def load(layout):
                adapter = GettextAdapter(project_id="p", source_root=file.parent, source_locale="ja",
                                         target_locale="fr", options={"layout": layout})
                return adapter.extract(file)[0]
            plain, keyed = load("standard"), load("keyed_source")
            self.assertEqual(plain.stable_identity, keyed.stable_identity)
            self.assertEqual("Ouvrir", keyed.source_text)
            self.assertEqual((), group(plain))
            self.assertEqual({}, catalog_hint(plain))
            self.assertEqual(("画面", "dialog"), group(keyed))
            self.assertEqual({"key": "画面/dialog.open", "catalog": file.name}, catalog_hint(keyed))

    def test_opt_in_budget_and_untrusted_fields(self):
        for bad in ("../path", "label {n}", "abc\n[2]", "k/---END---", "https://host", "Open", "x"*121):
            self.assertFalse(catalog_hint(item(bad)))
        u = item("dialog/open", path="private/folder/menu.po")
        def render(enabled, size=2000, repair=False):
            p = PromptComposer("Translate", include_catalog=enabled)
            planner = TokenBudgetBatchPlanner(p, context_window=size, max_output_tokens=60, count_tokens=len)
            return planner.request_prompt([u], repair=repair, corrections=None)
        base = render(False)
        self.assertNotIn("dialog/open", base)
        self.assertIn("dialog/open", render(True))
        self.assertNotIn("private", render(True))
        self.assertNotIn("dialog/open", render(True, repair=True))
        self.assertEqual(base, render(True, len(base)+96))

    def test_neighbor_requires_same_group_language_file_and_pending(self):
        u, v = item("zone/open"), item("zone/close", "Close")
        for other in (item("different/close", "Close"), replace(v, project_id="other"),
                      replace(v, relative_path="another.po"), replace(v, source_locale="it"),
                      replace(v, source_text="Close %s"), replace(v, source_text="Close\n[2]")):
            hints = neighbor_hints([ResourceBuild(None, self.file, (u, other))], (u, other))
            self.assertNotIn(u.stable_identity, hints)
        r = ResourceBuild(None, self.file, (u, v))
        self.assertFalse(neighbor_hints([r], (u,)))
        self.assertEqual("zone/close", neighbor_hints([r], (u, v))[u.stable_identity][0][1])

    def test_numbered_family_needs_two_independent_approved_siblings(self):
        a, b, c = [item(f"notice_{i}") for i in range(3)]
        self.store(a)
        self.assertEqual("weak_context", self.plan(a, c).decisions[c.stable_identity].reason)
        self.store(b)
        plan = self.plan(a, b, c)
        self.assertEqual(3, plan.tm_hits)
        self.assertEqual("numbered_consensus", plan.decisions[c.stable_identity].reason)
        self.assertEqual(2, self.plan(a, b, replace(c, context="noun")).tm_hits)
        self.assertEqual(2, self.plan(a, b, replace(c, relative_path="other.mo")).tm_hits)

    def test_explicit_conflict_and_same_source_variants_never_override_coordinates(self):
        a, b, c = [item("ui/"+k, role="verb") for k in "abc"]
        self.store(a)
        self.assertEqual(2, self.plan(a, b).tm_hits)
        self.assertEqual(1, self.plan(a, replace(b, context="noun")).tm_hits)
        self.store(b, "Lancer")
        plan = self.plan(a, b, c)
        self.assertEqual((2, 1), (plan.tm_hits, plan.requires_review))
        self.assertEqual(1, plan.reuse_analysis["review"]["same_context_groups"])
        r = ResourceBuild(None, self.file, (a, replace(b, context="noun")))
        review = review_variants([r], plan.translations)
        self.assertEqual((1, 0), (review["variable_sources"], review["same_context_groups"]))

    def test_single_keyed_sibling_cannot_decide_direction_or_object(self):
        for text, first, second in [("Transfer", "source", "destination"),
                                    ("不足", "wood", "iron"), ("Temps", "remaining", "spent")]:
            a, b = item("panel/" + first, text), item("panel/" + second, text)
            self.store(a)
            plan = self.plan(a, b)
            self.assertEqual((b,), plan.pending)
            self.assertEqual("weak_context", plan.decisions[b.stable_identity].reason)
            self.assertEqual(2, self.plan(a, b, contextual=False).tm_hits)

    def test_witness_is_in_active_group_even_when_latest_approval_is_absent(self):
        a, b, c = [item("ui/" + k) for k in "abc"]
        for u in (a, b, item("remote/label")):
            self.store(u)
        self.tm.connection.execute("UPDATE tm_entries SET updated_at='2020' WHERE logical_key LIKE 'ui/%'")
        decision = self.plan(a, b, c).decisions[c.stable_identity]
        self.assertEqual("same_group", decision.reason)
        self.assertIn(decision.previous_key, (a.logical_key, b.logical_key))
        weak = self.plan(a, c).decisions[c.stable_identity]
        self.assertEqual(("weak_context", a.logical_key), (weak.reason, weak.previous_key))

    def test_legacy_requires_current_clean_unanimous_coordinates(self):
        a, b, c, d = [item("label/"+k) for k in "abcd"]
        self.store(a, legacy=True)
        self.store(b, legacy=True)
        self.assertEqual("legacy_siblings", self.plan(a, b, c).decisions[c.stable_identity].reason)
        self.assertEqual(1, self.plan(a, c).tm_hits)
        self.assertEqual(2, self.plan(a, b, item("other/open")).tm_hits)
        self.assertEqual(2, self.plan(a, b, replace(c, context="noun")).tm_hits)
        self.store(d, "Autre", legacy=True)
        self.assertNotIn(c.stable_identity, self.plan(a, b, c, d).translations)

    def test_legacy_majority_and_suspect_alone_are_not_structural_evidence(self):
        rows = [item("labels/"+str(i)) for i in range(6)]
        for i, u in enumerate(rows[:5]):
            self.store(u, "Ouvrir" if i < 4 else "Activer", legacy=True)
        self.assertEqual(6, self.plan(*rows, contextual=False).tm_hits)
        self.assertEqual(5, self.plan(*rows).tm_hits)
        a, b, c = [item("actions/"+k, "Enter") for k in "abc"]
        self.store(a, legacy=True)
        self.store(b, legacy=True, classification="legacy_suspect")
        self.assertNotIn(c.stable_identity, self.plan(a, b, c).translations)
