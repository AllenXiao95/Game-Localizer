"""Cross-dialect regression boundaries for the offline evaluator (Refs #13, #9)."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from typer.testing import CliRunner

from localizer.application.quality_eval import evaluate
from localizer.cli.main import app
from tests.test_quality_eval import candidate, case


class FieldBindings(unittest.TestCase):
    def test_positional_stars_with_flags_and_lengths_are_indivisible(self):
        for flags in ("", "-", "0", "+", "#"):
            for pattern in ("*2$", "12.*2$", "*2$.*3$"):
                for conversion in ("d", "ld", "llu", "f", "g", "s"):
                    if flags == "#" and conversion not in ("f", "g"):
                        continue
                    if flags in ("+", "0") and conversion == "s":
                        continue
                    field = f"%1${flags}{pattern}{conversion}"
                    c = case("placeholder_integrity", field, syntax="printf")
                    self.assertTrue(evaluate([c], [candidate(c, field)])["gate_passed"], field)
                    changed = field.replace("*2$", "*1$")
                    result = evaluate([c], [candidate(c, changed)])
                    self.assertEqual("placeholder_mutated", result["checks"][0]["code"], field)

    def test_dynamic_width_precision_and_value_are_one_field(self):
        for syntax in ("auto", "printf"):
            for field, mutations in (
                ("%2$*1$d", ("%2$*3$d", "%1$*2$d", "%2$d", "%2$*1$s")),
                ("%1$.*2$f", ("%1$.*3$f", "%1$.2f", "%1$.*2$g")),
                ("%3$-#*1$.*2$llx", ("%3$-#*2$.*1$llx", "%3$-#*1$.*2$x")),
                ("%*.*f", ("%.*f", "%*f", "%f")),
            ):
                c = case("placeholder_integrity", "◎ " + field, syntax=syntax)
                self.assertTrue(evaluate([c], [candidate(c, field + " 元")])["gate_passed"])
                for alternative in ("7", field + field, *mutations):
                    with self.subTest(mode=syntax, field=field, alternative=alternative):
                        result = evaluate([c], [candidate(c, alternative)])
                        self.assertFalse(result["gate_passed"])
                        self.assertEqual([field], result["checks"][0]["evidence"]["expected"])

    def test_reordering_respects_argument_selection_and_explicit_order(self):
        for source, text, allowed, passed in (
            ("%2$*1$d %3$s", "%3$s %2$*1$d", True, True),
            ("%2$*1$d %3$s", "%3$s %2$*1$d", False, False),
            ("%*.*f %s", "%s %*.*f", True, False),
            ("%2$*1$d {name}", "{name} %2$*1$d", True, True),
            ("%%2$*1$d %s", "%s", True, True),
            ("%%%2$*1$d", "%%", True, False),
            ("50% off %2$*1$d", "优惠 50% %2$*1$d", True, True),
        ):
            with self.subTest(source=source, allowed=allowed):
                c = case("placeholder_integrity", source, allow_reorder=allowed)
                self.assertEqual(passed, evaluate([c], [candidate(c, text)])["gate_passed"])

    def test_recognizable_incomplete_or_mixed_bindings_fail_closed_on_either_side(self):
        for syntax in ("printf", "auto"):
            for invalid in ("%2$*1$", "%1$.*2", "%2$*d", "%*2$d", "%0$s", "%2$*0$d", "%1$Q"):
                for source, text, side in ((invalid, "x", "source"), ("x", invalid, "candidate")):
                    with self.subTest(mode=syntax, field=invalid, side=side):
                        c = case("placeholder_integrity", source, severity="report", syntax=syntax)
                        result = evaluate([c], [candidate(c, text)], review_threshold=100)
                        self.assertFalse(result["gate_passed"])
                        self.assertEqual("unsupported_printf_pattern", result["checks"][0]["code"])
                        self.assertEqual(side, result["checks"][0]["evidence"]["side"])


class ProtocolBoundaries(unittest.TestCase):
    def test_numbered_lists_bracketed_units_and_multipliers_are_content(self):
        for content in ("Select:\n1) Save\n2) Exit", "1) Save\n2) Exit\n3) Cancel",
                        "Next\n[5%] ready", "Bonus\n[2x] extra", "時間\n[12:30] 更新", "行\n[3/4] 完成",
                        "状態\n[10 秒] 待機", "x\n  1) α\n  2) β\n  3) γ"):
            for newline in ("\n", "\r\n"):
                with self.subTest(content=content, newline=newline):
                    raw = ("[1] " + content + "\n[2] Continue\n---END---").replace("\n", newline)
                    c = case("protocol_complete", expected_items=2, terminator="---END---")
                    result = evaluate([c], [candidate(c, content, raw_response=raw)])
                    self.assertTrue(result["gate_passed"], result["checks"])
                    self.assertEqual("accepted", result["checks"][0]["evidence"]["runtime"])

    def test_list_state_is_per_item_and_does_not_hide_bad_boundaries(self):
        c = case("protocol_complete", expected_items=2, terminator="---END---")
        for body in ("[1] A\n2) B", "[1] A\n[2] B\n 3) extra", "[1] 1) A\n[2] B\n3) extra",
                     "[1] A\n [2] B", "[1] A\n[ 2 ] B", "[1] A\n[2 B", "[1] A\n[2] B\n[3",
                     "[1] A\n[2] B\n[3] C", "[1] A [2] B", "[1] A\n[1] B", "[1] A\n[2] "):
            with self.subTest(body=body):
                result = evaluate([c], [candidate(c, "A", raw_response=body + "\n---END---")])
                self.assertFalse(result["gate_passed"])
        custom = case("protocol_complete", expected_items=1, allow_extra_items=True, terminator="EOF")
        row = candidate(custom, "x", raw_response="[1] x\n[50%] y\n[2] z\nEOF")
        self.assertTrue(evaluate([custom], [row])["gate_passed"])
        self.assertFalse(evaluate([custom], [dict(row, finish_reason="length")])["gate_passed"])


class BaselineEvidence(unittest.TestCase):
    def setUp(self):
        self.cases = [case("number_fidelity", "item 4"), case("max_chars", limit=8)]
        self.rows = [candidate(c, "4", metrics=dict(cost=1, requests=1, retries=0, input_tokens=3,
                                                    output_tokens=2, latency_ms=20, edit_ms=1)) for c in self.cases]
        self.control = evaluate(self.cases, self.rows)

    def compare(self, baseline):
        return evaluate(self.cases, self.rows, baseline=baseline)["comparison"]["delta"]

    def test_inconsistent_metrics_and_partial_downgrades_are_not_comparable(self):
        for field in self.control["metrics"]:
            for value in (None, True, -1, 2000):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    previous = deepcopy(self.control)
                    previous["metrics"][field] = value
                    self.compare(previous)
        for mutate in (
            lambda r: r["metrics"].pop("cost"), lambda r: r["metrics"].update(extra=1),
            lambda r: r["case_results"][0]["metrics"].update(cost=0.5),
            lambda r: r["case_results"][0]["metrics"].update(requests=True),
            lambda r: r["case_results"][0]["metrics"].update(cost=float("inf")),
            lambda r: r["case_results"][0]["metrics"].pop("cost"),
            lambda r: r["case_results"][0]["metrics"].update(extra=1),
            lambda r: r["case_results"][0].pop("metrics"), lambda r: r.pop("case_results"),
            lambda r: r["case_results"][0].update(target_locale="es"),
            lambda r: r.update(assertion_count=999), lambda r: r.update(schema_version=True),
            lambda r: r.update(hard_failures=False), lambda r: r["metrics"].update(cost_per_pass=False),
        ):
            previous = deepcopy(self.control)
            mutate(previous)
            with self.assertRaises(ValueError):
                self.compare(previous)

    def test_zero_pass_missing_values_and_floating_point_roundtrip(self):
        rows = [dict(row, text="") for row in self.rows]
        zero = evaluate(self.cases, rows)
        self.assertIsNone(self.compare(zero)["cost_per_pass"])
        zero["metrics"]["cost_per_pass"] = 0
        with self.assertRaises(ValueError):
            self.compare(zero)
        rows = [dict(self.rows[0], metrics={}), self.rows[1]]
        partial = evaluate(self.cases, rows)
        self.assertIsNone(self.compare(partial)["cost"])
        partial["metrics"]["cost"] = 0
        with self.assertRaises(ValueError):
            self.compare(partial)
        for n, row in enumerate(self.rows):
            row["metrics"]["cost"] = (n + 1) / 10
        previous = evaluate(self.cases, self.rows)
        previous["case_results"].reverse()
        previous["metrics"].update(cost=0.3, cost_per_pass=0.15)
        self.assertAlmostEqual(0, self.compare(json.dumps(previous))["cost"])

    def test_legacy_summary_and_raw_candidates_remain_usable(self):
        old = {k: v for k, v in self.control.items() if k not in (
            "schema_version", "assertion_count", "provenance_kinds", "case_results", "hard_failures"
        )}
        for baseline in (old, json.dumps(old), self.rows[::-1], self.control):
            self.assertEqual(0, self.compare(baseline)["cost"])
        self.rows[0]["metrics"]["cost"] = 10
        self.assertEqual(9, self.compare(self.control)["cost"])

    def test_cli_rejects_false_savings_without_replacing_previous_report(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            baseline = deepcopy(self.control)
            baseline["metrics"]["cost"] = 2000
            args = ["quality-eval"]
            for key, data in (("cases", self.cases), ("candidates", self.rows), ("baseline", baseline)):
                path = root / (key + ".json")
                path.write_text(json.dumps(data), encoding="utf-8")
                args.extend(["--" + key, str(path)])
            target = root / "report.json"
            target.write_bytes(b"existing report")
            result = CliRunner().invoke(app, args + ["--report", str(target)])
            self.assertEqual(2, result.exit_code, result.output)
            self.assertIn("Inconsistent baseline metric", result.output)
            self.assertEqual(b"existing report", target.read_bytes())
