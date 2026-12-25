"""Offline EvalCase v1 input boundary shared by CLI, Web and desktop. Refs #15."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

from localizer.application import semantic_eval

_ID = re.compile(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+")
_LOCALE = re.compile(r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-(?:[A-Z]{2}|[0-9]{3}))?"
                     r"(?:-(?:[0-9][a-z0-9]{3}|[a-z0-9]{5,8}))*")
_PARAMS = {
    "protocol_complete": {"expected_items", "terminator", "allow_extra_items"},
    "placeholder_integrity": {"syntax", "allow_reorder", "tokens"},
    "number_fidelity": set(), "max_chars": {"limit"},
    "forbidden_renderings": {"tokens"}, "required_tokens": {"tokens"},
}
_REQUIRED = ("schema_version", "id", "source_locale", "target_locale", "domain", "source",
             "assertions", "provenance")
_FIELDS = set(_REQUIRED) | {"context", "required_tokens", "references", "difficulty", "tags"}


def _require(condition, path, message):
    if not condition:
        raise ValueError(f"{path}: {message}")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _strings(values, path, *, tokens=False):
    _require(isinstance(values, list), path, "expected a list")
    if tokens:
        _require(1 <= len(values) <= 128, path, "expected 1–128 literal tokens")
    for index, item in enumerate(values):
        _require(_text(item), f"{path}[{index}]", "expected nonblank text")


def _assertion(rule, path, case):
    _require(isinstance(rule, dict) and rule.keys() <= {"name", "severity", "params"},
             path, "expected an assertion with name, severity and optional params")
    name = rule.get("name")
    _require(_text(name) and name in _PARAMS, path + ".name", "unsupported EvalCase v1 assertion")
    _require(rule.get("severity") in ("hard", "report"), path + ".severity", "expected hard or report")
    opts, path = rule.get("params", {}), path + ".params"
    _require(isinstance(opts, dict) and opts.keys() <= _PARAMS[name], path, "unsupported parameters")
    for flag in ("allow_reorder", "allow_extra_items"):
        _require(type(opts.get(flag, False)) is bool, path + "." + flag, "expected boolean")
    if name in ("protocol_complete", "max_chars"):
        field = "limit" if name == "max_chars" else "expected_items"
        n = opts.get(field, 1 if field == "expected_items" else None)
        _require(type(n) is int and n > 0, path + "." + field, "expected positive integer")
        _require(_text(opts.get("terminator", "---END---")), path + ".terminator", "expected nonblank text")
    if name == "placeholder_integrity":
        _require(opts.get("syntax", "auto") in ("auto", "printf", "python", "icu", "custom"),
                 path + ".syntax", "unsupported placeholder syntax")
    if "tokens" in opts or name == "forbidden_renderings":
        _strings(opts.get("tokens"), path + ".tokens", tokens=True)
    elif name == "required_tokens" or opts.get("syntax") == "custom":
        _strings(case.get("required_tokens"), "$.required_tokens", tokens=True)


def validate_case(case):
    """Consume the frozen public contract without an author-tool dependency."""
    _require(isinstance(case, dict), "$", "expected an EvalCase object")
    for field in _REQUIRED:
        _require(field in case, "$." + field, "required field")
    _require(case.keys() <= _FIELDS, "$", "unexpected EvalCase v1 field")
    _require(type(case["schema_version"]) is int and case["schema_version"] == 1,
             "$.schema_version", "expected integer 1")
    _require(_text(case["id"]) and _ID.fullmatch(case["id"]), "$.id", "expected lowercase dot-separated ID")
    for key in ("source_locale", "target_locale"):
        _require(_text(case[key]) and _LOCALE.fullmatch(case[key]), "$." + key, "expected locale such as en-US")
    for key in ("source", "domain"):
        _require(_text(case[key]), "$." + key, "expected nonblank text")
    _require(isinstance(case.get("context", {}), dict), "$.context", "expected an object")
    _require(case.get("difficulty", "basic") in ("basic", "intermediate", "advanced"),
             "$.difficulty", "unsupported difficulty")
    for key in ("tags", "references", "required_tokens"):
        _strings(case.get(key, []), "$." + key)
    for index, tag in enumerate(case.get("tags", [])):
        _require(re.fullmatch(r"[a-z0-9][a-z0-9._-]*", tag), f"$.tags[{index}]", "invalid tag")
    p = case["provenance"]
    _require(isinstance(p, dict), "$.provenance", "expected an object")
    _require(p.get("kind") in ("synthetic", "public-domain", "compatible-licensed", "authorized-regression"),
             "$.provenance.kind", "unsupported provenance")
    _require(_text(p.get("license")) and p["license"].strip().casefold() not in ("unknown", "fair-use"),
             "$.provenance.license", "expected an explicit license")
    for field in ("source", "transformation"):
        if field in p:
            _require(_text(p[field]), "$.provenance." + field, "expected nonblank text")
    rules = case["assertions"]
    _require(isinstance(rules, list) and 1 <= len(rules) <= 64, "$.assertions", "expected 1–64 assertions")
    for index, rule in enumerate(rules):
        _assertion(rule, f"$.assertions[{index}]", case)
    try:
        semantic_eval.validate_rules(case)
    except ValueError as exc:
        raise ValueError(f"$.context.semantic_review: {exc}") from exc


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON member")
    return obj


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def _unicode(value, depth=0):
    if depth > 64:
        raise ValueError("JSON nesting exceeds 64 levels")
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _unicode(item, depth + 1)
    elif isinstance(value, dict):
        for key, item in value.items():
            _unicode(key, depth + 1)
            _unicode(item, depth + 1)
    elif isinstance(value, float):
        _finite(value)


def decode_json(content):
    """Reject ambiguous members and non-JSON numbers before either scorer sees them."""
    try:
        obj = json.loads(content, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
        _unicode(obj)
        return obj
    except UnicodeError as exc:
        raise ValueError("invalid Unicode in JSON") from exc
    except RecursionError as exc:
        raise ValueError("excessive JSON nesting") from exc


def read_utf8(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        line = exc.object.count(b"\n", 0, exc.start) + 1
        raise ValueError(f"{path.name}:{line}: expected UTF-8") from exc


def _records(data, label):
    if isinstance(data, str):
        data = data.removeprefix("\ufeff")
        try:
            parsed = decode_json(data)
        except json.JSONDecodeError as exc:
            if exc.msg != "Extra data":
                raise ValueError(f"{label}:{exc.lineno}: invalid JSON at column {exc.colno}") from exc
            # JSONL is delimited by LF, never by Unicode line separators in a string.
            for number, line in enumerate(data.split("\n"), 1):
                if line.strip():
                    try:
                        yield f"{label}:{number}", decode_json(line)
                    except ValueError as error:
                        raise ValueError(f"{label}:{number}: {error}") from error
            return
        except ValueError as exc:
            line = data.count("\n", 0, len(data) - len(data.lstrip())) + 1
            raise ValueError(f"{label}:{line}: {exc}") from exc
        if isinstance(parsed, dict):
            line = data.count("\n", 0, data.index("{")) + 1
            yield f"{label}:{line}", parsed
            return
        data = parsed
    _require(isinstance(data, list) and data, label, "expected a nonempty JSON array or JSONL")
    for index, item in enumerate(data):
        yield f"{label}[{index}]", item


def outputs(data, *, baseline=False):
    if not isinstance(data, str):
        return data
    rows = [item for _, item in _records(data, "baseline" if baseline else "candidates")]
    if baseline and len(rows) == 1 and isinstance(rows[0], dict) and "report_version" in rows[0]:
        return rows[0]
    return rows


def case_index(data, suite, *, files=None):
    """Use the same checks for inline input and repeated CLI file arguments."""
    _require(suite in ("dev", "locked"), "suite", "expected dev or locked")
    docs = ((p.name, read_utf8(p)) for p in files) if files is not None else (("cases", data),)
    index, seen = {}, {}
    for label, records in docs:
        for location, case in _records(records, label):
            try:
                _unicode(case)
                validate_case(case)
            except UnicodeError as exc:
                raise ValueError(f"{location}: invalid Unicode") from exc
            except ValueError as exc:
                raise ValueError(f"{location}: {exc}") from exc
            key = case["id"]
            if key in seen:
                raise ValueError(f"{location}: $.id: duplicate of {seen[key]}")
            seen[key], index[key] = location, case
            _require(len(index) <= 2000, location, "expected at most 2000 cases")
    _require(index, "cases", "expected at least one case")
    return dict(sorted(index.items()))


def manifest(index, suite):
    canonical = json.dumps([suite, index], allow_nan=False, sort_keys=True, separators=(",", ":"))
    return dict(schema_version=1, suite=suite, case_count=len(index),
                fingerprint=hashlib.sha256(canonical.encode()).hexdigest(),
                assertion_count=sum(len(c["assertions"]) for c in index.values()),
                provenance_kinds=dict(Counter(c["provenance"]["kind"] for c in index.values())))
