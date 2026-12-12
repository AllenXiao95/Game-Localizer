"""Exercise indexed QA against an unindexed oracle and generated failure paths."""

from dataclasses import replace
from itertools import product
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest

from localizer.adapters.storage.glossary import GlossaryTerm
from localizer.application.local_build import LocalBuildPipeline
from localizer.domain.translation_unit import TranslationUnit
from localizer.migrations.legacy_tm import LegacyTMSynchronizer
from localizer.migrations.tm_seed import TMSeedImporter
from localizer.rules.filtering import (
    FilterRule, FilterRuleSet, NormalizationRule, NormalizationRuleSet, RuleDefinitionError,
)
from localizer.rules.language_profile import BUILTIN_PROFILES
from localizer.rules.validation import ValidationRule
from tests import test_m3_batch_orchestration as batch


class RulesProperties(unittest.TestCase):
    def test_index_preserves_exhaustive_judgement_order_and_multiplicity(self):
        # R03/R09. Include literal regex syntax, punctuation, overlapping forms,
        # repeated entries, decomposed Unicode and word boundaries on both sides.
        rng = Random(90210)
        forms = ("", "火", "银币", "火🔥", "é", "e\u0301", "a+b", "a.b", "Серебро", "aa", "aaa")
        terms = tuple(
            GlossaryTerm(
                source, f"译{i}", match_mode=mode, status="reviewed",
                variants=("", rng.choice(forms), source),
                scope="ui/*" if i % 4 == 0 else None,
                exclude_scope=("*/debug.mo",) if i % 3 == 0 else (),
            )
            for i, (source, mode) in enumerate(product(forms, ("exact", "word", "substring")))
        )
        terms += (terms[5], terms[5], replace(terms[7], status="candidate"))
        pipeline = LocalBuildPipeline(glossary_terms=terms)
        seed = TMSeedImporter(Path("unused"), validation_rule=ValidationRule(), glossary_terms=terms)
        legacy = LegacyTMSynchronizer(
            None, project_id="p", source_locale="ru", target_locale="zh", glossary_terms=terms,
        )
        texts = list(forms) + ["aaaaaa", "a+ba.b", "火🔥火🔥", "_Серебро", "Серебро!"]
        texts += [" ".join(rng.choices(forms, k=5)) for _ in range(40)]
        for text, path in product(texts, ("ui/menu.mo", "other/menu.mo", "ui/debug.mo")):
            translation = f"译{rng.randrange(len(terms))}"
            unit = TranslationUnit("p", "gettext", path, "key", text, "ru", "zh", translation)
            expected = [
                term for term in terms if term.is_violated_by(text, translation, relative_path=path)
            ]
            with self.subTest(text=text, path=path):
                result = pipeline.inspect_unit(unit, translation)
                self.assertEqual(
                    [(t.source, t.target) for t in expected],
                    [(r.details["source_term"], r.details["required_target"]) for r in result.records],
                )
                missing = any(t.is_violated_by(text, "", relative_path=path) for t in terms)
                self.assertEqual(
                    ("glossary_violation",) if missing else (),
                    pipeline.inspect_unit(unit, "").suppressed_codes,
                )
                report, _ = seed.analyze((unit,))
                self.assertEqual([f"required term is missing: {t.source!r}" for t in expected],
                                 [issue.message for issue in report.issues])
                self.assertEqual("legacy_quarantined" if expected else "legacy_clean",
                                 legacy._classify_unit(unit)[0])

    def test_out_of_scope_bad_modes_stay_lazy_and_reassigned_terms_are_live(self):
        bad = GlossaryTerm("missing", "词", match_mode="bad", scope="ui/*", status="reviewed")
        filler = (GlossaryTerm("other", "词"),) * 12
        pipeline = LocalBuildPipeline(glossary_terms=filler + (bad,))
        unit = TranslationUnit("p", "gettext", "ok.mo", "key", "Text", "ru", "zh")
        self.assertFalse(pipeline.inspect_unit(unit, "译").records)
        with self.assertRaisesRegex(ValueError, "unsupported glossary match_mode"):
            pipeline.inspect_unit(replace(unit, relative_path="ui/menu.mo"), "译")
        pipeline = LocalBuildPipeline(glossary_terms=filler)
        pipeline.glossary_terms = (GlossaryTerm("Text", "词", status="reviewed"),)
        self.assertEqual("glossary_violation", pipeline.inspect_unit(unit, "译").records[0].code)

    def test_duplicate_diagnostics_and_rule_order(self):
        rng = Random(31)
        for count in range(1, 40):
            ids = rng.choices(("b", "z", "a", "大"), k=count)
            duplicates = sorted({key for key in ids if ids.count(key) > 1})
            for kind, build, rules in (
                ("filter", FilterRuleSet, [FilterRule(key, "test", path_glob="*") for key in ids]),
                ("normalization", NormalizationRuleSet, [NormalizationRule(key, "a", "b") for key in ids]),
            ):
                if not duplicates:
                    self.assertEqual(tuple(rules), build(rules).rules)
                    continue
                with self.assertRaises(RuleDefinitionError) as error:
                    build(rules)
                self.assertEqual(f"duplicate {kind} rule ids: {', '.join(duplicates)}", str(error.exception))

    def test_protocol_repair_and_content_retries_preserve_successful_siblings(self):
        for size, fail_again in product((2, 3, 7, 12), (True, False)):
            units = batch.units(size)
            retry = {u.stable_identity for u in units[1::2]}

            def script(call, items):
                if call == 1:
                    return batch.response(["译"])  # wrong item count
                return batch.response([
                    "Ошибка" if u.stable_identity in retry and (call == 2 or fail_again) else "译"
                    for u in items
                ])

            provider = batch.ScriptedProvider(script)
            with self.subTest(size=size, fail_again=fail_again), TemporaryDirectory() as temp:
                runner = batch.BatchOrchestratorTests().orchestrator(Path(temp), provider)
                result = runner.run(units)
                self.assertEqual([u.stable_identity for u in units], [r.stable_identity for r in result.results])
                self.assertEqual(retry if fail_again else set(), {r.stable_identity for r in result.failed})
                self.assertEqual([size, size, len(retry)], [len(ids) for _, ids in provider.calls])
                self.assertEqual(retry, set(provider.calls[-1][1]))
                self.assertEqual((3, 30, 15), (result.requests, result.input_tokens, result.output_tokens))

    def test_profile_scanners_match_original_regex(self):
        rng = Random(64)
        alphabet = " ABC-!/(2)Кéß拉丁🔥아이テφأกה\u00a0\n"
        texts = ["ASCII" * 200 + " КВ-1", "アイテム：HP  XP", "xКВ-123x剩余"]
        texts += ["".join(rng.choices(alphabet, k=120)) for _ in range(50)]
        for profile in BUILTIN_PROFILES.values():
            # Equivalent noncapturing group takes the custom-regex path.
            oracle = replace(profile, residue_pattern=f"(?:{profile.residue_pattern})")
            for text in texts:
                self.assertEqual(oracle.find_runs(text), profile.find_runs(text))

    def test_normalization_finds_real_fixed_points_or_returns_original(self):
        # R12. More than three passes are often needed even for simple spaces.
        context = dict(adapter_id="gettext", relative_path="ui.mo")
        collapse = NormalizationRuleSet([NormalizationRule("spaces", "  ", " ")])
        cycle = NormalizationRuleSet([
            NormalizationRule("hide", "a", "_"), NormalizationRule("a", "b", "a"),
            NormalizationRule("b", "_", "b"),
        ])
        for n in (1, 3, 9, 33, 65, 1000, 4097):
            normalized, converged = collapse.apply("a" + " " * n + "b", **context)
            self.assertTrue(converged)
            self.assertEqual("a b", normalized)
            self.assertEqual((normalized, True), collapse.apply(normalized, **context))
            text = "ab" * n
            self.assertEqual((text, False), cycle.apply(text, **context))
