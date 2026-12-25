"""Optional, local semantic review evidence for EvalCase v1 (Refs #9, #30).

The evaluator only sees declared renderings. A match is evidence for that concept,
not a claim that the translation is correct. No model, prompt or TM access.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import unicodedata

from localizer.application.review_confidence import semantic_score


REVIEW_VERSION = 1


def _normalize(value):
    return " ".join(unicodedata.normalize("NFC", value).split())


def _literals(items, *, required=False):
    if (not isinstance(items, list) or len(items) > 16 or (required and not items)
            or any(not isinstance(s, str) or not s.strip() or len(s) > 160 for s in items)):
        raise ValueError("Expected 1–16 short semantic renderings")
    normalized = [_normalize(s) for s in items]
    if len(set(normalized)) != len(items):
        raise ValueError("Duplicate semantic rendering")
    return normalized


def _rules(case):
    rules = case.get("context", {}).get("semantic_review", [])
    if not isinstance(rules, list) or len(rules) > 16:
        raise ValueError("Expected up to 16 semantic review rules")
    for rule in rules:
        if (not isinstance(rule, dict) or set(rule) - {"kind", "accept", "avoid", "match", "group"}
                or rule.get("kind") not in ("proper_name", "item", "action", "meaning")
                or rule.get("match", "exact") not in ("exact", "contains")):
            raise ValueError("Invalid semantic review rule")
        accept = _literals(rule.get("accept"), required=True)
        avoid = _literals(rule.get("avoid", []))
        if set(accept) & set(avoid):
            raise ValueError("Conflicting semantic renderings")
        group = rule.get("group")
        if "group" in rule and (not isinstance(group, str) or not group.strip() or len(group) > 96):
            raise ValueError("Invalid semantic consistency group")
        yield rule, accept, avoid


def validate_rules(case):
    """Fail before scoring if an optional advisory rule cannot be interpreted."""
    for _ in _rules(case):
        pass


def review(cases, candidates):
    checks, groups = [], defaultdict(list)
    for key, case in cases.items():
        text = _normalize(candidates[key]["text"])
        for index, (rule, accept, avoid) in enumerate(_rules(case)):
            exact = rule.get("match", "exact") == "exact"
            hits = [v for v in accept if (v == text if exact else v in text)]
            excluded = [v for v in avoid if v in text]
            # Prefer the longest alias within a compound, not the first declared alias.
            hits = [v for v in hits if not any(v != other and v in other for other in hits)]
            # Multiple approved synonyms are fine. Only a consistency comparison
            # needs a unique representative for a particular occurrence.
            code = ("avoided_rendering" if excluded else "missing_rendering" if not hits
                    else "ambiguous_rendering" if rule.get("group") and len(hits) > 1 else "matched")
            row = dict(case_id=key, index=index, kind=rule["kind"], code=code,
                       matched=hits, avoided=excluded)
            checks.append(row)
            if rule.get("group"):
                group = (case["source_locale"], case["target_locale"], case["domain"],
                         rule["kind"], rule["group"])
                groups[group].append(row)
    comparable = 0
    for members in groups.values():
        eligible = [row for row in members if row["code"] == "matched"]
        if len({r["case_id"] for r in eligible}) < 2:
            continue
        comparable += 1
        if len({r["matched"][0] for r in eligible}) > 1:
            for row in eligible:
                row["code"] = "inconsistent_rendering"
    flagged = [r for r in checks if r["code"] != "matched"]
    covered = len({r["case_id"] for r in checks})
    return dict(version=REVIEW_VERSION, covered_cases=covered, unchecked_cases=len(cases) - covered,
                flagged_cases=len({r["case_id"] for r in flagged}),
                comparable_groups=comparable, checks=checks, by_kind=dict(Counter(r["kind"] for r in checks)))


def select_for_review(report, cutoff):
    """Filter only the advisory queue. Keep full diagnostics and baseline identity."""
    queued = set()
    for row in report["checks"]:
        row["confidence"] = semantic_score(row["code"])
        row["needs_review"] = row["confidence"] > cutoff
        if row["needs_review"]:
            queued.add(row["case_id"])
    report.update(threshold=cutoff, review_cases=len(queued), below_or_equal=report["flagged_cases"] - len(queued))


def compare(current, previous):
    """Keep semantic flags separate from deterministic gate regressions."""
    def indexed(report):
        rows = report.get("checks") if isinstance(report, dict) else None
        if not isinstance(rows, list) or report.get("version") != REVIEW_VERSION:
            raise ValueError("Missing semantic baseline checks")
        result = {}
        for row in rows:
            if (not isinstance(row, dict) or type(row.get("index")) is not int
                    or any(not isinstance(row.get(field), str) for field in ("case_id", "kind", "code"))
                    or row["code"] not in ("matched", "missing_rendering", "avoided_rendering",
                                            "ambiguous_rendering", "inconsistent_rendering")):
                raise ValueError("Invalid semantic baseline")
            key = f'{row["case_id"]}:{row["index"]}:{row["kind"]}'
            if key in result:
                raise ValueError("Duplicate semantic baseline check")
            result[key] = row["code"]
        return result
    after, before = indexed(current), indexed(previous)
    if after.keys() != before.keys():
        raise ValueError("Different semantic baseline checks")
    return dict(new_flags=sorted(k for k in after if after[k] != "matched" and before[k] == "matched"),
                cleared_flags=sorted(k for k in after if after[k] == "matched" and before[k] != "matched"))
