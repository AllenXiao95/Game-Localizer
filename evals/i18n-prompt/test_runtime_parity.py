"""Author-side checks for drift between the public schema (#15) and the offline consumer (#9)."""
import json
import unittest
from pathlib import Path

from localizer.application.eval_cases import validate_case

ROOT = Path(__file__).resolve().parent


class EvalCaseParity(unittest.TestCase):
    def test_published_cases_load_in_the_runtime(self):
        seen = set()
        for path in sorted((ROOT / "cases").glob("*/*.jsonl")):
            count = 0
            with path.open(encoding="utf-8-sig") as records:
                for line, raw in enumerate(records, 1):
                    if not raw.strip():
                        continue
                    with self.subTest(file=path.name, line=line):
                        case = json.loads(raw)
                        validate_case(case)
                        self.assertNotIn(case["id"], seen)
                        seen.add(case["id"])
                        count += 1
            self.assertGreater(count, 0)
        self.assertTrue(seen)

    @unittest.skipUnless((ROOT / "validate_cases.py").is_file(), "Requires the #15 author validator")
    def test_schema_and_runtime_agree_on_boundary_values(self):
        from validate_cases import VALIDATOR

        text = (ROOT / "cases/dev/field-integrity.jsonl").read_text(encoding="utf-8")
        case = json.loads(text.splitlines()[0])
        source = case["provenance"]
        for valid, changes in (
            (True, {"source_locale": "de-1996", "target_locale": "zh-Hant-TW"}),
            (True, {"provenance": dict(source, source="index", transformation="normalized")}),
            (False, {"source_locale": "en-abcd"}), (False, {"id": "a.b\n"}),
            (False, {"schema_version": 1.0}), (False, {"schema_version": True}),
            (False, {"provenance": dict(source, source=" ")}),
            (False, {"provenance": dict(source, license=" Fair-Use ")}),
            (False, {"provenance": dict(source, transformation=[])}),
            (False, {"assertions": case["assertions"] * 65}),
        ):
            with self.subTest(fields=list(changes), valid=valid):
                row = dict(case, **changes)
                self.assertEqual(valid, VALIDATOR.is_valid(row))
                if valid:
                    validate_case(row)
                else:
                    with self.assertRaises(ValueError):
                        validate_case(row)
        for name, params in (("required_tokens", {}), ("placeholder_integrity", {"syntax": "custom"})):
            for count in (0, 1, 128, 129):
                with self.subTest(name=name, count=count):
                    row = dict(case, required_tokens=["x"] * count,
                               assertions=[dict(name=name, severity="hard", params=params)])
                    valid = 1 <= count <= 128
                    self.assertEqual(valid, VALIDATOR.is_valid(row))
                    if valid:
                        validate_case(row)
                    else:
                        with self.assertRaises(ValueError):
                            validate_case(row)
