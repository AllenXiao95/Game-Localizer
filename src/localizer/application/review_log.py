"""The append-only Review log is authoritative. Replay monthly shards in write order."""
from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
_RECOVERABLE_ACTIONS = {"commit", "unify", "accept_debt"}
_TM_MUTATION_ACTIONS = _RECOVERABLE_ACTIONS | {"retire", "revert"}
# An intentional variant acknowledges the group in the log without writing TM.
ACTIONS = _TM_MUTATION_ACTIONS | {"draft", "glossary", "skip", "defer", "intentional_variant"}
EMPTY_REVISION = "0:0000000000000000"


class LogRevisionMismatch(RuntimeError):
    """乐观并发失败：日志在你读取之后被别人追加过。"""


@dataclass(frozen=True)
class ReviewDecisionEvent:
    action: str
    run_id: str
    # 这次决策覆盖的坐标。unify 会有多个。
    targets: Tuple[str, ...] = ()
    translation: Optional[str] = None
    reason: str = ""
    # 完整前像：{stable_identity: 行的全部列 或 None（当时不存在）}。
    # 只存「改了什么」是不够的 —— 撤销要能把行还原成一模一样。
    before: Mapping[str, Optional[Mapping[str, Any]]] = field(default_factory=dict)
    # Older v1 events lack the after-image and rely on ReviewIndex or a matching before-image.
    after: Mapping[str, Optional[Mapping[str, Any]]] = field(default_factory=dict)
    details: Mapping[str, Any] = field(default_factory=dict)
    actor: Mapping[str, str] = field(default_factory=dict)
    decision_id: str = ""
    decided_at: str = ""

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(f"unknown review action: {self.action}")
        if not self.decision_id:
            object.__setattr__(self, "decision_id", uuid.uuid4().hex)
        if not self.decided_at:
            # 微秒精度：秒级会让同一秒内的多次决策在排序上不可区分，
            # 而批量操作里同秒几十次是常态。
            object.__setattr__(
                self, "decided_at", datetime.now(timezone.utc).isoformat()
            )

    def _payload(self):
        return {"schema_version": SCHEMA_VERSION, **vars(self)}

    def to_line(self) -> str:
        # JSON already encodes tuples as arrays, including targets.
        return json.dumps(self._payload(), ensure_ascii=False, sort_keys=True, default=asdict)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ReviewDecisionEvent":
        data = dict(payload)
        version = data.pop("schema_version", None)
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"unsupported review decision schema_version {version!r}; "
                f"supported: {SCHEMA_VERSION}"
            )
        data["targets"] = tuple(data.get("targets") or ())
        return cls(**data)


def _check_revision(current: str, expected: Optional[str]) -> None:
    if expected is not None and expected != current:
        raise LogRevisionMismatch(
            f"review log changed since you read it (expected {expected}, now {current}); reload and retry"
        )


class ReviewDecisionLog:
    """A base name like decisions.jsonl selects decisions-YYYYMM.jsonl shards."""

    _LOCK = threading.RLock()

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.directory = self.path.parent
        self.stem = self.path.stem
        self.suffix = self.path.suffix or ".jsonl"

    def shards(self) -> List[Path]:
        if not self.directory.is_dir():
            return []
        pattern = f"{self.stem}-*{self.suffix}"
        return sorted(self.directory.glob(pattern))

    def _shard_for(self, when: str) -> Path:
        month = when[:7].replace("-", "")
        return self.directory / f"{self.stem}-{month}{self.suffix}"

    def _visible_ids(self, events: Sequence[ReviewDecisionEvent]) -> set[str]:
        """On append failure, read each affected shard once. Do not hide read errors."""
        expected = {event.decision_id: event for event in events}
        found = set()
        with self._LOCK:
            for path in {self._shard_for(event.decided_at) for event in events}:
                try:
                    with path.open(encoding="utf-8") as stream:
                        for line in stream:
                            if not line.strip():
                                continue
                            item = json.loads(line)
                            key = item["decision_id"]
                            if key in expected:
                                if key in found or item != json.loads(expected[key].to_line()):
                                    raise ValueError(f"ambiguous review decision: {key}")
                                found.add(key)
                except FileNotFoundError:
                    pass
        return found

    def revision(self) -> str:
        """Count nonblank lines and hash the exact last line, retaining CR in CRLF files."""
        total = 0
        last = b""
        for shard in self.shards():
            # Commit the count only for a fully readable shard.
            count = 0
            try:
                with shard.open("rb") as stream:
                    for line in stream:
                        if line.strip():
                            count += 1
                            tail = line
            except OSError:
                continue
            if count:
                total += count
                last = tail.removesuffix(b"\n")
        return f"{total}:{sha256(last).hexdigest()[:16]}" if total else EMPTY_REVISION

    def read_all(self) -> List[ReviewDecisionEvent]:
        """Preserve append order, including ties in decided_at, for deterministic replay."""
        events: List[ReviewDecisionEvent] = []
        for shard in self.shards():
            try:
                text = shard.read_text(encoding="utf-8")
            except OSError:
                continue
            # U+0085, U+2028 and U+2029 are valid inside a translated string.
            for line in text.split("\n"):
                if not line.strip():
                    continue
                events.append(ReviewDecisionEvent.from_payload(json.loads(line)))
        return events

    def append(
        self,
        events: Sequence[ReviewDecisionEvent],
        *,
        expected_revision: Optional[str] = None,
    ) -> str:
        """Check the whole batch under the writer lock, then append and fsync each shard."""
        if not events:
            return self.revision()
        with self._LOCK:
            if expected_revision is not None:
                _check_revision(self.revision(), expected_revision)
            self.directory.mkdir(parents=True, exist_ok=True)
            by_shard: Dict[Path, List[str]] = {}
            for event in events:
                by_shard.setdefault(self._shard_for(event.decided_at), []).append(
                    event.to_line()
                )
            for shard, lines in by_shard.items():
                with open(shard, "a+b") as handle:
                    # A crash can leave a whole JSON object missing just the final LF.
                    if handle.tell():
                        handle.seek(-1, os.SEEK_END)
                        if handle.read(1) != b"\n":
                            handle.write(b"\n")
                    handle.write(("\n".join(lines) + "\n").encode("utf-8"))
                    handle.flush()
                    os.fsync(handle.fileno())
            return self.revision()
