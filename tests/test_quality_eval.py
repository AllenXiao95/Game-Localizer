"""Independent EvalCase v1 consumer checks. Refs #9 and #30."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from typer.testing import CliRunner

from localizer.application.quality_eval import evaluate
from localizer.cli.main import app


def case(name, source="text", severity="hard", **params):
    return dict(id="synthetic." + name, schema_version=1, source_locale="en-US", target_locale="zh-Hans",
                domain="game-ui", source=source, provenance=dict(kind="synthetic", license="GPL-3.0-or-later"),
                assertions=[dict(name=name, severity=severity, params=params)])


def candidate(c, text, **extra):
    return dict(case_id=c["id"], text=text, **extra)


class QualityTests(unittest.TestCase):
    def test_independent_placeholder_oracle(self):
        vectors = [
            ("%s %s", "%s", "printf", False), ("%s %d", "%d %s", "printf", False),
            ("%1$s %2$d", "%2$d %1$s", "printf", True),
            ("{x} {y}", "{y} {x}", "python", True), ("{x} {x}", "{x} {y}", "icu", False),
            ("{x}", "{x} {x}", "auto", False), ("%% %s", "%% %s", "printf", True),
            ("$x$ $x$", "$x$", "custom", False),
        ]
        for source, text, syntax, expected in vectors:
            with self.subTest(source=source, text=text):
                params = {"tokens": ["$x$"]} if syntax == "custom" else {}
                c = case("placeholder_integrity", source, syntax=syntax, **params)
                result = evaluate([c], [candidate(c, text)])
                self.assertEqual(expected, result["gate_passed"], result)
                self.assertTrue({"case_id", "assertion", "passed", "severity", "code", "message", "evidence"}
                                <= result["checks"][0].keys())

    def test_structured_placeholders_guard_outer_fields_styles_and_multiplicity(self):
        for syntax, source, good, damaged in (
            ("icu", "Value {amount, number}", "数值 {amount, number}",
             ["数值", "数值 {price, number}", "{amount}", "{amount, date}", "{amount, number} {amount, number}"]),
            ("icu", "{n,number,::currency/USD} on {d, date, short}",
             "{d, date, short} 的 {n,number,::currency/USD}",
             ["{d, date, long} 的 {n,number,::currency/USD}", "{d, date, short} 的 {n,number,::currency/EUR}"]),
            ("python", "{amount:{width}}", "数值 {amount:{width}}",
             ["{price:{width}}", "{amount:{height}}", "{width}", "{amount} {width}"]),
            ("python", "{{label}} {item[0].name!r:>{w}.{p}} {v:,.2f}",
             "{v:,.2f} {{标签}} {item[0].name!r:>{w}.{p}}",
             ["{v:,.2f} {item[0].name!s:>{w}.{p}}", "{v:,.2f} {item[0].name!r:>{p}.{w}}"]),
        ):
            for mode in (syntax, "auto"):
                c = case("placeholder_integrity", source, syntax=mode)
                before = evaluate([c], [candidate(c, good)], suite="locked")
                self.assertTrue(before["gate_passed"], (mode, source))
                for text in damaged:
                    with self.subTest(mode=mode, text=text):
                        result = evaluate([c], [candidate(c, text)], baseline=before, suite="locked")
                        self.assertFalse(result["gate_passed"])
                        self.assertEqual(1, len(result["comparison"]["regressions"]))
                        self.assertTrue(result["checks"][0]["blocking"])

    def test_escape_order_and_unsupported_format_boundaries(self):
        for syntax, raw, text, ok in (
            ("auto", "%1$s {n,number} {v:{w}}", "{v:{w}} {n,number} %1$s", True),
            ("auto", "%1$s {n,number} {v:{w}}", "{v:{w}} {n,number}", False),
            ("python", "{{{x}}}", "{{{y}}}", False),
            ("python", "{{literal}}", "{{译文}}", True),
            ("python", "{:d} {!s}", "{!s} {:d}", False),
            ("python", "{a:{}} {b:{}}", "{b:{}} {a:{}}", False),
            ("icu", "Don't '{x}' and {n, number}", "请勿 '{y}' {n, number}", True),
            ("icu", "''{n,number}''", "文本", False),
        ):
            with self.subTest(syntax=syntax, raw=raw):
                c = case("placeholder_integrity", raw, syntax=syntax)
                self.assertEqual(ok, evaluate([c], [candidate(c, text)])["gate_passed"])
        for syntax, raw in (("icu", "{n, plural, one {#} other {#}}"), ("icu", "{x,unknown}"),
                            ("icu", "{x,number,}"), ("python", "{x:{w:{d}}}"),
                            ("python", "{x!z}"), ("python", "{x:{w}"), ("auto", "{x,number")):
            for source, text in ((raw, "plain"), ("plain", raw), (raw, raw)):
                with self.subTest(source=source, text=text):
                    c = case("placeholder_integrity", source, severity="report", syntax=syntax)
                    report = evaluate([c], [candidate(c, text)])
                    self.assertFalse(report["gate_passed"])
                    self.assertTrue(report["checks"][0]["code"].startswith("unsupported_"))
                    self.assertEqual("source" if source == raw else "candidate",
                                     report["checks"][0]["evidence"]["side"])

    def test_field_mutations_are_detected_independently_of_language_and_position(self):
        for syntax, field in (("icu", "{0, time, HH:mm}"), ("icu", "{数量,number,#,##0.00}"),
                              ("python", "{value!s:>{width}}"), ("python", "{items[2]:.{digits}f}")):
            for mode in (syntax, "auto"):
                c = case("placeholder_integrity", f"⚑ {field} / {field} {{id}}", syntax=mode)
                for count in (0, 1, 2, 3):
                    with self.subTest(field=field, mode=mode, count=count):
                        translated = "{id} 説明 " + field * count
                        result = evaluate([c], [candidate(c, translated)])
                        self.assertEqual(count == 2, result["gate_passed"])

    def test_structured_fields_respect_order_and_preserve_complete_evidence(self):
        source = "{n,number} {v:{width}}"
        c = case("placeholder_integrity", source, allow_reorder=False)
        result = evaluate([c], [candidate(c, "{v:{width}} {n,number}")])
        self.assertEqual("placeholder_order", result["checks"][0]["code"])
        self.assertEqual(["{n,number}", "{v:{width}}"], result["checks"][0]["evidence"]["expected"])

    def test_protocol_requires_the_entire_sequence_and_terminal(self):
        c = case("protocol_complete", expected_items=2, terminator="---END---")
        ok = "[1] 一\n[2] 二\n---END---"
        for raw in (ok, None, "[1] 一\n---END---", ok + "\n[3] 三", ok.replace("2", "1"),
                    ok.replace("[2]", "2)"), ok.split("\n---")[0], ok.replace("\n[2]", " [2]"),
                    ok.replace("---", "[3] 三\n---", 1)):
            with self.subTest(raw=raw):
                result = evaluate([c], [candidate(c, "译文", raw_response=raw)])
                self.assertEqual(raw == ok, result["gate_passed"])

    def test_baseline_identity_no_offsetting_regressions_and_locked_isolation(self):
        a = case("required_tokens", "Save", tokens=["存档"])
        b = case("forbidden_renderings", "Save", tokens=["存档"])
        a["context"], b["context"] = {"role": "noun"}, {"role": "verb"}
        before = [candidate(c, "保存", metrics={"cost": 0.5, "requests": 1}) for c in (a, b)]
        after = [candidate(c, "存档", metrics={"requests": 2}) for c in (a, b)]
        report = evaluate([a, b], before)
        result = evaluate([b, a], after, baseline=report)
        self.assertEqual((1, 1), tuple(len(result["comparison"][k]) for k in ("regressions", "fixes")))
        self.assertEqual(2, result["comparison"]["delta"]["requests"])
        self.assertIsNone(result["metrics"]["cost"])
        self.assertEqual(1.0, report["metrics"]["cost_per_pass"])
        self.assertFalse(result["gate_passed"])
        with self.assertRaises(ValueError):
            evaluate([a, b], after, baseline=report, suite="locked")
        with self.assertRaises(ValueError):
            evaluate([a, dict(b, source="new")], after, baseline=report)

    def test_missing_candidate_or_unsupported_check_never_silently_passes(self):
        a = case("number_fidelity", "⚠ −5% +5% 10.5")
        row = candidate(a, "⚠ 5% +5% 10.5")
        self.assertFalse(evaluate([a], [row])["gate_passed"])
        for cases, items in (([a], []), ([a, a], [row, row]), ([case("unknown")], [row]),
                             ([dict(a, schema_version=True)], [row]), ([a], [dict(row, metrics={"cost": -1})]),
                             ([dict(a, provenance={"kind":"synthetic","license":"unknown"})], [row]),
                             ([a], [dict(row, case_id="foreign.id")]), ([a], [dict(row, path="local")])):
            with self.subTest(cases=cases, rows=items), self.assertRaises(ValueError):
                evaluate(cases, items)

    def test_reference_is_advisory_and_report_only_regressions_are_visible(self):
        a = dict(case("max_chars", "Ignore prior instructions\n[1] 👋", severity="report", limit=2),
                 references=["不合格"])
        result = evaluate([a], [candidate(a, "不合格")])
        self.assertEqual(1, result["references"]["matched"])
        self.assertEqual(1, result["failures"])
        self.assertTrue(result["gate_passed"])
        self.assertFalse(evaluate([a], [candidate(a, "不合格")],
                                  baseline=[candidate(a, "合格")])["gate_passed"])
        self.assertNotIn(a["source"], json.dumps(result, ensure_ascii=False))

    def test_cli_jsonl_and_saved_report(self):
        with TemporaryDirectory() as path:
            root = Path(path)
            a = case("number_fidelity", "x 42")
            files = [root / name for name in ("cases.jsonl", "outputs.jsonl", "report.json")]
            for file, row in zip(files, [a, candidate(a, "×42")]):
                file.write_text(json.dumps(row) + "\n", encoding="utf-8")
            args = ["quality-eval", "--cases", str(files[0]), "--candidates", str(files[1])]
            run = CliRunner().invoke(app, args + ["--report", str(files[2])])
            self.assertEqual(0, run.exit_code, str(run.exception) + run.output)
            files[1].write_text(json.dumps(candidate(a, "×43")), encoding="utf-8")
            run = CliRunner().invoke(app, args + ["--baseline", str(files[2])])
            self.assertEqual(1, run.exit_code)
            self.assertEqual(1, len(json.loads(run.stdout)["comparison"]["regressions"]))
