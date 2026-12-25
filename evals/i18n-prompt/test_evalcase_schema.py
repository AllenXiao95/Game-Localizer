"""Public fixture validation and compatibility with the existing offline consumer."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator
from localizer.application.quality_eval import _validate
from validate_cases import SCHEMA, VALIDATOR, validate

ROOT = Path(__file__).resolve().parent
CASE = {
    "schema_version": 1, "id": "protocol.item-count.002",
    "source_locale": "en-US", "target_locale": "zh-Hans", "domain": "game-ui",
    "source": "Save", "references": ["保存"],
    "provenance": {"kind": "synthetic", "license": "GPL-3.0-or-later"},
    "assertions": [{"name": "protocol_complete", "severity": "hard", "params": {"expected_items": 1}}],
}


class EvalCaseTests(unittest.TestCase):
    def test_contract_example_and_reserved_names(self):
        Draft202012Validator.check_schema(SCHEMA)
        contract = (ROOT.parents[1] / "docs/en/m8-evalcase-v1-contract.md").read_text(encoding="utf-8")
        example = json.loads(contract.split("## 7. Minimal illustrative case")[1].split("```json")[1].split("```")[0])
        for case in (CASE, example, dict(CASE, required_tokens=["%s"], assertions=[
            {"name": "placeholder_integrity", "severity": "hard", "params": {"syntax": "custom"}},
            {"name": "number_fidelity", "severity": "hard"},
            {"name": "max_chars", "severity": "report", "params": {"limit": 5}},
            {"name": "required_tokens", "severity": "report"},
            {"name": "forbidden_renderings", "severity": "hard", "params": {"tokens": ["删除"]}},
        ])):
            VALIDATOR.validate(case)
            _validate(case)

    def test_reject_invalid_fields_with_paths(self):
        missing = {k: v for k, v in CASE.items() if k != "provenance"}
        self.assertIn("provenance", next(VALIDATOR.iter_errors(missing)).message)
        for changes, field in [
            ({"id": "Bad.ID"}, "$.id"),
            ({"schema_version": 1.0}, "$.schema_version"),
            ({"source_locale": "en_US"}, "$.source_locale"),
            ({"target_locale": "zh-hans"}, "$.target_locale"),
            ({"provenance": {"kind": "synthetic"}}, "license"),
            ({"provenance": {"kind": "public-domain", "license": " UNKNOWN "}}, "$.provenance.license"),
            ({"provenance": {"kind": "synthetic", "license": "fair-use"}}, "$.provenance.license"),
            ({"assertions": ["protocol_complete"]}, "$.assertions[0]"),
            ({"candidate": "text"}, "candidate"),
            ({"tags": ["not valid"]}, "$.tags[0]"),
        ]:
            with self.subTest(changes=changes):
                case = dict(CASE, **changes)
                error = next(VALIDATOR.iter_errors(case))
                self.assertIn(field, f"{error.json_path} {error.message}")

    def test_assertion_parameters_match_the_consumer(self):
        for name, params in [
            ("protocol_complete", {"expected_items": True}),
            ("placeholder_integrity", {"allow_reorder": 1}),
            ("placeholder_integrity", {"syntax": "custom"}),
            ("number_fidelity", {"limit": 2}),
            ("max_chars", {"limit": 0}),
            ("required_tokens", {}),
            ("forbidden_renderings", {"tokens": []}),
        ]:
            with self.subTest(name=name, params=params):
                case = dict(CASE, assertions=[{"name": name, "severity": "hard", "params": params}])
                self.assertFalse(VALIDATOR.is_valid(case))
                with self.assertRaises(ValueError):
                    _validate(case)

    def test_jsonl_diagnostics(self):
        with TemporaryDirectory() as folder:
            first, second = (Path(folder) / name for name in ("one.jsonl", "two.jsonl"))
            line = json.dumps(CASE, ensure_ascii=False)
            first.write_bytes((line + "\r\n").encode("utf-8-sig"))
            self.assertEqual(validate([first]), 1)
            bad = dict(CASE, assertions=CASE["assertions"] + [{"name": "unknown", "severity": "hard"}])
            duplicate = line.replace('"name":', '"name": "unknown", "name":')
            for data, field in [
                (line.encode(), "$.id"),
                (json.dumps(bad).encode(), "$.assertions[1].name"),
                (b"{", "JSON"),
                (duplicate.encode(), "duplicate object member"),
                (b"\xff", "utf-8"),
            ]:
                second.write_bytes(b"\r\n" + data)
                with self.assertRaises(ValueError) as error:
                    validate([first, second])
                self.assertIn("two.jsonl:2:", str(error.exception))
                self.assertIn(field, str(error.exception))
                self.assertNotIn(CASE["source"], str(error.exception))

    def test_public_cases(self):
        files = sorted((ROOT / "cases").glob("*/*.jsonl"))
        if not files:
            self.skipTest("No public fixture files yet")
        validate(files)
