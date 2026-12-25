"""Offline EvalCase v1 contract, independent controls and mutations. Refs #13, #15 and #9."""
import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from typer.testing import CliRunner

from localizer.application import eval_cases
from localizer.application.quality_eval import evaluate
from localizer.cli.main import app
from tests.test_quality_eval import candidate, case

ROOT = Path(__file__).resolve().parents[1] / "evals" / "i18n-prompt"
DEV_FILES = [ROOT / "cases" / "dev" / f"{stem}.jsonl" for stem in (
    "field-integrity", "response-boundaries", "translation-constraints",
)]


def example(name):
    return (ROOT / "examples" / name).read_text(encoding="utf-8")


class PublicEvalCorpus(unittest.TestCase):
    def test_independent_public_vectors(self):
        index = eval_cases.case_index(None, "dev", files=DEV_FILES)
        expected = json.loads(example("expected.json"))
        self.assertEqual(set(index), set(expected))
        self.assertGreaterEqual(sum(k.startswith(("fields.", "response.")) for k in index), 12)
        for row in index.values():
            self.assertEqual({"kind": "synthetic", "license": "GPL-3.0-or-later"}, row["provenance"])
        cases = list(index.values())
        good = evaluate(cases, example("valid.jsonl"))
        self.assertTrue(good["gate_passed"])
        self.assertTrue(all(c["passed"] for c in good["checks"]))
        damaged = evaluate(cases[::-1], example("mutations.jsonl"), baseline=good)
        self.assertFalse(damaged["gate_passed"])
        self.assertEqual(0, damaged["passed_cases"])
        failed = [c for c in damaged["checks"] if not c["passed"]]
        self.assertEqual(len(expected), len(failed))
        self.assertEqual(expected, {c["case_id"]: c["code"] for c in failed})
        self.assertEqual(len(expected), len(damaged["comparison"]["regressions"]))
        for c in failed:
            self.assertTrue(c["blocking"] and c["message"] and isinstance(c["evidence"], dict))
            self.assertEqual(index[c["case_id"]]["assertions"][c["index"]]["name"], c["assertion"])
        # Independent control: a regression in the extractor cannot make the
        # missing token pass by deriving both sides from an empty extraction.
        with patch("localizer.application.quality_eval.placeholders", return_value=([], False)):
            broken = evaluate(cases, example("mutations.jsonl"))
        self.assertNotEqual(expected, {c["case_id"]: c["code"] for c in broken["checks"] if not c["passed"]})

    def test_cli_combines_files_without_a_project_or_candidate(self):
        args = ["quality-eval", "--validate-only"]
        for path in DEV_FILES:
            args.extend(["--cases", str(path)])
        with patch("localizer.application.quality_eval._score", side_effect=AssertionError):
            result = CliRunner().invoke(app, args)
        self.assertEqual(0, result.exit_code, result.output)
        info = json.loads(result.stdout)
        self.assertEqual(len(json.loads(example("expected.json"))), info["case_count"])
        self.assertNotIn("gate_passed", info)
        for more in (["--cases", str(DEV_FILES[0])], ["--suite", "locked"],
                     ["--candidates", str(ROOT / "examples" / "valid.jsonl")]):
            self.assertNotEqual(0, CliRunner().invoke(app, args + more).exit_code)

    def test_cli_duplicate_across_files_and_physical_line_without_text_leakage(self):
        c = case("number_fidelity", "private example")
        with TemporaryDirectory() as tmp:
            a, b = [Path(tmp) / f"{n}.jsonl" for n in ("a", "b")]
            a.write_bytes(("\ufeff\n" + json.dumps(c)).encode())
            b.write_bytes(("\r\n\n" + json.dumps(c)).encode())
            args = ["quality-eval", "--cases", str(a), "--cases", str(b), "--validate-only"]
            with self.assertRaisesRegex(ValueError, r"b.jsonl:3: \$.id: duplicate of a.jsonl:2"):
                eval_cases.case_index(None, "dev", files=[a, b])
            c["assertions"][0]["name"] = "private example"
            b.write_bytes(("\n\n" + json.dumps(c)).encode())
            result = CliRunner().invoke(app, args)
            self.assertNotEqual(0, result.exit_code)
            self.assertNotIn("private example", result.output)
            self.assertIn("b.jsonl:3", result.output)
            self.assertIn("$.assertions[0].name", result.output)
            b.write_bytes(b"\n\xfe")
            with self.assertRaisesRegex(ValueError, "b.jsonl:2"):
                eval_cases.read_utf8(b)
            self.assertNotEqual(0, CliRunner().invoke(app, args[:3] + ["--validate-only", "--report", str(a)]).exit_code)
            self.assertTrue(a.read_bytes().startswith(b"\xef\xbb\xbf"))


class EvalInputBoundary(unittest.TestCase):
    def test_bad_fields_have_paths_and_never_enter_scorer(self):
        c = case("placeholder_integrity", "confidential")
        p = c["provenance"]
        for field, changes in (
            ("schema_version", {"schema_version": 1.0}), ("schema_version", {"schema_version": True}),
            ("id", {"id": "Bad ID"}), ("id", {"id": "bad.id\n"}),
            ("source_locale", {"source_locale": "en-us"}), ("target_locale", {"target_locale": "en-abcd"}),
            ("provenance", {"provenance": None}), ("provenance.kind", {"provenance": {"license": "MIT"}}),
            ("provenance.license", {"provenance": dict(p, license=" Fair-Use ")}),
            ("provenance.source", {"provenance": dict(p, source=["confidential"])}),
            ("provenance.transformation", {"provenance": dict(p, transformation=" ")}),
            ("assertions[0].name", {"assertions": [{"name": [], "severity": "hard"}]}),
            ("assertions[0].params", {"assertions": [dict(c["assertions"][0], params={"custom": []})]}),
            ("context.semantic_review", {"context": {"semantic_review": [{"kind": "unknown"}]}}),
            ("tags[0]", {"tags": ["Bad"]}), ("assertions", {"assertions": c["assertions"] * 65}),
        ):
            with self.subTest(field=field), patch("localizer.application.quality_eval._score",
                                                  side_effect=AssertionError), self.assertRaises(ValueError) as err:
                evaluate([c, dict(c, **changes)], [])
            self.assertIn("$." + field, str(err.exception))
            self.assertNotIn("confidential", str(err.exception))

    def test_locale_variants_and_literal_fallback_preserve_v1(self):
        for locale in ("en", "de-1996", "zh-Hant-TW", "es-419", "sl-rozaj-biske"):
            c = dict(case("required_tokens"), source_locale=locale, required_tokens=["◎"])
            eval_cases.validate_case(c)
        for c in (case("required_tokens"), case("placeholder_integrity", syntax="custom")):
            for tokens in (None, [], [""], ["z"] * 129):
                with self.assertRaises(ValueError):
                    eval_cases.validate_case(dict(c, required_tokens=tokens))
            eval_cases.validate_case(dict(c, required_tokens=["x"] * 128))
        with self.assertRaises(ValueError):
            eval_cases.validate_case(dict(case("forbidden_renderings"), required_tokens=["x"]))

    def test_lossless_json_and_unicode_boundaries(self):
        c = case("max_chars", "one\u2028two", limit=4)
        doc = json.dumps(c, ensure_ascii=False)
        self.assertEqual(2, len(eval_cases.case_index(doc + "\r\n" + doc.replace("synthetic.", "copy."), "dev")))
        for bad in (doc.replace('{"id":', '{"id":1,"id":'), "[]", "", '{"x":NaN}', '{"x":1e999}',
                    r'{"x":"\ud800"}', "[" * 80 + "]" * 80):
            with self.subTest(prefix=bad[:10]), self.assertRaises(ValueError):
                eval_cases.case_index(bad, "dev")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            evaluate([c], '{"case_id":"synthetic.max_chars","text":"A","text":"B"}')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            evaluate([c], [candidate(c, "A")], baseline='{"report_version":1,"report_version":1}')

    def test_protocol_accepts_continuations_but_never_empty_or_spoofed_boundaries(self):
        c = case("protocol_complete", expected_items=2, terminator="---END---")
        raw = "[1] First\nsecond\n[2]\nThird\n---END---"
        for text in (raw, raw.replace("\n", "\r\n")):
            result = evaluate([c], [candidate(c, "First\nsecond", raw_response=text)])
            self.assertTrue(result["gate_passed"])
            self.assertEqual("accepted", result["checks"][0]["evidence"]["runtime"])
        for damaged in (" [1] A\n[2] B", "[1]\n[2] B", "text\n[1] A\n[2] B", "[1] A\n [2] B",
                        "[1] A\n[2] B [3] C", "[1] A\n---END---\n[2] B", "[01] A\n[2] B",
                        "[1] A\n[2] B\n[3", "[1] A\n[2] B\n 3) extra"):
            with self.subTest(damaged=damaged):
                self.assertFalse(evaluate([c], [candidate(c, "A", raw_response=damaged + "\n---END---")])["gate_passed"])
        for opts in ({"terminator": "FIN", "allow_extra_items": True}, {"expected_items": 2}):
            c = case("protocol_complete", **opts)
            result = evaluate([c], [candidate(c, "A", raw_response="[1] A\n[2] B" + ("\nFIN" if "terminator" in opts else ""))])
            self.assertTrue(result["gate_passed"])
            self.assertNotIn("runtime", result["checks"][0]["evidence"])

    def test_native_replay_is_separate_from_the_fixture_oracle(self):
        c = case("protocol_complete", terminator="---END---")
        with patch("localizer.application.eval_protocol.ResponseParser.parse", side_effect=ValueError("private")):
            result = evaluate([c], [candidate(c, "B", raw_response="[1] B\n---END---")])
        self.assertEqual("protocol_runtime_rejected", result["checks"][0]["code"])
        self.assertFalse(result["gate_passed"])
        self.assertNotIn("private", str(result))
        c = case("protocol_complete", expected_items=10**20)
        with patch("localizer.application.eval_protocol.ResponseParser.parse", side_effect=AssertionError):
            self.assertFalse(evaluate([c], [candidate(c, "B", raw_response="[1] B\n---END---")])["gate_passed"])


class EvalReportTests(unittest.TestCase):
    def setUp(self):
        self.a = dict(case("number_fidelity", "private source 5"), references=["five 5"])
        self.b = dict(case("max_chars", limit=40), references=["new"])
        self.b["provenance"].update(source="sample-index", transformation="normalized", internal="private note")
        self.cases = [self.a, self.b]
        self.rows = [candidate(self.a, "five 5"), candidate(self.b, "old")]

    def test_provenance_reproducibility_reference_deltas_and_no_raw_inputs(self):
        report = evaluate(self.cases, self.rows, suite="locked")
        self.assertEqual(report, evaluate(self.cases[::-1], self.rows[::-1], suite="locked"))
        previous = json.dumps(report)
        self.assertNotIn("private", previous)
        self.assertNotIn("five 5", previous)
        self.assertIn("GPL-3.0-or-later", previous)
        source = next(r["provenance"] for r in report["case_results"] if r["case_id"] == self.b["id"])
        self.assertEqual(("sample-index", "normalized"), (source["source"], source["transformation"]))
        rows = [candidate(self.a, "5"), candidate(self.b, "new")]
        current = evaluate(self.cases, rows, baseline=previous, suite="locked")
        compare = current["comparison"]
        self.assertTrue(current["gate_passed"])
        self.assertEqual(0, compare["delta"]["reference_matches"])
        self.assertEqual([self.a["id"]], compare["reference_losses"])
        self.assertEqual([self.b["id"]], compare["reference_gains"])
        with self.assertRaises(ValueError):
            evaluate(self.cases, rows, baseline=previous, suite="dev")
        self.a["provenance"]["license"] = "MIT"
        with self.assertRaises(ValueError):
            evaluate(self.cases, rows, baseline=previous, suite="locked")

    def test_attributed_judge_is_optional_and_cannot_cancel_any_hard_failure(self):
        judge = dict(model="vendor/model-v1", rubric="menu.2", dimension="style", score=1)
        row = candidate(self.a, "six 6", judge=judge)
        report = evaluate([self.a], [row], review_threshold=100)
        self.assertFalse(report["gate_passed"])
        self.assertEqual(judge, report["case_results"][0]["judge"])
        self.assertNotIn("judge", evaluate(self.cases, self.rows)["case_results"][0])
        for malformed in (dict(judge, model=""), dict(judge, rubric=""), dict(judge, dimension="protocol"),
                          dict(judge, score=True), dict(judge, score=1.01), dict(judge, score=float("nan")),
                          dict(judge, prompt="private"), {"score": 1}):
            with self.assertRaises(ValueError):
                evaluate([self.a], [dict(row, judge=malformed)])

    def test_complete_cost_delta_partial_metrics_and_zero_pass_denominator(self):
        old = dict(cost=1, input_tokens=150, output_tokens=3, latency_ms=25, requests=1, retries=0, edit_ms=10)
        new = dict(cost=0.5, input_tokens=120, output_tokens=4, latency_ms=20, requests=2, retries=1)
        baseline = [dict(row, metrics=old) for row in self.rows]
        rows = [dict(row, metrics=new) for row in self.rows]
        rows[0]["text"] = "six 6"
        result = evaluate(self.cases, rows, baseline=baseline)
        diff = result["comparison"]["delta"]
        self.assertEqual(dict(cost=-1, input_tokens=-60, output_tokens=2, latency_ms=-10, requests=2,
                              retries=2, edit_ms=None, cost_per_pass=0, passed_cases=-1, failures=1,
                              hard_failures=1, reference_matches=-1), diff)
        rows[1]["text"] = ""
        none = evaluate(self.cases, rows, baseline=result)
        self.assertIsNone(none["metrics"]["cost_per_pass"])
        self.assertIsNone(none["comparison"]["delta"]["cost_per_pass"])
        rows[0]["metrics"] = {"input_tokens": 5}
        partial = evaluate(self.cases, rows, baseline=baseline)
        self.assertIsNone(partial["metrics"]["cost"])
        self.assertIsNone(partial["comparison"]["delta"]["latency_ms"])

    def test_legacy_aggregates_supported_inconsistent_reports_rejected(self):
        report = evaluate(self.cases, self.rows)
        old = {k: v for k, v in report.items() if k not in (
            "case_results", "hard_failures", "schema_version", "assertion_count", "provenance_kinds"
        )}
        result = evaluate(self.cases, self.rows, baseline=old)
        self.assertTrue(result["gate_passed"])
        self.assertNotIn("reference_losses", result["comparison"])
        for mutate in (
            lambda r: r.update(report_version=True), lambda r: r.update(schema_version=2),
            lambda r: r["checks"][0].update(passed=False), lambda r: r["checks"][0].update(blocking=False),
            lambda r: r["checks"].__setitem__(1, r["checks"][0]), lambda r: r["checks"].pop(),
            lambda r: r["case_results"][0].update(provenance={}),
            lambda r: r["case_results"][0].update(reference_match="yes"),
            lambda r: r["case_results"].__setitem__(0, r["case_results"][1]),
            lambda r: r.update(passed_cases=0), lambda r: r["metrics"].update(requests=0.4),
            lambda r: r["references"].update(matched=9),
        ):
            invalid = deepcopy(report)
            mutate(invalid)
            with self.assertRaises(ValueError):
                evaluate(self.cases, self.rows, baseline=invalid)
