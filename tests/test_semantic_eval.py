"""Local semantic criteria, conflict boundaries and baselines. Refs #9, #30."""
import unittest
from copy import deepcopy

from localizer.application.quality_eval import evaluate


def example(i, rules, role="noun", locale="zh-Hans"):
    return dict(id=f"ui.sample.{i}", schema_version=1, source_locale="en", target_locale=locale,
                domain="game", source="Charge {n}", context=dict(role=role, semantic_review=rules),
                assertions=[dict(name="placeholder_integrity", severity="hard")],
                provenance=dict(kind="synthetic", license="GPL-3.0-or-later"))


def run(cases, texts, **kwargs):
    return evaluate(cases, [dict(case_id=c["id"], text=t) for c, t in zip(cases, texts)], **kwargs)


class SemanticReview(unittest.TestCase):
    def test_multiple_permitted_verbs_do_not_require_a_unique_representative(self):
        rule = dict(kind="action", match="contains", accept=["redeem", "use"])
        c = example(1, [rule], locale="en")
        result = run([c], ["use credits to redeem {n} items"])
        self.assertEqual(0, result["semantic_review"]["flagged_cases"])
        rule["group"] = "rewards"
        grouped = run([c], ["use credits to redeem {n} items"])
        self.assertEqual("ambiguous_rendering", grouped["semantic_review"]["checks"][0]["code"])

    def test_semantic_flags_cannot_rescue_or_fail_a_hard_gate(self):
        c = example(1, [dict(kind="action", accept=["冲锋", "突击"], avoid=["充值"], match="contains")])
        a = run([c], ["充值 {n}"])
        b = run([c], ["突击 {n}"], baseline=a)
        self.assertEqual("avoided_rendering", a["semantic_review"]["checks"][0]["code"])
        self.assertTrue(a["gate_passed"] and b["gate_passed"])
        self.assertEqual(["ui.sample.1:0:action"], b["semantic_review"]["comparison"]["cleared_flags"])
        self.assertFalse(run([c], ["突击"], baseline=a)["gate_passed"])
        self.assertTrue(run([c], ["充值 {n}"], baseline=b)["gate_passed"])

    def test_consistency_requires_declared_group_and_matching_language_domain(self):
        rule = dict(kind="item", accept=["电池", "蓄电池", "电芯"], group="power.cell", match="contains")
        cases = [example(1, [rule]), example(2, [rule]), example(3, [dict(rule, group="other")]),
                 example(4, [rule], locale="ja"), example(5, [])]
        result = run(cases, ["蓄电池 {n}", "电芯 {n}", "电池 {n}", "电芯 {n}", "{n}"])
        s = result["semantic_review"]
        self.assertEqual((4, 1, 2, 1), tuple(s[k] for k in (
            "covered_cases", "unchecked_cases", "flagged_cases", "comparable_groups")))
        self.assertEqual(["蓄电池"], s["checks"][0]["matched"])
        self.assertEqual("inconsistent_rendering", s["checks"][1]["code"])

    def test_object_and_action_checked_independently_without_reference(self):
        rules = [dict(kind="proper_name", accept=["Café"], match="contains"),
                 dict(kind="action", accept=["ouvrir"], match="contains"),
                 dict(kind="item", accept=["coffre"], match="contains")]
        r = run([example(1, rules, locale="fr")], ["fermer le coffre au Cafe\u0301 {n}"])
        self.assertEqual(["matched", "missing_rendering", "matched"],
                         [row["code"] for row in r["semantic_review"]["checks"]])
        self.assertTrue(r["gate_passed"])

    def test_exact_default_and_baseline_integrity(self):
        c = example(1, [dict(kind="meaning", accept=["use {n}"])])
        result = run([c], ["abuse {n}"])
        self.assertEqual(1, result["semantic_review"]["flagged_cases"])
        forgery = deepcopy(result)
        forgery["semantic_review"]["checks"] = []
        with self.assertRaises(ValueError):
            run([c], ["use {n}"], baseline=forgery)
        c["context"]["semantic_review"][0]["match"] = "contains"
        with self.assertRaises(ValueError):
            run([c], ["use {n}"], baseline=result)

    def test_invalid_rules_and_untrusted_types(self):
        r = dict(kind="meaning", accept=["x"])
        for bad in (None, [None], [dict(r, kind="other")], [dict(r, accept=[])], [dict(r, match="regex")],
                    [dict(r, avoid=["x"])], [dict(r, group=None)], [dict(r, group=True)], [r]*17,
                    [dict(r, accept=["x", " x "])], [dict(r, accept=[42])], [dict(r, path="file")]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                run([example(1, bad)], ["x {n}"])
