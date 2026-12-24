from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
from hashlib import sha256
from operator import attrgetter, itemgetter
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator, Mapping, Optional, Sequence, Tuple

from localizer.adapters.storage._tm_schema import (
    SCHEMA_VERSION,
    REVIEWED as _REVIEWED,
    REVIEW_RANK as _RANK,
    _open_database,
)


# 面板落表用的固定字段组合。写死是刻意的：任何一处放松都会绕开
# `lookup` / `lookup_reviewed_source` 的其中一条，或者制造下面那个死锁。
HUMAN_REVIEW_FIELDS = {
    "origin": "human",
    "review_state": "reviewed",
    "quality_state": "passed",
    "classification": "native",
    "match_scope": "coordinate_exact",
    "is_formal": True,
    "human_authored": True,
}


class TMGuardError(RuntimeError):
    """写入被 TM 的保护规则拒绝 —— 不是 I/O 故障，重试无意义。"""


class AuthoritySwitchRefused(RuntimeError):
    """Legacy writes must be frozen and both baselines verified before cutover."""


@dataclass(frozen=True)
class HumanWriteResult:
    written: Tuple[str, ...]
    # (stable_identity, 原因)。被治理规则挡下的，不是失败而是**需要人明确决定**。
    guarded: Tuple[Tuple[str, str], ...] = ()


@dataclass(frozen=True)
class TMEntry:
    stable_identity: str
    project_id: str
    adapter_id: str
    relative_path: str
    logical_key: str
    source_text: str
    source_fingerprint: str
    translation: str
    origin: str
    review_state: str
    match_scope: str
    classification: str = "native"
    stage: Optional[int] = None
    run_id: Optional[str] = None
    model: Optional[str] = None
    prompt_hash: Optional[str] = None
    rules_revision: Optional[str] = None
    glossary_revision: Optional[str] = None
    quality_state: str = "candidate"
    is_formal: bool = False
    # 是否由人工产出。§16「机器译文不得静默覆盖人工结果」不能只靠 is_formal 判断：
    # ParaTranz stage 1（已译未审）、2（存疑）、-1（隐藏）都是人工内容但 is_formal=0。
    human_authored: bool = False


def _retirement_candidates(resources: Iterable) -> list[TMEntry]:
    """Project scanned units onto the same coordinate shape for CLI and Web retirement."""
    return [
        TMEntry(
            stable_identity=unit.stable_identity,
            project_id=unit.project_id,
            adapter_id=unit.adapter_id,
            relative_path=unit.relative_path,
            logical_key=unit.logical_key,
            source_text=unit.source_text,
            source_fingerprint=unit.source_fingerprint,
            translation=unit.translation or "",
            origin="machine",
            review_state="unreviewed",
            match_scope="coordinate",
        )
        for resource in resources
        for unit in resource.units
    ]


# Select columns by name: v1 databases added human_authored after the timestamps.
# Only the two flags need conversion between Python and SQLite.
_ENTRY_FIELDS = tuple(field.name for field in fields(TMEntry))
_VALUE_FIELDS = tuple(name for name in _ENTRY_FIELDS if name not in {"is_formal", "human_authored"})
_ENTRY_VALUES = attrgetter(*_VALUE_FIELDS)
_ROW_VALUES = itemgetter(*_VALUE_FIELDS)
_COORDINATE = {"stable_identity", "project_id", "adapter_id", "relative_path", "logical_key"}


def _marks(values: Sequence) -> str:
    return ",".join(["?"] * len(values))


def _chunks(keys: Sequence[str]) -> Iterator[Sequence[str]]:
    # Older SQLite builds cap each statement at 999 host parameters.
    for start in range(0, len(keys), 500):
        yield keys[start : start + 500]


def _assignments(*columns: str) -> str:
    return ", ".join(f"{name}=excluded.{name}" for name in columns)


_COLUMNS = ", ".join(_ENTRY_FIELDS)
_INSERT = f"""INSERT INTO tm_entries ({_COLUMNS}, created_at, updated_at)
              VALUES ({_marks(_ENTRY_FIELDS)}, ?, ?)"""
_MUTABLE = [name for name in _ENTRY_FIELDS if name not in _COORDINATE]
_ARCHIVABLE = [name for name in _ENTRY_FIELDS if name not in {"stable_identity", "source_fingerprint"}]
# Copy the prior formal row directly, including all provenance. The caller owns
# the transaction and supplies the *incoming* fingerprint to exclude same-source edits.
_ARCHIVE_SQL = f"""
    INSERT INTO tm_source_history ({_COLUMNS}, archived_at)
    SELECT {_COLUMNS}, ? FROM tm_entries
    WHERE stable_identity = ? AND is_formal = 1 AND source_fingerprint != ?
    ON CONFLICT(stable_identity, source_fingerprint) DO UPDATE SET
        {_assignments(*_ARCHIVABLE, "archived_at")}"""


def _reviewed_sql(table: str, timestamp: str, guard: str = "") -> str:
    # With the same project + fingerprint, all translations agree iff the
    # first and last values agree. Seek both ends within one SQLite statement.
    # On agreement the usual review rank, then timestamp, chooses the winner.
    source = f"""FROM {table} WHERE project_id = ?1 AND source_fingerprint = ?2
                 AND {_REVIEWED} {guard}"""
    return f"""SELECT *, (SELECT translation {source}
                          ORDER BY translation DESC LIMIT 1) AS last_translation
               {source}
               ORDER BY translation, {_RANK} DESC, {timestamp} DESC LIMIT 1"""


_CURRENT_REVIEWED = _reviewed_sql("tm_entries", "updated_at", "AND is_formal = 1")
_HISTORY_REVIEWED = _reviewed_sql("tm_source_history", "archived_at")


_LEGACY = """origin = 'legacy' AND translation != ''
             AND classification IN ('legacy_clean', 'legacy_suspect')
             AND review_state != 'quarantined'"""


class SQLiteTranslationMemory:
    BUSY_TIMEOUT_MS = 15000

    # 唯一一条带闸门的写入 SQL。`upsert`、`upsert_many`、`apply_human_review`
    # 全部走它 —— 那两条 WHERE 是全仓「机器译文永不静默覆盖人工结果」的物理
    # 执行点，任何绕过它的写入路径都等于把这条不变量拆掉。
    _UPSERT_SQL = f"""{_INSERT}
        ON CONFLICT(stable_identity) DO UPDATE SET
            {_assignments(*_MUTABLE, "updated_at")}
        WHERE (tm_entries.is_formal = 0 OR excluded.is_formal = 1)
          AND NOT (excluded.origin = 'machine' AND tm_entries.human_authored = 1)
    """
    _SHADOW_SQL = f"""{_INSERT}
        ON CONFLICT(stable_identity) DO UPDATE SET
            {_assignments("source_text", "source_fingerprint", "translation", "review_state",
                          "classification", "quality_state", "updated_at")}
        WHERE tm_entries.origin = 'legacy' AND tm_entries.is_formal = 0
    """

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = Path(path).resolve()
        self.read_only = read_only
        self.connection = _open_database(
            self.path, read_only=read_only, timeout_ms=self.BUSY_TIMEOUT_MS
        )

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "SQLiteTranslationMemory":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            yield self.connection
        except Exception:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def _store(self, connection, sql, entries, before=None, history=None):
        """Archive pre-batch formals under the caller's write transaction."""
        now = datetime.now(timezone.utc).isoformat()
        # Archive only changed formals. Old read-only schemas may lack the
        # history table, and repeated keys must all refer to the pre-batch row.
        formal = [entry for entry in entries if entry.is_formal]
        # rows_for omits empty keys, which can still exist in a legacy DB.
        if before is not None and all(entry.stable_identity for entry in formal):
            existing = {key: row["source_fingerprint"] for key, row in before.items() if row["is_formal"]}
        else:
            existing = {}
            for keys in _chunks([entry.stable_identity for entry in formal]):
                rows = connection.execute(
                    f"""SELECT stable_identity, source_fingerprint FROM tm_entries
                        WHERE is_formal = 1 AND stable_identity IN ({_marks(keys)})""",
                    keys,
                )
                existing.update(rows)
        for entry in formal:
            key = entry.stable_identity
            if key in existing and existing[key] != entry.source_fingerprint:
                if history is not None:
                    prior = self._archive_image(key, existing[key])
                connection.execute(_ARCHIVE_SQL, (now, key, entry.source_fingerprint))
                if history is not None:
                    history[key] = (prior, self._archive_image(key, existing[key]))
        connection.executemany(sql, (self._values(entry, now) for entry in entries))

    def upsert(self, entry: TMEntry) -> None:
        with self.transaction() as connection:
            self._store(connection, self._UPSERT_SQL, (entry,))

    def upsert_many(self, entries: Sequence[TMEntry]) -> Tuple[str, ...]:
        """Return unchanged, rejected coordinates in input order, including duplicates."""
        if not entries:
            return ()
        identities = [entry.stable_identity for entry in entries]
        with self.transaction() as connection:
            before = self.rows_for(identities)
            self._store(connection, self._UPSERT_SQL, entries, before)
            after = self.rows_for(identities)

        # A guarded UPSERT can silently do nothing. An identical retry is still
        # successful, and a later entry in this batch may supersede an earlier one.
        rejected = []
        for entry in entries:
            key = entry.stable_identity
            row = after.get(key)
            if row is None:
                rejected.append(key)
            elif (
                row["translation"] != entry.translation
                or row["source_fingerprint"] != entry.source_fingerprint
                or row["run_id"] != entry.run_id
            ) and row == before.get(key):
                rejected.append(key)
        return tuple(rejected)

    def rows_for(self, identities: Sequence[str]) -> dict:
        """按 stable_identity 取原始行（不转 TMEntry）—— 供前像与守卫判断。"""
        keys = [str(value) for value in identities if value]
        found = {}
        for chunk in _chunks(keys):
            rows = self.connection.execute(
                f"SELECT * FROM tm_entries WHERE stable_identity IN ({_marks(chunk)})", chunk
            )
            found.update((row["stable_identity"], dict(row)) for row in rows)
        return found

    def stale_formal_identities(self, entries: Sequence[TMEntry]) -> Tuple[str, ...]:
        """现有 formal 与本次源文不同，且没有可精确复用的历史版本。"""
        existing = self.rows_for([entry.stable_identity for entry in entries])
        return tuple(
            entry.stable_identity
            for entry in entries
            if not entry.is_formal and self._is_stale(entry, existing.get(entry.stable_identity))
        )

    def _is_stale(self, entry: TMEntry, row: Optional[dict]) -> bool:
        """A reusable sibling history avoids both translation and a blocking write."""
        return bool(
            row and row["is_formal"]
            and row["source_fingerprint"] != entry.source_fingerprint
            and self._history_row(entry.stable_identity, entry.source_fingerprint) is None
        )

    def apply_human_review(
        self,
        entries: Sequence[TMEntry],
        *,
        allow_remote_override: bool = False,
        reject_guarded: bool = False,
    ) -> HumanWriteResult:
        """Validate the human shape, protect remote/locked rows, then verify before commit.

        A human formal write could pass both SQL guards and overwrite a remote
        translation. Only explicit override permits that, even for non-formal stages.
        """
        with self._human_batch(self._UPSERT_SQL, entries, allow_remote_override, reject_guarded) as (outcome, _, _):
            return outcome

    def insert_reviewed_seed(
        self,
        entries: Sequence[TMEntry],
        *,
        confirm: Callable[[], dict],
    ) -> dict:
        """Recheck scope under the writer lock. Never replace a current TM row."""
        if not entries or len({item.stable_identity for item in entries}) != len(entries):
            raise TMGuardError("expected a non-empty set of unique seed coordinates")
        receipt = {}

        def guard(before):
            if before:
                raise TMGuardError("TM coordinates changed, inspect again")
            receipt.update(confirm())

        with self._human_batch(_INSERT, entries, False, True, guard) as (result, _, _):
            receipt["written"] = len(result.written)
            receipt["identities"] = result.written
            # The attestation and the verified rows commit or roll back together.
            self.connection.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                ("tm_onboard_" + receipt["receipt_id"], json.dumps(receipt, ensure_ascii=False)),
            )
        return receipt

    def _review_with_images(self, entries, allow_remote_override, guard, history):
        return self._human_batch(self._UPSERT_SQL, entries, allow_remote_override, False, guard, history)

    @contextmanager
    def _human_batch(self, sql, entries, allow_remote_override, reject_guarded, guard=None, history=None):
        """Keep the transaction open until the caller has staged any recovery evidence."""
        if not entries:
            yield HumanWriteResult(()), {}, {}
            return
        for entry in entries:
            self._assert_human_review_shape(entry)

        with self.transaction() as connection:
            before = self.rows_for([entry.stable_identity for entry in entries])
            if guard is not None:
                guard(before)
            guarded, writable = [], []
            for entry in entries:
                row = before.get(entry.stable_identity)
                reason = self._remote_guard_reason(row) if row else None
                if reason and not allow_remote_override:
                    guarded.append((entry.stable_identity, reason))
                else:
                    writable.append(entry)
            if guarded and reject_guarded:
                preview = ", ".join(identity for identity, _ in guarded[:5])
                raise TMGuardError(
                    f"refusing partial human write: {len(guarded)} coordinates are guarded; "
                    f"first={preview}"
                )
            keys = tuple(entry.stable_identity for entry in writable)
            if writable:
                self._store(connection, sql, writable, before, history)
            after = self.rows_for(keys)
            for entry in writable:
                mismatch = self._readback_mismatch(entry, after.get(entry.stable_identity))
                if mismatch:
                    raise TMGuardError(
                        f"human review write did not land for {entry.stable_identity}: {mismatch}"
                    )
            yield HumanWriteResult(keys, tuple(guarded)), before, after

    @staticmethod
    def _assert_human_review_shape(entry: TMEntry) -> None:
        if not entry.translation.strip():
            raise TMGuardError(
                f"refusing to write an empty human translation for "
                f"{entry.stable_identity}; use retire_human_entries() to drop the "
                f"panel's own row and let the next run re-translate it"
            )
        for field, expected in HUMAN_REVIEW_FIELDS.items():
            actual = getattr(entry, field)
            if actual != expected:
                raise TMGuardError(
                    f"human review entry {entry.stable_identity} must have "
                    f"{field}={expected!r}, got {actual!r}"
                )

    @staticmethod
    def _remote_guard_reason(row) -> Optional[str]:
        if row["origin"] == "paratranz" and row["human_authored"]:
            return "远端 ParaTranz 人工译文；§7 要求冲突自动保留远端"
        if row["review_state"] == "locked":
            return "该坐标已被锁定（stage=9）"
        return None

    @staticmethod
    def _readback_mismatch(entry: TMEntry, row) -> Optional[str]:
        if row is None:
            return "row is missing after write"
        checks = {
            "translation": entry.translation,
            "origin": entry.origin,
            "review_state": entry.review_state,
            "quality_state": entry.quality_state,
            "source_fingerprint": entry.source_fingerprint,
            "is_formal": int(entry.is_formal),
            "human_authored": int(entry.human_authored),
        }
        for field, expected in checks.items():
            if row[field] != expected:
                return f"{field}={row[field]!r} (expected {expected!r})"
        return None

    def retire_human_entries(self, identities: Sequence[str]) -> int:
        """Retire panel-authored rows and only their own exact history fallback.

        Keeping the same-source history would immediately resurrect the discarded
        translation. Never remove other source variants or remote author decisions.
        """
        keys = [str(value) for value in identities if value]
        if not keys:
            return 0
        selected = f"stable_identity IN ({_marks(keys)}) AND origin = 'human'"
        with self.transaction() as connection:
            retiring = connection.execute(
                f"SELECT stable_identity, source_fingerprint FROM tm_entries WHERE {selected}",
                keys,
            ).fetchall()
            if retiring:
                connection.executemany(
                    "DELETE FROM tm_source_history WHERE stable_identity = ? AND source_fingerprint = ?",
                    retiring,
                )
            return connection.execute(f"DELETE FROM tm_entries WHERE {selected}", keys).rowcount

    @staticmethod
    def row_revision_token(row: Mapping[str, object]) -> str:
        """Stable token for a full TM row before-image, independent of column order."""
        encoded = json.dumps(
            dict(row), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return sha256(encoded).hexdigest()

    def retire_stale_formal_entries(
        self,
        entries: Sequence[TMEntry],
        *,
        expected_identities: Optional[Sequence[str]] = None,
        expected_rows: Optional[Mapping[str, str]] = None,
    ) -> int:
        """Retire only genuinely stale formal rows, archiving exact source history.

        The same historical-exact eligibility rule as preflight is rechecked
        under BEGIN IMMEDIATE. Dashboard confirmations can additionally bind
        each approved identity to the complete preflight row before-image.
        A mismatch rolls back both the source-history archive and the deletion.
        """
        candidates: dict[str, TMEntry] = {}
        for entry in entries:
            if not entry.stable_identity or not entry.source_fingerprint:
                continue
            previous = candidates.get(entry.stable_identity)
            if (
                previous is not None
                and previous.source_fingerprint != entry.source_fingerprint
            ):
                raise TMGuardError(
                    f"conflicting source fingerprints for {entry.stable_identity}"
                )
            candidates[entry.stable_identity] = entry

        expected = None
        if expected_identities is not None:
            expected = {str(value) for value in expected_identities if value}
        if expected_rows is not None and set(expected_rows) != expected:
            raise TMGuardError("stale formal before-images do not match approved identities")

        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as connection:
            # Unlike preflight, retirement also accepts a future formal entry.
            # Only the source requested by that entry matters for eligibility.
            rows = self.rows_for(list(candidates))
            eligible = {
                key for key, entry in candidates.items() if self._is_stale(entry, rows.get(key))
            }
            if expected is not None and eligible != expected:
                raise RuntimeError(
                    "stale formal candidates changed during retirement: "
                    f"eligible {len(eligible)}/{len(expected)}; transaction rolled back"
                )

            for identity in sorted(eligible):
                row = rows[identity]
                if expected_rows is not None and (
                    self.row_revision_token(row) != expected_rows[identity]
                ):
                    raise RuntimeError(
                        f"stale formal row changed since confirmation: {identity}; "
                        "transaction rolled back; run preflight again"
                    )

                connection.execute(
                    _ARCHIVE_SQL, (now, identity, candidates[identity].source_fingerprint)
                )
                cursor = connection.execute(
                    "DELETE FROM tm_entries "
                    "WHERE stable_identity = ? AND is_formal = 1 "
                    "AND source_fingerprint = ?",
                    (identity, row["source_fingerprint"]),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        f"stale formal row changed during retirement: {identity}; "
                        "transaction rolled back"
                    )
            return len(eligible)

    def restore_rows(self, snapshots: Sequence[dict]) -> int:
        """Undo a panel write. Never replace an existing non-human row here."""
        restored = 0
        with self.transaction() as connection:
            for snapshot in snapshots:
                identity = snapshot["stable_identity"]
                current = connection.execute(
                    "SELECT origin FROM tm_entries WHERE stable_identity = ?", (identity,)
                ).fetchone()
                self._require_panel_row(identity, current)
                self._replace_snapshot(connection, identity, snapshot.get("row"))
                restored += 1
        return restored

    @staticmethod
    def _require_panel_row(identity: str, current) -> None:
        if current is not None and current["origin"] != "human":
            raise TMGuardError(
                f"refusing to revert {identity}: current row was not written "
                f"by the review panel (origin={current['origin']!r})"
            )

    def _restore_if_unchanged(
        self, snapshots: Sequence[dict], expected_rows: Mapping[str, Optional[dict]],
        *, require_human: bool = False, history=None,
    ) -> dict[str, Optional[dict]]:
        with self._restore_batch(snapshots, expected_rows, require_human=require_human, history=history) as rows:
            return rows

    def _archive_image(self, key, fingerprint):
        # Undo also preserves unusable entries, so do not filter through lookup().
        row = self.connection.execute(
            "SELECT * FROM tm_source_history WHERE stable_identity = ? AND source_fingerprint = ?",
            (key, fingerprint),
        ).fetchone()
        return dict(row) if row is not None else None

    @contextmanager
    def _restore_batch(self, snapshots, expected_rows, *, require_human=False, history=None):
        """Undo, including any overwritten source archive, in a single guarded transaction."""
        with self.transaction() as connection:
            keys = [snapshot.get("stable_identity") for snapshot in snapshots]
            valid_keys = all(isinstance(key, str) and key for key in keys)
            if not valid_keys or len(set(keys)) != len(keys) or set(keys) != set(expected_rows):
                raise TMGuardError("recovery snapshots do not match approved identities")
            current = self.rows_for(keys)
            for snapshot, key in zip(snapshots, keys):
                if require_human:
                    self._require_panel_row(key, current.get(key))
                row = snapshot.get("row")
                # A second recovery can follow a crash between rollback and ledger save.
                if current.get(key) != expected_rows[key] and not (
                    history is not None and current.get(key) == row
                ):
                    raise TMGuardError(f"recovery row changed since revert: {key}")
                if "row" not in snapshot or (
                    row is not None and (not isinstance(row, Mapping) or row.get("stable_identity") != key)
                ):
                    raise TMGuardError(f"invalid recovery snapshot for {key}")
                if history and key in history:
                    self._restore_archive(key, *history[key])
                if current.get(key) != row:
                    self._replace_snapshot(connection, key, row)
            restored = self.rows_for(keys)
            yield {key: restored.get(key) for key in keys}

    def _restore_archive(self, key, prior, written):
        fingerprint = written["source_fingerprint"]
        archived = self._archive_image(key, fingerprint)
        if archived == prior:
            return
        if archived != written:
            raise TMGuardError(f"recovery history changed since review: {key}")
        self.connection.execute(
            "DELETE FROM tm_source_history WHERE stable_identity = ? AND source_fingerprint = ?",
            (key, fingerprint),
        )
        if prior is not None:
            if prior["stable_identity"] != key or prior["source_fingerprint"] != fingerprint:
                raise TMGuardError(f"invalid recovery archive for {key}")
            self._insert_snapshot(self.connection, "tm_source_history", prior)

    @staticmethod
    def _replace_snapshot(connection: sqlite3.Connection, identity: str, row: Optional[dict]) -> None:
        connection.execute("DELETE FROM tm_entries WHERE stable_identity = ?", (identity,))
        if row is not None:
            SQLiteTranslationMemory._insert_snapshot(connection, "tm_entries", row)

    @staticmethod
    def _insert_snapshot(connection, table, row):
        # Older DBs can have a different column order after migration.
        columns = ['"' + name.replace('"', '""') + '"' for name in row]
        connection.execute(
            f"INSERT INTO {table} ({','.join(columns)}) VALUES ({_marks(columns)})",
            tuple(row.values()),
        )

    def upsert_shadow_many(self, entries: Sequence[TMEntry]) -> None:
        """Refresh legacy shadow rows without modifying native or formal entries."""
        self._write_shadow(entries)

    def replace_legacy_shadow(
        self,
        project_id: str,
        entries: Sequence[TMEntry],
        *,
        allow_post_authority: bool = False,
    ) -> None:
        """Rebuild only non-formal legacy rows, with explicit consent after cutover."""
        if self.is_authoritative() and not allow_post_authority:
            raise TMGuardError(
                "SQLite TM 已是权威源，拒绝用旧 JSON 重建 legacy 影子行 —— "
                "这会先删掉该项目全部存量影子行再按旧文件重建。"
                "确需切换后对账请显式传 allow_post_authority=True。"
            )
        if any(entry.project_id != project_id or entry.origin != "legacy" for entry in entries):
            raise ValueError("legacy shadow replacement received an entry outside its project")
        self._write_shadow(entries, replace_project=project_id)

    def _write_shadow(
        self, entries: Sequence[TMEntry], *, replace_project: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as connection:
            if replace_project is not None:
                connection.execute(
                    """DELETE FROM tm_entries
                       WHERE project_id = ? AND origin = 'legacy' AND is_formal = 0""",
                    (replace_project,),
                )
            connection.executemany(
                self._SHADOW_SQL, (self._values(entry, now) for entry in entries)
            )

    def lookup(
        self,
        stable_identity: str,
        *,
        source_fingerprint: Optional[str] = None,
        allow_shadow: bool = False,
    ) -> Optional[TMEntry]:
        row = self.connection.execute(
            "SELECT * FROM tm_entries WHERE stable_identity = ?", (stable_identity,)
        ).fetchone()
        if row is not None and (
            source_fingerprint is None or row["source_fingerprint"] == source_fingerprint
        ):
            # An exact but blocked current row always masks its older history.
            eligible = row["is_formal"] or (allow_shadow and row["classification"] == "legacy_clean")
            return self._from_row(row) if eligible and self._usable(row) else None

        if source_fingerprint is None:
            return None
        history = self._history_row(stable_identity, source_fingerprint)
        if history is None:
            return None
        return replace(self._from_row(history), match_scope="coordinate_history", is_formal=True)

    @staticmethod
    def _usable(row: sqlite3.Row) -> bool:
        return bool(
            row["translation"] and row["quality_state"] != "failed"
            and row["review_state"] not in {"suspect", "quarantined"}
        )

    def embedded_conflict(self, identity: str, fingerprint: str) -> Optional[str]:
        """An unresolved coordinate cannot recover a stale or rejected translation via a file."""
        current = self.connection.execute(
            "SELECT * FROM tm_entries WHERE stable_identity = ?", (identity,),
        ).fetchone()
        if current is not None:
            if current["source_fingerprint"] != fingerprint:
                return "stale_embedded"
            if not self._usable(current):
                return "rejected_embedded"
        if self._history_table_exists() and self.connection.execute(
            "SELECT 1 FROM tm_source_history WHERE stable_identity = ? AND source_fingerprint != ? LIMIT 1",
            (identity, fingerprint),
        ).fetchone():
            return "stale_embedded"
        return None

    def _history_table_exists(self) -> bool:
        # Old v2 read-only databases can gain the additive table from another writer.
        return self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tm_source_history'"
        ).fetchone() is not None

    def _history_row(
        self, stable_identity: str, source_fingerprint: str,
    ) -> Optional[sqlite3.Row]:
        if not self._history_table_exists():
            return None
        row = self.connection.execute(
            """SELECT * FROM tm_source_history
               WHERE stable_identity = ? AND source_fingerprint = ?""",
            (stable_identity, source_fingerprint),
        ).fetchone()
        return row if row is not None and self._usable(row) else None

    def reviewed_prompt_rows(self, project_id: str) -> Iterator[Tuple[str, str, str]]:
        """Current, approved pairs only. Archived, shadow and provisional rows never leave here."""
        rows = self.connection.execute(
            f"""SELECT stable_identity, source_fingerprint, translation FROM tm_entries
                WHERE project_id = ? AND is_formal = 1 AND {_REVIEWED}
                  AND classification IN ('native', 'legacy_clean')""",
            (project_id,),
        )
        for row in rows:
            yield row["stable_identity"], row["source_fingerprint"], row["translation"]

    def lookup_reviewed_source(
        self, project_id: str, source_fingerprint: str
    ) -> Optional[TMEntry]:
        return self.reviewed_source_status(project_id, source_fingerprint)[0]

    def reviewed_source_status(
        self, project_id: str, source_fingerprint: str
    ) -> Tuple[Optional[TMEntry], bool]:
        """Distinguish no match from conflicting approvals using the same indexed reads."""
        key = project_id, source_fingerprint
        current = self.connection.execute(_CURRENT_REVIEWED, key).fetchone()
        if current is not None and current["translation"] != current["last_translation"]:
            return None, True
        if self._history_table_exists():
            history = self.connection.execute(_HISTORY_REVIEWED, key).fetchone()
            if history is not None:
                # Current rows outrank even locked history, but every eligible
                # translation in both tables must still agree.
                current = current or history
                if not (current["translation"] == history["translation"] == history["last_translation"]):
                    return None, True
        return (self._from_row(current) if current is not None else None), False

    def lookup_legacy_coordinate(
        self,
        *,
        project_id: str,
        adapter_id: str,
        relative_path: str,
        logical_keys: Sequence[str],
        source_fingerprint: str,
    ) -> Tuple[TMEntry, ...]:
        """Return legacy rows compatible with the v5/v6 file-coordinate lookup.

        A source-level conflict makes a legacy row unsafe for global reuse, but it
        does not invalidate the original file/key coordinate.  The application
        layer still re-runs placeholder and target-language QA before accepting a
        returned row.
        """
        normalized_path = relative_path.replace("\\", "/")
        paths = tuple(dict.fromkeys((normalized_path, PurePosixPath(normalized_path).name)))
        keys = tuple(dict.fromkeys(str(value) for value in logical_keys if str(value)))
        if not keys:
            return ()
        rows = self.connection.execute(
            f"""SELECT * FROM tm_entries WHERE project_id = ? AND adapter_id = ?
                  AND relative_path IN ({_marks(paths)})
                  AND logical_key IN ({_marks(keys)})
                  AND source_fingerprint = ? AND {_LEGACY}""",
            (project_id, adapter_id, *paths, *keys, source_fingerprint),
        )
        path_rank = {value: index for index, value in enumerate(paths)}
        key_rank = {value: index for index, value in enumerate(keys)}
        ordered = sorted(
            rows,
            key=lambda row: (
                path_rank.get(row["relative_path"], len(paths)),
                key_rank.get(row["logical_key"], len(keys)),
                row["updated_at"],
            ),
        )
        return tuple(map(self._from_row, ordered))

    def entries_for_project(self, project_id: str) -> Tuple[TMEntry, ...]:
        """Stable coordinate order for reproducible exports."""
        rows = self.connection.execute(
            """SELECT * FROM tm_entries WHERE project_id = ?
               ORDER BY relative_path, logical_key, adapter_id""",
            (project_id,),
        )
        return tuple(map(self._from_row, rows))

    def legacy_source_candidates(self, project_id: str) -> Tuple[TMEntry, ...]:
        """Return per-coordinate-valid legacy candidates for convergence analysis."""
        rows = self.connection.execute(
            f"SELECT * FROM tm_entries WHERE project_id = ? AND {_LEGACY}", (project_id,)
        )
        return tuple(map(self._from_row, rows))

    def promote_run(self, run_id: str, stable_identities: Iterable[str]) -> int:
        identities = tuple(dict.fromkeys(stable_identities))
        if not identities:
            return 0
        self.validate_promotable_run(run_id, identities)
        with self.transaction() as connection:
            cursor = connection.execute(
                f"""UPDATE tm_entries SET is_formal = 1, updated_at = ?
                    WHERE run_id = ? AND stable_identity IN ({_marks(identities)})""",
                (datetime.now(timezone.utc).isoformat(), run_id, *identities),
            )
        return cursor.rowcount

    def validate_promotable_run(
        self, run_id: str, stable_identities: Iterable[str]
    ) -> None:
        identities = tuple(dict.fromkeys(stable_identities))
        if not identities:
            return
        rows = self.connection.execute(
            f"""SELECT stable_identity, quality_state FROM tm_entries
                WHERE run_id = ? AND stable_identity IN ({_marks(identities)})""",
            (run_id, *identities),
        ).fetchall()
        found = {row["stable_identity"] for row in rows}
        if set(identities) - found:
            raise ValueError("cannot promote entries absent from the requested run")
        if any(row["quality_state"] != "passed" for row in rows):
            raise ValueError("cannot promote entries that did not pass the quality gate")

    def record_sync(self, source_path: Path, source_hash: str, imported_count: int) -> None:
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO legacy_sync(source_path, source_hash, imported_count, synced_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(source_path) DO UPDATE SET
                     source_hash=excluded.source_hash,
                     imported_count=excluded.imported_count,
                     synced_at=excluded.synced_at""",
                (
                    str(Path(source_path).resolve()),
                    source_hash,
                    imported_count,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def last_sync_hash(self, source_path: Path) -> Optional[str]:
        row = self.connection.execute(
            "SELECT source_hash FROM legacy_sync WHERE source_path = ?",
            (str(Path(source_path).resolve()),),
        ).fetchone()
        return row[0] if row else None

    def set_authority(self, enabled: bool) -> None:
        """Only reaffirm an existing shadow. Reversing a cutover would erase audit evidence."""
        if enabled:
            raise ValueError(
                "enabling TM authority requires switch_authority with behavior and data baselines"
            )
        if self.is_authoritative():
            raise AuthoritySwitchRefused(
                "SQLite TM 已经是权威源，不能用 set_authority(False) 退回 —— "
                "那会解除单向棘轮并让下一次切换覆盖当初的基线证据哈希。"
                "需要回滚请用 tm-export-legacy 导出旧 JSON 后重建库。"
            )
        self._write_metadata({"authoritative": "false"})

    def _write_metadata(self, values: Mapping[str, str]) -> None:
        with self.transaction() as connection:
            connection.executemany(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", values.items()
            )

    def switch_authority(
        self,
        behavior_baseline: Path,
        data_baseline: Path,
        *,
        legacy_source: Path,
        project_id: str,
        expected_legacy_rows: Optional[int] = None,
    ) -> dict:
        """One-way cutover requires two baselines and a frozen, reconciled legacy import."""
        if self.is_authoritative():
            raise AuthoritySwitchRefused(
                "SQLite TM 已经是权威源；重复切换会覆盖已记录的基线证据哈希。"
            )
        evidence = {
            "behavior_baseline_sha256": self._baseline_digest(
                behavior_baseline, "behavior_baseline", project_id
            ),
            "data_baseline_sha256": self._baseline_digest(data_baseline, "data_baseline", project_id),
            **self._verify_legacy_sync(legacy_source, project_id, expected_legacy_rows),
            "switched_at": datetime.now(timezone.utc).isoformat(),
        }
        self._write_metadata({**evidence, "authoritative": "true"})
        return evidence

    def _verify_legacy_sync(
        self, legacy_source: Path, project_id: str, expected_legacy_rows: Optional[int],
    ) -> dict:
        rows = self.connection.execute(
            "SELECT source_path, source_hash, imported_count FROM legacy_sync"
        ).fetchall()
        if not rows:
            raise AuthoritySwitchRefused(
                "没有任何影子同步记录：切换前必须先完成旧 TM 到影子 SQLite 的最终同步。"
            )
        target = str(Path(legacy_source).resolve())
        row = next((r for r in rows if r["source_path"] == target), None)
        if row is None:
            known = ", ".join(sorted(r["source_path"] for r in rows))
            raise AuthoritySwitchRefused(
                f"{target} 从未同步进影子库；已同步的源是：{known}"
            )
        current = sha256(Path(legacy_source).read_bytes()).hexdigest()
        if current != row["source_hash"]:
            raise AuthoritySwitchRefused(
                f"{target} 在最后一次影子同步之后又被写过"
                f"（记录 {row['source_hash'][:12]}，当前 {current[:12]}）。"
                f"必须冻结旧入口写入并重新同步后才能切换。"
            )
        # Reconcile the exact count for this project, even when explicitly set to zero.
        legacy_rows = self.connection.execute(
            """SELECT COUNT(*) FROM tm_entries
               WHERE project_id = ? AND classification LIKE 'legacy%'""",
            (project_id,),
        ).fetchone()[0]
        declared = sum(int(row["imported_count"] or 0) for row in rows)
        if declared <= 0:
            raise AuthoritySwitchRefused(
                "数量核对失败：同步记录声明导入 0 条。一条存量都没导入就把 SQLite "
                "切成权威源，等于用一个空库替换掉旧 TM。"
            )
        target = declared if expected_legacy_rows is None else int(expected_legacy_rows)
        if legacy_rows != target:
            raise AuthoritySwitchRefused(
                f"数量核对失败：期望 {target} 条存量行，实际 {legacy_rows} 条"
                f"（同步记录声明共导入 {declared} 条，来自 {len(rows)} 个源）。"
                f" 两种常见成因：(1) 存量行真的丢了；(2) 多个源逐个同步时，"
                f"`replace_legacy_shadow` 每次都会先删掉该项目全部影子行，"
                f"于是 imported_count 的累加值大于库里实际剩下的。"
                f" 核对清楚之后用 expected_legacy_rows 显式声明你认可的数量。"
            )

        return {
            "legacy_sync_sources": str(len(rows)),
            "legacy_rows_at_switch": str(legacy_rows),
            "legacy_rows_declared": str(declared),
            "legacy_rows_reconciled_against": str(target),
        }

    @staticmethod
    def _baseline_digest(path: Path, kind: str, project_id: str) -> str:
        """Bind the digest to the exact bytes validated for this project and report type."""
        target = Path(path).resolve(strict=True)
        if not target.is_file():
            raise AuthoritySwitchRefused(f"{kind} 证据必须是文件：{target}")
        raw = target.read_bytes()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuthoritySwitchRefused(
                f"{kind} 证据必须是 JSON 报告：{target}（{exc}）"
            ) from exc
        if not isinstance(payload, dict):
            raise AuthoritySwitchRefused(f"{kind} 证据的根必须是对象：{target}")
        if payload.get("kind") != kind:
            raise AuthoritySwitchRefused(
                f"{target} 的 kind 是 {payload.get('kind')!r}，这里需要 {kind!r}"
            )
        if payload.get("status") != "passed":
            raise AuthoritySwitchRefused(
                f"{kind} 证据的 status 是 {payload.get('status')!r}，"
                f"只有 'passed' 才允许切换权威源：{target}"
            )
        summary = payload.get("summary")
        if not isinstance(summary, dict) or not summary:
            raise AuthoritySwitchRefused(
                f"{kind} 证据缺少非空 summary，无法审计：{target}"
            )
        declared_project = payload.get("project_id")
        if declared_project != project_id:
            raise AuthoritySwitchRefused(
                f"{target} 是项目 {declared_project!r} 的基线，本次切换的是 "
                f"{project_id!r}。基线证据必须绑定项目，否则拿错文件不会有人发现。"
            )
        recorded_at = payload.get("recorded_at")
        try:
            datetime.fromisoformat(str(recorded_at).replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise AuthoritySwitchRefused(
                f"{kind} 证据的 recorded_at 不是可解析的时间戳"
                f"（{recorded_at!r}）：{target}。没有它就无从判断这份基线有多旧。"
            ) from exc
        return sha256(raw).hexdigest()

    def is_authoritative(self) -> bool:
        row = self.connection.execute(
            "SELECT value FROM metadata WHERE key = 'authoritative'"
        ).fetchone()
        return bool(row and row[0] == "true")

    def shadow_sync_started(self) -> bool:
        """影子同步是否已经启用。旧入口的写入边界由它决定。"""
        return bool(
            self.connection.execute("SELECT 1 FROM legacy_sync LIMIT 1").fetchone()
        )

    def count_by_classification(self) -> dict:
        rows = self.connection.execute(
            "SELECT classification, COUNT(*) AS count FROM tm_entries GROUP BY classification"
        ).fetchall()
        return {row["classification"]: row["count"] for row in rows}

    @staticmethod
    def _values(entry: TMEntry, now: str) -> tuple:
        return (*_ENTRY_VALUES(entry), int(entry.is_formal), int(entry.human_authored), now, now)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> TMEntry:
        return TMEntry(
            *_ROW_VALUES(row),
            is_formal=bool(row["is_formal"]),
            human_authored=bool(row["human_authored"]),
        )
