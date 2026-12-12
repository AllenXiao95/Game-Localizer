from __future__ import annotations

from collections import Counter
from typing import Any, Dict, Sequence

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.review_log import ReviewDecisionEvent

from .review import ReviewService
from .review_recovery import _History, _audit_id, _run_units, _targets, safe_revert

_SEARCH_FIELDS = (
    "relative_path", "logical_key", "source_text", "stable_identity",
    "before_translation", "after_translation", "current_translation", "conflict_reason",
)
_COORDINATE_STATUSES = {"all", "current", "superseded", "reverted", "recorded"}
_RECOVERY_FILTERS = {"all", "revertible", "blocked"}


def project_history_coordinates(
    service: ReviewService,
    *,
    run_id: str,
    action: str,
    audit_id: str,
    query: str = "",
    status: str = "all",
    recovery: str = "all",
    limit: int = 100,
    offset: int = 0,
) -> Dict[str, Any]:
    """Paged coordinate inspection for one project-level Review operation.

    This module is now read-only.  It resolves the same evidence as the canonical
    :func:`safe_revert`, but never restores TM itself.
    """
    if status not in _COORDINATE_STATUSES:
        raise ValueError(f"unsupported coordinate status: {status}")
    if recovery not in _RECOVERY_FILTERS:
        raise ValueError(f"unsupported recovery filter: {recovery}")
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    needle = str(query or "").strip().casefold()

    all_events = service._log().read_all()
    events = [
        event for event in all_events
        if event.run_id == run_id and event.action == action and _audit_id(event) == audit_id
    ]
    if not events:
        raise ValueError("project history operation not found")
    history = _History(all_events)
    with SQLiteTranslationMemory(service.config.tm.database) as tm:
        current_rows = tm.rows_for(list(dict.fromkeys(_targets(events))))
    run_units = _run_units(service, run_id)

    page = []
    status_counts = Counter()
    proof_counts = Counter()
    operation_revertible_total = revertible_total = total = 0
    for row in history.coordinates(events, current_rows, run_units):
        status_counts[row["status"]] += 1
        proof_counts[row["recovery_proof"]] += 1
        operation_revertible_total += row["revertible"]
        if status != "all" and row["status"] != status:
            continue
        if recovery != "all" and row["revertible"] != (recovery == "revertible"):
            continue
        if needle:
            haystack = "\n".join(str(row[key] or "") for key in _SEARCH_FIELDS)
            if needle not in haystack.casefold():
                continue
        if offset <= total < offset + limit:
            page.append(row)
        total += 1
        revertible_total += row["revertible"]
    return {
        "available": True,
        "run_id": run_id,
        "action": action,
        "audit_id": audit_id,
        "query": query,
        "status": status,
        "recovery": recovery,
        "total": total,
        "offset": offset,
        "limit": limit,
        "coordinates": page,
        "status_counts": dict(status_counts),
        "proof_counts": dict(proof_counts),
        "revertible_total": revertible_total,
        "operation_revertible_total": operation_revertible_total,
        "log_revision": service._log().revision(),
        "run_index_available": run_units is not None,
    }


def safe_revert_with_history_fallback(
    service: ReviewService,
    run_id: str,
    decision_ids: Sequence[str],
    *,
    reason: str,
    expected_log_revision: str | None = None,
) -> Dict[str, Any]:
    """Compatibility alias; recovery now has exactly one implementation."""
    return safe_revert(
        service,
        run_id,
        decision_ids,
        reason=reason,
        expected_log_revision=expected_log_revision,
    )
