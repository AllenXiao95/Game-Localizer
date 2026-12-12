"""Dashboard mutations share a lock with task admission and TM maintenance.

ReviewIndex remains immutable. The log records TM after-images and exact group
acknowledgements, while reads project current TM values onto visible members.
"""
from __future__ import annotations

import threading
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional, Sequence

from localizer.adapters.storage._review_journal import _ReviewJournal
from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMGuardError
from localizer.application.review_index import ReviewIndex
from localizer.application.review_log import (
    LogRevisionMismatch,
    ReviewDecisionEvent,
    ReviewDecisionLog,
    _TM_MUTATION_ACTIONS,
)

from localizer.infrastructure.workspace import validate_run_id
from .review import (
    MAX_DECISION_ITEMS, ReviewConflict, ReviewService, _MARK_ACTIONS,
    _matches_intended_human_write, _project_ledger, _reconcile,
)


class SnapshottingReviewDecisionLog(ReviewDecisionLog):
    """Append the authoritative event together with the TM state it produced."""

    def __init__(self, path: Path, tm_database: Path) -> None:
        super().__init__(path)
        self.tm_database = Path(tm_database)

    def append(
        self,
        events: Sequence[ReviewDecisionEvent],
        *,
        expected_revision: Optional[str] = None,
    ) -> str:
        pending = [
            i for i, event in enumerate(events)
            if event.action in _TM_MUTATION_ACTIONS and event.targets and not event.after
        ]
        if not pending:
            return super().append(events, expected_revision=expected_revision)

        identities = dict.fromkeys(target for i in pending for target in events[i].targets)
        with SQLiteTranslationMemory(self.tm_database, read_only=True) as tm:
            rows = tm.rows_for(list(identities))
        enriched = list(events)
        for i in pending:
            event = events[i]
            after = {target: rows.get(target) for target in event.targets}
            enriched[i] = replace(event, after=after)
        return super().append(enriched, expected_revision=expected_revision)


class CoordinatedReviewService(ReviewService):
    """ReviewService with one explicit production mutation critical section.

    ``RLock`` is intentional: ``unify_majorities`` enters the outer guard and then
    calls ``self.commit()``, which re-enters the same lock. The Dashboard passes the
    *same* lock to TaskService, closing the former race where a task could be queued
    after ``_assert_writable`` but before the Review TM write.
    """

    def __init__(self, *args, mutation_lock=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._mutation_lock = mutation_lock or threading.RLock()
        self._pending = _ReviewJournal(self.config.tm.database, self.workspace, self._log().path)
        with self._mutation_lock, self._write_scope(startup=True):
            pass

    @contextmanager
    def _write_scope(self, *, startup=False):
        # A live writer can finish between the startup probe and acquisition.
        # Re-read under the lock and keep it through ledger save and cleanup.
        with ExitStack() as stack:
            try:
                if not startup or self._pending.needs_recovery():
                    stack.enter_context(self._pending.exclusive())
                    pending = self._pending.read()
                    if pending is not None:
                        self._recover(pending)
            except Exception as exc:
                raise ReviewConflict(f"Review 无法获取写入锁或恢复上次操作，请人工核对：{exc}") from exc
            yield

    def _recover(self, pending):
        items = pending["events"]
        run = validate_run_id(items[0]["run_id"])
        mode = pending["mode"]
        # Recompute paths locally. Never synthesize a replacement ID or timestamp
        # for damaged evidence: it could make a published decision look missing.
        if not self._ledger_path(run).resolve().is_relative_to((self.workspace / "runs").resolve()):
            raise ValueError("invalid pending ledger path")
        ids = set()
        for item in items:
            key = item["decision_id"]
            if not key or key in ids or not item["decided_at"] or item["run_id"] != run:
                raise ValueError("invalid pending review identity")
            datetime.fromisoformat(item["decided_at"])
            ids.add(key)
            if mode == "mark":
                if item["action"] not in _MARK_ACTIONS or item["before"] or item["after"]:
                    raise ValueError("invalid mark images")
            elif not item["targets"] or set(item["targets"]) != item["before"].keys() or (
                item["before"].keys() != item["after"].keys()
            ):
                raise ValueError("invalid TM images")
        events = [ReviewDecisionEvent.from_payload(item) for item in items]
        saved = _reconcile(self.config.tm.database, self._log(), events, pending["history"])
        if saved:
            _project_ledger(self, run, saved, mode)
        self._pending.clear(mode)

    @property
    def mutation_lock(self):
        return self._mutation_lock

    def _log(self) -> ReviewDecisionLog:
        base = super()._log()
        return SnapshottingReviewDecisionLog(base.path, self.config.tm.database)

    _capture_after = True

    @staticmethod
    def _group_signature(group):
        return (
            str(group.get("group_id") or ""),
            frozenset(
                str(member.get("stable_identity") or "")
                for member in group.get("members") or ()
                if member.get("stable_identity")
            ),
        )

    def _intentional_variant_signatures(self):
        """A new coordinate invalidates an acknowledgement, a new run ID does not."""
        return {
            (
                str(event.details.get("group_id") or ""),
                frozenset(str(target) for target in event.targets if target),
            )
            for event in self._log().read_all()
            if event.action == "intentional_variant"
            and event.details.get("group_id")
            and event.targets
        }

    def session(self, run_id: str):
        """Keep counters aligned with unresolved Review work, not raw QA evidence."""
        return super().session(run_id)

    def _visible_groups(self, groups):
        acknowledged = self._intentional_variant_signatures()
        visible = groups
        if acknowledged:
            visible = [g for g in groups if self._group_signature(g) not in acknowledged]
        return visible, {
            "same_source_diagnostic_groups": len(groups),
            "intentional_variant_groups": len(groups) - len(visible),
        }

    def groups(self, run_id: str, **kwargs):
        """Filter one sorted snapshot before paging, then overlay TM on the page."""
        limit = max(1, min(int(kwargs.get("limit", 100)), 500))
        offset = max(0, int(kwargs.get("offset", 0)))
        rows = self._group_rows(run_id, kwargs.get("has_majority"), str(kwargs.get("query", "")))
        visible, counts = self._visible_groups(rows)
        window = visible[offset : offset + limit]
        identities = [
            m["stable_identity"]
            for group in window
            for m in group["members"]
            if m.get("stable_identity")
        ]
        if identities:
            with SQLiteTranslationMemory(self.config.tm.database, read_only=True) as tm:
                current = tm.rows_for(identities)
            # _group_rows copies each group. Replace its members without mutating the index.
            for group in window:
                group["members"] = [
                    self._current_member(member, current.get(member.get("stable_identity")))
                    for member in group["members"]
                ]
        return {
            "available": True,
            "total": len(visible),
            "offset": offset,
            "intentional_variant_hidden": counts["intentional_variant_groups"],
            "groups": window,
        }

    @staticmethod
    def _current_member(member, row):
        source = member if row is None else row
        return {
            **member,
            "current_translation": str(source.get("translation") or ""),
            "current_from_tm": row is not None,
            "current_origin": str(row.get("origin") or "") if row else "",
            "current_review_state": str(row.get("review_state") or "") if row else "",
            "current_is_formal": bool(row and row.get("is_formal")),
            "current_human_authored": bool(row and row.get("human_authored")),
        }

    def commit(self, run_id: str, edits: Mapping[str, str], **kwargs):
        """Keep preflight, TM updates, journal append and conflict recovery serialized."""
        with self._mutation_lock, self._write_scope():
            if kwargs.get("action") == "unify":
                # Keep the original conflict precedence; the store rechecks after locking.
                with SQLiteTranslationMemory(self.config.tm.database) as tm:
                    self._guard_unify(edits, tm.rows_for(list(edits)))
            return super().commit(run_id, edits, **kwargs)

    @staticmethod
    def _guard_unify(edits, before):
        """One conflicting local human finalization vetoes the entire operation."""
        divergent = [
            identity
            for identity, translation in edits.items()
            if (row := before.get(identity)) is not None
            and row.get("origin") == "human"
            and row.get("review_state") == "reviewed"
            and bool(row.get("is_formal"))
            and row.get("translation") != translation
        ]
        if divergent:
            labels = []
            for identity in divergent[:10]:
                row = before[identity]
                path = str(row.get("relative_path") or "")
                key = str(row.get("logical_key") or identity)
                labels.append(f"{path}:{key}" if path else key)
            more = "" if len(divergent) <= 10 else f" 等 {len(divergent)} 条"
            raise ReviewConflict(
                "同源统一会覆盖已有且译文不同的人工定稿；已拒绝整个操作。"
                "请逐条确认或保留该语境译法："
                + ", ".join(labels)
                + more
            )

    def unify_majorities(self, run_id: str, **kwargs):
        with self._mutation_lock:
            return super().unify_majorities(run_id, **kwargs)

    def exclude_glossary_scope(self, run_id: str, cluster_id: str, path_glob: str, **kwargs):
        with self._mutation_lock, self._write_scope():
            return super().exclude_glossary_scope(run_id, cluster_id, path_glob, **kwargs)

    def mark(self, run_id: str, items: Sequence[Mapping[str, object]], **kwargs):
        """Reuse the existing decisions endpoint for whole-group acknowledgements."""
        with self._mutation_lock, self._write_scope():
            actions = {str(item.get("action", "")) for item in items}
            if "intentional_variant" not in actions:
                return super().mark(run_id, items, **kwargs)
            if actions != {"intentional_variant"}:
                raise ValueError(
                    "intentional_variant decisions cannot be mixed with draft/skip/defer"
                )
            if len(items) > MAX_DECISION_ITEMS:
                raise ValueError(f"at most {MAX_DECISION_ITEMS} items per request")

            index = self.index(run_id)
            actor = self._actor()
            # Preserve custom group filters. Batch the stock first-match lookup only.
            lookup = index.group_for
            if type(index) is ReviewIndex and len(items) > 1:
                groups = {}
                for group in index.same_source_groups:
                    key = group.get("group_id")
                    if isinstance(key, str):
                        groups.setdefault(key, group)
                lookup = groups.get
            events = []
            for item in items:
                group_id = str(item.get("target_id", ""))
                reason = str(item.get("reason", "")).strip()
                if not reason:
                    raise ValueError("intentional_variant requires a non-empty reason")
                group = lookup(group_id)
                if group is None:
                    raise ValueError(f"unknown same-source group: {group_id}")
                # Never accept the client’s target membership.
                members = (str(m["stable_identity"]) for m in group.get("members") or ())
                events.append(ReviewDecisionEvent(
                    action="intentional_variant",
                    run_id=run_id,
                    targets=tuple(sorted(members)),
                    reason=reason,
                    details={"group_id": group_id},
                    actor=actor,
                ))
            revision = self._log().append(
                events,
                expected_revision=kwargs.get("expected_log_revision"),
            )
            return {
                "log_revision": revision,
                "counters": self.ledger(run_id).counters(),
                "intentional_variant_groups": len(events),
            }

    def revert(
        self,
        run_id: str,
        decision_ids: Sequence[str],
        *,
        expected_log_revision: Optional[str] = None,
    ):
        """Keep direct production callers on the same stale-safe recovery path."""
        from .review_recovery import safe_revert

        return safe_revert(
            self,
            run_id,
            decision_ids,
            reason="撤销",
            expected_log_revision=expected_log_revision,
        )
