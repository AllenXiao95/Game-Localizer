"""Offline EvalCase v1 consumer (Refs #9, #30). No project, TM, prompt or model access."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from typing import Any

from localizer.application import semantic_eval
from localizer.application.review_confidence import DEFAULT_THRESHOLD, threshold

_ID = re.compile(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+")
_LOCALE = re.compile(r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-(?:[A-Z]{2}|[0-9]{3}))?(?:-[a-z0-9]{4,8})*")
_PARAMS = {
    "protocol_complete": {"expected_items", "terminator", "allow_extra_items"},
    "placeholder_integrity": {"syntax", "allow_reorder", "tokens"},
    "number_fidelity": set(), "max_chars": {"limit"},
    "forbidden_renderings": {"tokens"}, "required_tokens": {"tokens"},
}
_METRICS = ("input_tokens", "output_tokens", "requests", "retries", "latency_ms", "edit_ms", "cost")
_PRINTF = re.compile(r"%%|%(?:\([^)]+\)|\d+\$)?[-+ #0']*(?:\d+|\*)?(?:\.(?:\d+|\*))?(?:hh|ll|[hlLzjt])?[diuoxXfFeEgGcsarAp]")
_BRACE = re.compile(r"{{|}}|{(?:[\w.\[\]-]+)?(?:![rsa])?(?::[^{}]*)?}")
_NUMBERS = re.compile(r"[+\-−]?\d+(?:[.,]\d+)*%?")
_REQUIRED = {"schema_version", "id", "source_locale", "target_locale", "domain", "source", "assertions", "provenance"}
_OPTIONAL = {"context", "required_tokens", "references", "difficulty", "tags"}


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _strings(values):
    return isinstance(values, list) and all(_text(x) for x in values)


def _positive(n):
    return type(n) is int and n > 0


def _validate(case):
    _check(isinstance(case, dict) and _REQUIRED <= case.keys() <= _REQUIRED | _OPTIONAL,
           "Invalid EvalCase v1 fields")
    _check(type(case["schema_version"]) is int and case["schema_version"] == 1, "Expected EvalCase v1")
    _check(_text(case["id"]) and _ID.fullmatch(case["id"]), "Invalid case ID")
    _check(all(_text(case[k]) and _LOCALE.fullmatch(case[k]) for k in ("source_locale", "target_locale")),
           "Invalid locale")
    _check(_text(case["source"]) and _text(case["domain"]) and isinstance(case.get("context", {}), dict),
           "Invalid source, domain or context")
    _check(case.get("difficulty", "basic") in ("basic", "intermediate", "advanced"), "Invalid difficulty")
    for k in ("tags", "references", "required_tokens"):
        _check(_strings(case.get(k, [])), f"Invalid {k}")
    _check(all(re.fullmatch(r"[a-z0-9][a-z0-9._-]*", tag) for tag in case.get("tags", [])), "Invalid tag")
    p = case["provenance"]
    _check(isinstance(p, dict) and p.get("kind") in (
        "synthetic", "public-domain", "compatible-licensed", "authorized-regression"
    ) and _text(p.get("license")) and p["license"].strip().casefold() not in ("unknown", "fair-use"),
           "Missing provenance or invalid license")
    _check(isinstance(case["assertions"], list) and 0 < len(case["assertions"]) <= 64, "Missing or excessive assertions")
    for assertion in case["assertions"]:
        _check(isinstance(assertion, dict) and set(assertion) <= {"name", "severity", "params"}
               and assertion.get("severity") in ("hard", "report"), "Invalid assertion")
        name, opts = assertion.get("name"), assertion.get("params", {})
        _check(_text(name) and name in _PARAMS and isinstance(opts, dict) and opts.keys() <= _PARAMS[name],
               "Unsupported assertion or parameters")
        for flag in ("allow_reorder", "allow_extra_items"):
            _check(type(opts.get(flag, False)) is bool, f"Invalid {flag}")
        if name == "protocol_complete":
            _check(_positive(opts.get("expected_items", 1)) and _text(opts.get("terminator", "---END---")),
                   "Invalid protocol parameters")
        if name == "max_chars":
            _check(_positive(opts.get("limit")), "Expected positive max_chars.limit")
        if name == "placeholder_integrity":
            _check(opts.get("syntax", "auto") in ("auto", "printf", "python", "icu", "custom"),
                   "Unsupported placeholder syntax")
        if name in ("required_tokens", "forbidden_renderings") or opts.get("syntax") == "custom" or "tokens" in opts:
            tokens = opts.get("tokens", case.get("required_tokens") if name != "forbidden_renderings" else None)
            _check(_strings(tokens) and 0 < len(tokens) <= 128, "Expected literal tokens")


def _protocol(raw, options):
    if not _text(raw):
        return "protocol_missing_item", {}
    lines = raw.strip().splitlines()
    end = options.get("terminator")
    if end and lines[-1].strip() != end:
        return "protocol_missing_terminator", {}
    if end or lines[-1].strip() == "---END---":
        lines.pop()
    count = options.get("expected_items", 1)
    for index, line in enumerate(lines, 1):
        m = re.fullmatch(r"\[(\d+)]\s*(\S.*)", line)
        if not m or m[1] != str(index) or re.search(r"\[\d+]", m[2]):
            return "protocol_malformed_item", {"index": index}
    if len(lines) < count or (len(lines) > count and not options.get("allow_extra_items")):
        return ("protocol_missing_item" if len(lines) < count else "protocol_extra_item",
                {"expected": count, "actual": len(lines)})
    return "", {}


def _placeholders(text, syntax, literals):
    if syntax == "custom":
        return re.findall("|".join(map(re.escape, sorted(literals, key=len, reverse=True))), text)
    matches = []
    if syntax in ("auto", "printf"):
        matches.extend((m.start(), m[0]) for m in _PRINTF.finditer(text) if m[0] != "%%")
    if syntax in ("auto", "python", "icu"):
        matches.extend((m.start(), m[0]) for m in _BRACE.finditer(text) if m[0] not in ("{{", "}}"))
    return [token for _, token in sorted(matches)]


def _compare(expected, actual, ordered):
    before, after = Counter(expected), Counter(actual)
    if before != after:
        if before.keys() == after.keys():
            return "placeholder_count_mismatch"
        if before - after and after - before:
            return "placeholder_mutated"
        return "placeholder_missing" if before - after else "placeholder_extra"
    return "placeholder_order" if ordered and expected != actual else ""


def _assertion(case, candidate, name, opts):
    source, text = case["source"], candidate["text"]
    if not text.strip():
        return "empty_translation", {}
    if name == "protocol_complete":
        return _protocol(candidate.get("raw_response"), opts)
    if name == "max_chars":
        return ("max_chars_exceeded" if len(text) > opts["limit"] else "",
                {"limit": opts["limit"], "actual": len(text)})
    tokens = opts.get("tokens", case.get("required_tokens", []))
    if name in ("required_tokens", "forbidden_renderings"):
        failed = [t for t in tokens if (t in text) == (name == "forbidden_renderings")]
        return (name if failed else "", {"tokens": failed})
    if name == "number_fidelity":
        a, b = _NUMBERS.findall(source), _NUMBERS.findall(text)
        code = "" if Counter(a) == Counter(b) else "number_mismatch"
    else:
        syntax = opts.get("syntax", "auto")
        if syntax in ("auto", "icu") and any(re.search(r"{[^{}]*,\s*(plural|select|selectordinal)\b", s)
                                                for s in (source, text)):
            return "unsupported_icu_pattern", {}
        a, b = (_placeholders(s, syntax, tokens) for s in (source, text))
        positional = any(t == "{}" or (t.startswith("%") and not re.match(r"%(?:\(|\d+\$)", t)) for t in a)
        code = _compare(a, b, positional or not opts.get("allow_reorder", True))
    return code, {"expected": a[:24], "actual": b[:24]}


def _candidates(items, ids):
    _check(isinstance(items, list) and len(items) == len(ids), "Expected exactly one candidate per case")
    result = {}
    for row in items:
        _check(isinstance(row, dict) and set(row) <= {"case_id", "text", "raw_response", "metrics"}
               and _text(row.get("case_id")) and row["case_id"] in ids and row["case_id"] not in result
               and isinstance(row.get("text"), str)
               and (row.get("raw_response") is None or isinstance(row["raw_response"], str)), "Invalid or duplicate candidate")
        metrics = row.get("metrics", {})
        _check(isinstance(metrics, dict) and metrics.keys() <= set(_METRICS), "Invalid metrics")
        for field, value in metrics.items():
            _check((type(value) is int or (field == "cost" and type(value) is float and math.isfinite(value)))
                   and 0 <= value <= 10**15, "Invalid metric value")
        result[row["case_id"]] = row
    return result


def _score(cases, rows):
    candidates = _candidates(rows, cases)
    checks, referenced, matched = [], 0, 0
    hard_cases = set()
    for key, case in cases.items():
        candidate = candidates[key]
        if case.get("references"):
            referenced += 1
            matched += candidate["text"] in case["references"]
        for index, assertion in enumerate(case["assertions"]):
            name = assertion["name"]
            code, evidence = _assertion(case, candidate, name, assertion.get("params", {}))
            hard = (assertion["severity"] == "hard" or name in ("protocol_complete", "placeholder_integrity")
                    or code in ("empty_translation", "unsupported_icu_pattern"))
            if code and hard:
                hard_cases.add(key)
            checks.append(dict(case_id=key, assertion=name, index=index, passed=not code,
                               severity=assertion["severity"], blocking=hard, code=code or "ok",
                               message=code.replace("_", " ") if code else "Passed",
                               evidence=evidence if code else {}))
    totals = {k: sum(row["metrics"][k] for row in rows) if all(k in row.get("metrics", {}) for row in rows)
              else None for k in _METRICS}
    passed = len(cases) - len(hard_cases)
    totals["cost_per_pass"] = totals["cost"] / passed if passed and totals["cost"] is not None else None
    return dict(checks=checks, metrics=totals, passed_cases=passed, case_count=len(cases),
                semantic_review=semantic_eval.review(cases, candidates),
                references={"matched": matched, "total": referenced},
                failures=sum(not c["passed"] for c in checks))


def _failures(checks):
    return {f"{row['case_id']}:{row['index']}:{row['assertion']}" for row in checks if not row["passed"]}


def evaluate(cases, candidates, *, baseline=None, suite="dev", review_threshold=DEFAULT_THRESHOLD) -> dict[str, Any]:
    """Compare the same frozen suite by assertion identity. A fix cannot cancel a new failure."""
    _check(suite in ("dev", "locked") and isinstance(cases, list) and 0 < len(cases) <= 2000,
           "Expected 1–2000 cases in dev or locked")
    index = {}
    for case in cases:
        _validate(case)
        _check(case["id"] not in index, "Duplicate case ID")
        index[case["id"]] = case
    canonical = json.dumps([suite, index], allow_nan=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    current = _score(index, candidates)
    semantic_eval.select_for_review(current["semantic_review"], threshold(review_threshold))
    report = dict(report_version=1, suite=suite, fingerprint=digest, **current)
    report["gate_passed"] = current["passed_cases"] == len(index)
    if baseline is not None:
        if isinstance(baseline, list):
            previous = _score(index, baseline)
        else:
            _check(isinstance(baseline, dict) and baseline.get("report_version") == 1
                   and baseline.get("fingerprint") == digest and baseline.get("suite") == suite,
                   "Incompatible baseline or suite")
            previous = baseline
        checks = previous.get("checks")
        _check(isinstance(checks, list) and len(checks) == len(current["checks"])
               and all(isinstance(c, dict) and type(c.get("passed")) is bool
                       and _text(c.get("case_id")) and _text(c.get("assertion")) and type(c.get("index")) is int
                       for c in checks) and {(c["case_id"], c["index"], c["assertion"]) for c in checks}
               == {(c["case_id"], c["index"], c["assertion"]) for c in current["checks"]}, "Invalid baseline checks")
        before, after = _failures(checks), _failures(current["checks"])
        metrics = previous.get("metrics")
        _check(isinstance(metrics, dict), "Invalid baseline metrics")
        delta = {}
        for key, value in current["metrics"].items():
            old = metrics.get(key)
            _check(old is None or (type(old) in (int, float) and 0 <= old <= 10**20), "Invalid baseline metric")
            delta[key] = value - old if old is not None and value is not None else None
        report["comparison"] = dict(regressions=sorted(after - before), fixes=sorted(before - after), delta=delta)
        if current["semantic_review"]["checks"]:
            report["semantic_review"]["comparison"] = semantic_eval.compare(
                current["semantic_review"], previous.get("semantic_review"))
        report["gate_passed"] &= not (after - before)
    return report
