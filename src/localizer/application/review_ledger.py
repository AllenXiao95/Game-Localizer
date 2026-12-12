"""Rebuildable review state. Only server-confirmed writes are marked committed."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional
from pathlib import Path

from localizer.application.review_log import ReviewDecisionLog, _RECOVERABLE_ACTIONS
from localizer.infrastructure.atomic_io import AtomicIO

SCHEMA_VERSION = 1

_ACTION_STATE = {
    "draft": "draft", "revert": "reverted", "retire": "pending", "skip": "skipped", "defer": "deferred",
    **dict.fromkeys(_RECOVERABLE_ACTIONS, "committed"),
}
STATES = ("pending", "skipped", "deferred", "draft", "committed", "reverted")


@dataclass
class ReviewLedger:
    path: Path
    items: Dict[str, Dict[str, Any]]
    cursor: Optional[str] = None

    @classmethod
    def load(cls, path: Path) -> "ReviewLedger":
        target = Path(path)
        if not target.is_file():
            return cls(target, {})
        import json

        payload = json.loads(AtomicIO.read_text(target))
        if not isinstance(payload, Mapping):
            raise ValueError(f"review ledger root must be an object: {target}")
        version = payload.get("schema_version")
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"review ledger {target}: unsupported schema_version {version!r}"
            )
        return cls(target, dict(payload.get("items") or {}), payload.get("cursor"))

    def save(self) -> Path:
        return AtomicIO.write_json(
            self.path,
            {
                "schema_version": SCHEMA_VERSION,
                "cursor": self.cursor,
                "items": self.items,
                "counters": self.counters(),
            },
        )

    def mark(
        self,
        target_id: str,
        state: str,
        *,
        decision_id: Optional[str] = None,
        translation: Optional[str] = None,
        note: str = "",
    ) -> None:
        if state not in STATES:
            raise ValueError(f"unknown ledger state: {state}")
        item = self.items.setdefault(target_id, {})
        item["state"] = state
        if decision_id is not None:
            item["decision_id"] = decision_id
        if translation is not None:
            item["translation"] = translation
        if note:
            item["note"] = note

    def state_of(self, target_id: str) -> str:
        return (self.items.get(target_id) or {}).get("state", "pending")

    def counters(self) -> Dict[str, int]:
        counts = {state: 0 for state in STATES}
        for item in self.items.values():
            state = item.get("state", "pending")
            counts[state] = counts.get(state, 0) + 1
        return counts

    def drafts(self) -> List[str]:
        return sorted(
            key for key, item in self.items.items() if item.get("state") == "draft"
        )

    @classmethod
    def rebuild_from_log(cls, path: Path, log: ReviewDecisionLog) -> "ReviewLedger":
        """从 append-only 日志重建。日志是权威，ledger 随时可以扔掉重来。"""
        ledger = cls(Path(path), {})
        for event in log.read_all():
            state = _ACTION_STATE.get(event.action)
            if state is None:
                continue
            # A mark without translation keeps the previous draft or committed text.
            text = event.translation if state in {"draft", "committed"} else None
            for target in event.targets:
                ledger.mark(target, state, decision_id=event.decision_id, translation=text)
        return ledger
