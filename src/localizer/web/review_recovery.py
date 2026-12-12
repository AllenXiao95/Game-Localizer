"""Review projections and selective recovery share the same event stream and evidence."""
from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from typing import Any, Dict, Mapping, Optional, Sequence

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMGuardError
from localizer.application.review_log import (
    ACTIONS,
    ReviewDecisionEvent,
    _check_revision,
    _RECOVERABLE_ACTIONS,
    _TM_MUTATION_ACTIONS,
)

from .review import ReviewConflict, ReviewService, ReviewUnavailable, _append_changes, _matches_intended_human_write

_RECOVERY_ACTION_FILTERS = _RECOVERABLE_ACTIONS | {"all"}
_PROJECT_HISTORY_STATUSES = {"all", "current", "superseded", "reverted", "mixed", "recorded"}
MAX_RECOVERY_ITEMS = 500
INLINE_PROJECT_COORDINATES = 200
_COORDINATE_FIELDS = (
    "project_id", "adapter_id", "relative_path", "logical_key", "source_text", "source_fingerprint",
)
_AFTER_IGNORE_FIELDS = {"created_at", "updated_at"}


def _run_units(service: ReviewService, run_id: str):
    try:
        return service.index(run_id).units
    except ReviewUnavailable:
        return None


def recovery_payload_for_event(
    event: ReviewDecisionEvent,
    identity: str,
    current: Optional[Mapping[str, Any]],
    run_units: Optional[Mapping[str, Mapping[str, Any]]],
) -> tuple[Optional[Mapping[str, Any]], str]:
    """Prefer a logged after-image, then the run index, then an exact legacy anchor."""
    after = event.after.get(identity)
    if after is not None:
        return after, "after_image"
    if run_units is not None and run_units.get(identity) is not None:
        return run_units[identity], "review_index"
    before = event.before.get(identity)
    if before is not None and current is not None:
        anchor = {field: current.get(field) for field in _COORDINATE_FIELDS}
        if all(before.get(field) == value for field, value in anchor.items()):
            return anchor, "before_image"
    return None, "missing_evidence"


def _current_matches_written_state(row, event, identity, payload):
    if identity in event.after:
        after = event.after[identity]
        if row is None or after is None:
            return row is after
        # Exact comparison includes provenance. Only storage timestamps may change.
        keys = (set(row) | set(after)) - _AFTER_IGNORE_FIELDS
        return all(row.get(key) == after.get(key) for key in keys)

    if event.translation is None or not _matches_intended_human_write(row, event.translation):
        return False
    for field in _COORDINATE_FIELDS:
        value = payload.get(field)
        present = bool(value) if field == "source_fingerprint" else value not in (None, "")
        if present and row.get(field) != value:
            return False
    return True


def _audit_id(event):
    return str(event.details.get("audit_id") or event.decision_id)


def _targets(events):
    return (target for event in events for target in event.targets)


def _event_search_text(event: ReviewDecisionEvent) -> str:
    values = [
        event.run_id, event.action, event.decision_id, event.translation or "",
        event.reason, str(event.details), *event.targets,
    ]
    for mapping in (event.before, event.after):
        for row in mapping.values():
            if isinstance(row, Mapping):
                values.extend(str(row.get(key) or "") for key in (
                    "relative_path", "logical_key", "source_text", "translation"
                ))
    return "\n".join(values).casefold()


def _coordinate_value(name, *sources):
    for source in sources:
        value = source.get(name) if source else None
        if value is not None and value != "":
            return str(value)
    return ""


class _History:
    """Compute authority across *all* runs before applying any view or page filter."""

    def __init__(self, events: Sequence[ReviewDecisionEvent]):
        self.latest = {}
        self.reverted = set()
        for event in events:
            if event.action in _TM_MUTATION_ACTIONS:
                for identity in event.targets:
                    self.latest[identity] = event.decision_id
            if event.action == "revert":
                decisions = event.details.get("reverted_decision_ids") or ()
                self.reverted.update(str(item) for item in decisions if str(item))

    def status(self, event, identity):
        if event.action not in _RECOVERABLE_ACTIONS:
            return "recorded"
        if event.decision_id in self.reverted:
            return "reverted"
        return "current" if self.latest.get(identity) == event.decision_id else "superseded"

    def check(self, event, identity, current, run_units, *, for_write=False):
        """Resolve a coordinate once, preserving the separate display and restore diagnostics."""
        payload, proof = recovery_payload_for_event(event, identity, current, run_units)
        status = self.status(event, identity)
        if not for_write and status == "recorded":
            conflict = f"{event.action} 不是可恢复的 TM 写入决策"
        elif not for_write and status == "reverted":
            conflict = "该 Review 决策已经被后续 revert 撤销"
        elif not for_write and status == "superseded":
            conflict = "该坐标在此决策后已有新的人工/TM 状态"
        elif payload is None:
            conflict = (
                "没有可证明 freshness 的 after/ReviewIndex/before-image 证据" if for_write else
                "没有 after-image；历史 ReviewIndex 也不可用，且 before-image "
                "不能证明 source/coordinate 元数据未漂移"
            )
        elif self.latest.get(identity) != event.decision_id:
            conflict = "该坐标在此决策后已有新的人工/TM 决策"
        elif not _current_matches_written_state(current, event, identity, payload):
            conflict = "当前 TM 已不再等于该决策写入后的状态"
        else:
            conflict = ""
        return status, payload, proof, conflict

    def coordinates(self, events, current_rows, run_units):
        for event in events:
            for identity in event.targets:
                current = current_rows.get(identity)
                status, payload, proof, conflict = self.check(event, identity, current, run_units)
                before = event.before.get(identity)
                sources = payload, before, current
                after = event.after.get(identity) or {}
                yield {
                    "decision_id": event.decision_id,
                    "stable_identity": identity,
                    "relative_path": _coordinate_value("relative_path", *sources),
                    "logical_key": _coordinate_value("logical_key", *sources),
                    "source_text": _coordinate_value("source_text", *sources),
                    "source_fingerprint": _coordinate_value("source_fingerprint", *sources),
                    "before_translation": (before or {}).get("translation"),
                    "after_translation": after.get("translation") if identity in event.after else event.translation,
                    "current_translation": (current or {}).get("translation"),
                    "current_origin": (current or {}).get("origin"),
                    "current_review_state": (current or {}).get("review_state"),
                    "status": status,
                    "revertible": not conflict,
                    "recovery_proof": proof,
                    "conflict_reason": conflict,
                }


def _summary(events):
    first = events[0]
    translations = {event.translation for event in events}
    return {
        "action": first.action,
        "decided_at": events[-1].decided_at,
        "reason": first.reason,
        "actor": dict(first.actor),
        "translation": next(iter(translations)) if len(translations) == 1 else None,
    }


def recovery_operations(
    service: ReviewService,
    run_id: str,
    *,
    action: str = "unify",
    limit: int = 100,
) -> Dict[str, Any]:
    """Run history groups related writes by audit, even when their actions differ."""
    if action not in _RECOVERY_ACTION_FILTERS:
        raise ValueError(
            f"unsupported recovery action filter {action!r}; "
            f"expected one of {sorted(_RECOVERY_ACTION_FILTERS)}"
        )
    index = service.index(run_id)
    log = service._log()
    all_events = log.read_all()
    history = _History(all_events)
    grouped = {}
    for event in all_events:
        if event.run_id != run_id or event.action not in _RECOVERABLE_ACTIONS:
            continue
        if action == "all" or event.action == action:
            grouped.setdefault(_audit_id(event), []).append(event)

    page = list(reversed(grouped))[:max(1, min(int(limit), 200))]
    identities = {target for key in page for target in _targets(grouped[key])}
    with SQLiteTranslationMemory(service.config.tm.database) as tm:
        current = tm.rows_for(list(identities))

    operations = []
    for audit_id in page:
        events = grouped[audit_id]
        rows = list(history.coordinates(events, current, index.units))
        safe_count = sum(row["revertible"] for row in rows)
        operations.append({
            "audit_id": audit_id,
            **_summary(events),
            "coordinate_count": len(rows),
            "revertible_count": safe_count,
            "conflict_count": len(rows) - safe_count,
            "coordinates": rows,
        })
    return {
        "available": True,
        "run_id": run_id,
        "action": action,
        "total": len(grouped),
        "operations": operations,
        "log_revision": log.revision(),
    }


def _inline_coordinates(service, history, by_run):
    """Fetch one TM batch, then load each run's sidecar once without retaining other runs."""
    if not by_run:
        return
    identities = dict.fromkeys(
        target for operations in by_run.values()
        for _, events in operations for target in _targets(events)
    )
    with SQLiteTranslationMemory(service.config.tm.database) as tm:
        current = tm.rows_for(list(identities))
    for run_id, operations in by_run.items():
        units = _run_units(service, run_id)
        for operation, events in operations:
            rows = list(history.coordinates(events, current, units))
            operation["coordinates"] = rows
            operation["revertible_count"] = sum(row["revertible"] for row in rows)
            # Project conflicts exclude already reverted or superseded decisions.
            operation["conflict_count"] = operation["current_count"] - operation["revertible_count"]


def project_change_history(
    service: ReviewService,
    *,
    action: str = "all",
    status: str = "all",
    run_id: str = "",
    query: str = "",
    limit: int = 100,
    offset: int = 0,
) -> Dict[str, Any]:
    """Count every matching audit, projecting TM details only for small audits on this page."""
    if action != "all" and action not in ACTIONS:
        raise ValueError(
            f"unsupported project history action {action!r}; "
            f"expected 'all' or one of {sorted(ACTIONS)}"
        )
    if status not in _PROJECT_HISTORY_STATUSES:
        raise ValueError(
            f"unsupported project history status {status!r}; "
            f"expected one of {sorted(_PROJECT_HISTORY_STATUSES)}"
        )
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    wanted_run = str(run_id or "").strip()
    needle = str(query or "").strip().casefold()

    log = service._log()
    all_events = log.read_all()
    history = _History(all_events)
    grouped = {}
    for event in all_events:
        if action != "all" and event.action != action:
            continue
        if not wanted_run or event.run_id == wanted_run:
            key = event.run_id, event.action, _audit_id(event)
            grouped.setdefault(key, []).append(event)

    total = 0
    operations = []
    by_run = {}
    for (event_run, _, audit_id), events in reversed(grouped.items()):
        if needle and not any(needle in _event_search_text(event) for event in events):
            continue
        counts = Counter(history.status(e, target) for e in events for target in e.targets)
        op_status = next(iter(counts), "recorded") if len(counts) <= 1 else "mixed"
        if status != "all" and op_status != status:
            continue
        total += 1
        count = sum(counts.values())
        inline = count <= INLINE_PROJECT_COORDINATES
        if inline and count:
            # Preserve validation of referenced sidecars even beyond this page.
            by_run.setdefault(event_run, [])
        if total <= offset or len(operations) >= limit:
            continue
        operation = {
            "audit_id": audit_id,
            "run_id": event_run,
            **_summary(events),
            "details": dict(events[0].details),
            "decision_ids": [event.decision_id for event in events],
            "coordinate_count": count,
            "current_count": counts["current"],
            "superseded_count": counts["superseded"],
            "reverted_count": counts["reverted"],
            "status": op_status,
            "coordinates_inline": inline,
            "coordinates": [],
            "revertible_count": None,
            "conflict_count": None,
        }
        if inline and count:
            by_run[event_run].append((operation, events))
        operations.append(operation)

    _inline_coordinates(service, history, by_run)
    return {
        "available": True,
        "scope": "project_review_history",
        "action": action,
        "status": status,
        "run_id": wanted_run,
        "query": query,
        "total": total,
        "offset": offset,
        "limit": limit,
        "operations": operations,
        "run_ids": list(dict.fromkeys(e.run_id for e in reversed(all_events) if str(e.run_id).strip())),
        "log_revision": log.revision(),
        "inline_coordinate_limit": INLINE_PROJECT_COORDINATES,
        "note": (
            "仅覆盖 append-only ReviewDecisionLog 中的人工审查/操作决策；"
            "大 audit 这里只返回摘要，coordinate 通过分页 detail endpoint 查询；"
            "不代表 Provider、Planner 或 TM 生命周期的完整事件流。"
        ),
    }


def _selected_decisions(all_events, wanted, run_id):
    by_id = {event.decision_id: event for event in all_events}
    missing = set(wanted) - by_id.keys()
    if missing:
        raise ValueError(f"unknown decision ids: {', '.join(sorted(missing))}")
    events = [by_id[key] for key in wanted]
    foreign = [event.decision_id for event in events if event.run_id != run_id]
    if foreign:
        raise ValueError("recovery decisions must belong to the selected run: " + ", ".join(foreign))
    unsupported = [event.decision_id for event in events if event.action not in _RECOVERABLE_ACTIONS]
    if unsupported:
        raise ValueError("selected decisions are not recoverable TM writes: " + ", ".join(unsupported))

    selected = {}
    for event in events:
        if len(event.targets) != 1:
            raise ValueError(f"decision {event.decision_id} does not have a single coordinate target")
        identity = event.targets[0]
        if identity in selected:
            raise ValueError(
                f"multiple selected decisions target {identity}; recover one state transition at a time"
            )
        selected[identity] = event
    return selected


def _snapshots(rows):
    return [{"stable_identity": identity, "row": row} for identity, row in rows.items()]


def _restore_selection(service, run_id, history, selected):
    units = _run_units(service, run_id)
    proofs = {}
    conflicts = []
    with SQLiteTranslationMemory(service.config.tm.database) as tm:
        rows = tm.rows_for(list(selected))
        before = {key: rows.get(key) for key in selected}
        desired = {key: event.before.get(key) for key, event in selected.items()}
        for key, event in selected.items():
            _, _, proof, conflict = history.check(event, key, before[key], units, for_write=True)
            proofs[key] = proof
            if conflict:
                conflicts.append(f"{key}: {conflict}")
        if conflicts:
            more = "" if len(conflicts) <= 5 else f"；另有 {len(conflicts) - 5} 条"
            raise ReviewConflict("选择中存在证据不足或已过期的撤销决策，整批未修改：" + "; ".join(conflicts[:5]) + more)
        try:
            # A different process can write even while the dashboard lock is held.
            after = tm._restore_if_unchanged(_snapshots(desired), before, require_human=True)
        except TMGuardError as exc:
            raise ReviewConflict(str(exc)) from exc
    return proofs, before, after


def safe_revert(
    service: ReviewService,
    run_id: str,
    decision_ids: Sequence[str],
    *,
    reason: str,
    expected_log_revision: Optional[str] = None,
) -> Dict[str, Any]:
    """Restore an entire verified selection, then record it before updating the ledger."""
    lock = getattr(service, "mutation_lock", None)
    with lock if lock is not None else nullcontext():
        service._assert_writable()
        wanted = list(dict.fromkeys(str(item) for item in decision_ids if str(item)))
        if not wanted:
            raise ValueError("revert requires at least one decision_id")
        if len(wanted) > MAX_RECOVERY_ITEMS:
            raise ValueError(f"selective recovery accepts at most {MAX_RECOVERY_ITEMS} decisions per request")
        if not reason.strip():
            raise ValueError("selective recovery requires a non-empty reason")

        log = service._log()
        revision = log.revision()
        _check_revision(revision, expected_log_revision)
        events = log.read_all()
        selected = _selected_decisions(events, wanted, run_id)
        targets = list(selected)
        proofs, before, after = _restore_selection(service, run_id, _History(events), selected)
        unique_proofs = set(proofs.values())
        mode = "selective_coordinate"
        if "before_image" in unique_proofs:
            mode += "_historical_before_image"
        revert_event = ReviewDecisionEvent(
            action="revert",
            run_id=run_id,
            targets=tuple(targets),
            reason=reason,
            before=before,
            after=after,
            details={"reverted_decision_ids": wanted, "recovery_mode": mode, "recovery_proofs": proofs},
            actor=service._actor(),
        )
        revision, _, append_error = _append_changes(
            service.config.tm.database, log, [revert_event], revision,
        )
        ledger = service.ledger(run_id)
        for identity in targets:
            ledger.mark(identity, "reverted", decision_id=revert_event.decision_id)
        service._ledger_path(run_id).parent.mkdir(parents=True, exist_ok=True)
        ledger.save()
        if append_error is not None:
            raise append_error
        return {
            "complete": True,
            "restored": len(after),
            "targets": targets,
            "reverted_decision_ids": wanted,
            "decision_id": revert_event.decision_id,
            "recovery_proof": next(iter(unique_proofs)) if len(unique_proofs) == 1 else "mixed",
            "log_revision": revision,
        }
