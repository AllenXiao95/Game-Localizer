"""Offline EvalCase v1 consumer (Refs #9, #30). No project, TM, prompt or model access."""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from localizer.application import eval_cases, semantic_eval
from localizer.application.eval_cases import validate_case as _validate  # EvalCase v1 author-tool compatibility
from localizer.application.eval_placeholders import UnsupportedPlaceholder, placeholders
from localizer.application.eval_protocol import protocol
from localizer.application.review_confidence import DEFAULT_THRESHOLD, threshold

_METRICS = ("input_tokens", "output_tokens", "requests", "retries", "latency_ms", "edit_ms", "cost")
_NUMBERS = re.compile(r"[+\-−]?\d+(?:[.,]\d+)*%?")
_JUDGE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,95}")


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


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
        return protocol(candidate.get("raw_response"), opts, candidate.get("finish_reason"))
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
        try:
            a, positional = placeholders(source, syntax, tokens)
        except UnsupportedPlaceholder as error:
            return str(error), {"syntax": syntax, "side": "source"}
        try:
            b, _ = placeholders(text, syntax, tokens)
        except UnsupportedPlaceholder as error:
            return str(error), {"syntax": syntax, "side": "candidate"}
        code = _compare(a, b, positional or not opts.get("allow_reorder", True))
    return code, {"expected": a[:24], "actual": b[:24]}


def _judge(judge):
    # Optional scores supplied with the candidate. Never call a judge or use
    # its score to decide whether a check, a case or the run passes.
    _check(isinstance(judge, dict) and judge.keys() == {"model", "rubric", "dimension", "score"}
           and all(_text(judge[k]) and _JUDGE_ID.fullmatch(judge[k]) for k in ("model", "rubric"))
           and judge["dimension"] in ("semantics", "style")
           and type(judge["score"]) in (int, float) and 0 <= judge["score"] <= 1, "Invalid judge attribution")


def _candidates(items, ids):
    _check(isinstance(items, list) and len(items) == len(ids), "Expected exactly one candidate per case")
    result = {}
    for i, row in enumerate(items):
        _check(isinstance(row, dict) and row.keys() <= {
            "case_id", "text", "raw_response", "finish_reason", "metrics", "judge"
        } and _text(row.get("case_id")) and row["case_id"] in ids and row["case_id"] not in result
            and isinstance(row.get("text"), str)
            and (row.get("raw_response") is None or isinstance(row["raw_response"], str))
            and row.get("finish_reason") in (None, "stop", "length"), f"Invalid or duplicate candidate [{i}]")
        if "judge" in row:
            _judge(row["judge"])
        metrics = row.get("metrics", {})
        _check(isinstance(metrics, dict) and metrics.keys() <= set(_METRICS), "Invalid metrics")
        for field, value in metrics.items():
            _check((type(value) is int or (field == "cost" and type(value) is float and math.isfinite(value)))
                   and 0 <= value <= 10**15, "Invalid metric value")
        result[row["case_id"]] = row
    return result


def _score(cases, candidates):
    checks, results = [], []
    for key, case in cases.items():
        candidate = candidates[key]
        references = case.get("references")
        failed, blocking = 0, 0
        for index, assertion in enumerate(case["assertions"]):
            name = assertion["name"]
            code, evidence = _assertion(case, candidate, name, assertion.get("params", {}))
            hard = (assertion["severity"] == "hard" or name in ("protocol_complete", "placeholder_integrity")
                    or code == "empty_translation")
            if code:
                failed += 1
                blocking += int(hard)
            checks.append(dict(case_id=key, assertion=name, index=index, passed=not code,
                               severity=assertion["severity"], blocking=hard, code=code or "ok",
                               message=code.replace("_", " ") if code else "Passed",
                               evidence=evidence if code or name == "protocol_complete" else {}))
        # Whitelist public metadata. Never copy source, context, references or candidate text.
        provenance = {k: case["provenance"][k] for k in ("kind", "license", "source", "transformation")
                      if k in case["provenance"]}
        row = dict(case_id=key, source_locale=case["source_locale"], target_locale=case["target_locale"],
                   domain=case["domain"], provenance=provenance, passed=not blocking, failures=failed,
                   hard_failures=blocking, reference_match=candidate["text"] in references if references else None,
                   metrics=candidate.get("metrics", {}))
        if "judge" in candidate:
            row["judge"] = candidate["judge"]
        results.append(row)
    passed = sum(row["passed"] for row in results)
    totals = {k: sum(row["metrics"][k] for row in results) if all(k in row["metrics"] for row in results)
              else None for k in _METRICS}
    totals["cost_per_pass"] = totals["cost"] / passed if passed and totals["cost"] is not None else None
    return dict(checks=checks, metrics=totals, passed_cases=passed, case_count=len(cases), case_results=results,
                semantic_review=semantic_eval.review(cases, candidates),
                references={"matched": sum(r["reference_match"] is True for r in results),
                            "total": sum(r["reference_match"] is not None for r in results)},
                failures=sum(r["failures"] for r in results), hard_failures=sum(r["hard_failures"] for r in results))


def _failures(checks):
    return {f"{row['case_id']}:{row['index']}:{row['assertion']}" for row in checks if not row["passed"]}


def _compare_runs(current, previous):
    checks = previous.get("checks")
    _check(isinstance(checks, list) and len(checks) == len(current["checks"])
           and all(isinstance(c, dict) and type(c.get("passed")) is bool
                   and _text(c.get("case_id")) and _text(c.get("assertion")) and type(c.get("index")) is int
                   for c in checks) and {(c["case_id"], c["index"], c["assertion"]) for c in checks}
           == {(c["case_id"], c["index"], c["assertion"]) for c in current["checks"]}, "Invalid baseline checks")
    before, after = _failures(checks), _failures(current["checks"])
    failed, blocked = Counter(), Counter()
    severities = {(r["case_id"], r["index"]): r["severity"] for r in current["checks"]}
    for check in checks:
        severity = severities[check["case_id"], check["index"]]
        mandatory = (severity == "hard" or check["assertion"] in ("protocol_complete", "placeholder_integrity")
                     or check.get("code") == "empty_translation")
        _check(check.get("severity") == severity and check.get("blocking") is mandatory
               and _text(check.get("code")) and check["passed"] == (check["code"] == "ok"),
               "Inconsistent baseline check outcome")
        if check["passed"]:
            continue
        failed[check["case_id"]] += 1
        if check["blocking"]:
            blocked[check["case_id"]] += 1
    passed = current["case_count"] - len(blocked)
    _check(all(type(previous.get(k)) is int for k in ("case_count", "passed_cases", "failures"))
           and previous["case_count"] == current["case_count"] and previous["passed_cases"] == passed
           and previous["failures"] == len(before) and previous.get("hard_failures", sum(blocked.values()))
           == sum(blocked.values()), "Inconsistent baseline totals")
    metrics = previous.get("metrics")
    _check(isinstance(metrics, dict), "Invalid baseline metrics")
    delta = {}
    for key, value in current["metrics"].items():
        old = metrics.get(key)
        _check(old is None or ((type(old) is int or key in ("cost", "cost_per_pass") and type(old) is float)
                               and 0 <= old <= 10**20), "Invalid baseline metric")
        delta[key] = value - old if old is not None and value is not None else None
    refs = previous.get("references")
    _check(isinstance(refs, dict) and type(refs.get("matched")) is int and type(refs.get("total")) is int
           and refs["total"] == current["references"]["total"] and 0 <= refs["matched"] <= refs["total"],
           "Invalid baseline references")
    delta.update(passed_cases=current["passed_cases"] - passed, failures=len(after) - len(before),
                 hard_failures=current["hard_failures"] - sum(blocked.values()),
                 reference_matches=current["references"]["matched"] - refs["matched"])
    diff = dict(regressions=sorted(after - before), fixes=sorted(before - after), delta=delta)
    # Original v1 reports only stored aggregate reference counts.
    if "case_results" in previous:
        rows = previous["case_results"]
        _check(isinstance(rows, list) and len(rows) == current["case_count"]
               and all(isinstance(r, dict) and _text(r.get("case_id")) for r in rows),
               "Invalid baseline case results")
        matches = {}
        index = {row["case_id"]: row for row in current["case_results"]}
        for row in rows:
            key = row["case_id"]
            _check(key in index and key not in matches and row.get("passed") is (not blocked[key])
                   and row.get("failures") == failed[key] and row.get("hard_failures") == blocked[key]
                   and row.get("provenance") == index[key]["provenance"], "Inconsistent baseline case results")
            value = row.get("reference_match")
            _check((value is None if index[key]["reference_match"] is None else type(value) is bool),
                   "Invalid baseline reference match")
            matches[key] = value
        _check(sum(v is True for v in matches.values()) == refs["matched"], "Invalid baseline reference total")
        diff["reference_losses"] = [k for k in index if matches[k] and not index[k]["reference_match"]]
        diff["reference_gains"] = [k for k in index if not matches[k] and index[k]["reference_match"]]
    return diff


def evaluate(cases, candidates, *, baseline=None, suite="dev", review_threshold=DEFAULT_THRESHOLD) -> dict[str, Any]:
    """Compare the same frozen suite by assertion identity. A fix cannot cancel a new failure."""
    return evaluate_index(eval_cases.case_index(cases, suite), candidates, baseline=baseline, suite=suite,
                          review_threshold=review_threshold)


def evaluate_index(index, candidates, *, suite, baseline=None, review_threshold=DEFAULT_THRESHOLD):
    """Score a validated index. CLI may assemble one from several independently located files."""
    manifest = eval_cases.manifest(index, suite)
    cutoff = threshold(review_threshold)
    rows = _candidates(eval_cases.outputs(candidates), index)
    baseline = eval_cases.outputs(baseline, baseline=True)
    if isinstance(baseline, list):
        previous = _score(index, _candidates(baseline, index))
    elif baseline is not None:
        _check(isinstance(baseline, dict) and type(baseline.get("report_version")) is int
               and baseline["report_version"] == 1 and baseline.get("fingerprint") == manifest["fingerprint"]
               and baseline.get("suite") == suite and baseline.get("schema_version", 1) == 1,
               "Incompatible baseline or suite")
        previous = baseline
    else:
        previous = None
    current = _score(index, rows)
    semantic_eval.select_for_review(current["semantic_review"], cutoff)
    report = {"report_version": 1, **manifest, **current}
    report["gate_passed"] = current["passed_cases"] == len(index)
    if previous is not None:
        report["comparison"] = _compare_runs(current, previous)
        if current["semantic_review"]["checks"]:
            report["semantic_review"]["comparison"] = semantic_eval.compare(
                current["semantic_review"], previous.get("semantic_review"))
        report["gate_passed"] &= not report["comparison"]["regressions"]
    return report
