"""Check public EvalCase v1 JSONL files without loading the evaluator."""

import argparse
import json
from pathlib import Path

from jsonschema import Draft202012Validator, validators

SCHEMA = json.loads(Path(__file__).with_name("evalcase-v1.schema.json").read_text(encoding="utf-8"))

# JSON Schema accepts 1.0 as an integer. The v1 consumer requires a JSON integer literal.
StrictValidator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, value: type(value) is int),
)
VALIDATOR = StrictValidator(SCHEMA)


def _diagnostic(error):
    # A case can contain locked source text. Report the constraint, never the input value.
    if error.validator in ("required", "additionalProperties"):
        return error.message
    if error.validator == "not":
        return "supply an explicit license other than unknown or fair-use"
    if error.validator == "pattern" and "description" in error.schema:
        return f"expected {error.schema['description']}"
    return f"expected {error.validator} {error.validator_value}"


def _invalid_constant(_):
    raise ValueError("non-finite number in JSON")


def validate(paths):
    seen = {}
    for path in paths:
        start = len(seen)
        with path.open(encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                location = f"{path}:{number}"
                try:
                    case = json.loads(line, parse_constant=_invalid_constant)
                except ValueError as error:
                    raise ValueError(f"{location}: invalid JSON: {error}") from error
                error = next(VALIDATOR.iter_errors(case), None)
                if error:
                    raise ValueError(f"{location}: {error.json_path}: {_diagnostic(error)}")
                key = case["id"]
                if key in seen:
                    raise ValueError(f"{location}: $.id: duplicate of {seen[key]}")
                seen[key] = location
        if len(seen) == start:
            raise ValueError(f"{path}: expected at least one case")
    return len(seen)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        print(f"Validated {validate(args.cases)} EvalCase v1 records")
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
