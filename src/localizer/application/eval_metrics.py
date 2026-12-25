"""Validate and aggregate offline measurements without inventing missing values."""
from __future__ import annotations

import math

_FIELDS = ("input_tokens", "output_tokens", "requests", "retries", "latency_ms", "edit_ms", "cost")
_AMOUNTS = ("cost", "cost_per_pass")
_TOTALS = set(_FIELDS) | {"cost_per_pass"}


def validate(metrics, *, summary=False):
    allowed = _TOTALS if summary else _FIELDS
    if not isinstance(metrics, dict) or any(key not in allowed for key in metrics):
        raise ValueError("Invalid metric fields")
    for key, value in metrics.items():
        if summary and value is None:
            continue
        if type(value) is not int and not (key in _AMOUNTS and type(value) is float and math.isfinite(value)):
            raise ValueError(f"Invalid metric type for {key}")
        if not 0 <= value <= (10**20 if summary else 10**15):
            raise ValueError(f"Invalid metric range for {key}")


def summarize(rows, passed):
    """Rows are in stable case ID order. Preserve integer counts and v1 summation order."""
    totals = {
        k: sum(r["metrics"][k] for r in rows) if all(k in r["metrics"] for r in rows) else None
        for k in _FIELDS
    }
    totals["cost_per_pass"] = totals["cost"] / passed if passed and totals["cost"] is not None else None
    return totals


def _same(key, supplied, expected):
    if supplied == expected:
        return True
    # Allow only the last binary digit of a decimal amount to round on export.
    return (key in _AMOUNTS and type(supplied) is float and type(expected) is float
            and abs(supplied - expected) <= max(math.ulp(supplied), math.ulp(expected)))


def baseline_totals(previous, passed):
    """Verify the exported summary, then use recomputed values for the comparison."""
    totals = previous.get("metrics")
    try:
        validate(totals, summary=True)
        if "case_results" not in previous:
            # Legacy v1 had only aggregate measurements.
            if any(k in previous for k in ("hard_failures", "assertion_count", "provenance_kinds")):
                raise ValueError("Missing case results")
            if totals.get("cost_per_pass") is not None:
                cost = totals.get("cost")
                if cost is None or not passed or not _same("cost_per_pass", totals["cost_per_pass"], cost / passed):
                    raise ValueError("Invalid cost per pass")
            return totals
        rows = sorted(previous["case_results"], key=lambda row: row["case_id"])
        for row in rows:
            validate(row.get("metrics"))
    except ValueError as error:
        raise ValueError("Invalid baseline metrics") from error
    expected = summarize(rows, passed)
    for field, value in expected.items():
        if field not in totals or not _same(field, totals[field], value):
            raise ValueError(f"Inconsistent baseline metric: {field}")
    return expected
