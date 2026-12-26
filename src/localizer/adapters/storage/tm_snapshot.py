"""Read a consistent private SQLite image without opening the user's DB with SQLite."""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory

from localizer.adapters.storage._tm_freeze import SnapshotError, freeze
from localizer.adapters.storage._tm_schema import SCHEMA_VERSION, _SCHEMA
from localizer.domain.tm_audit import AuditReport


def _backup(source, target):
    def progress(status, remaining, total):
        # A private, inactive copy never needs to wait for another writer.
        if status in (5, 6):  # SQLITE_BUSY and SQLITE_LOCKED on Python 3.10
            raise SnapshotError("backup_failed")

    source.backup(target, pages=256, progress=progress)


def _check_wal(copy, source):
    # Reject a truncated header/frame or a stray file before trusting the
    # recovered view. SQLite itself interprets transaction boundaries.
    wal = Path(str(copy) + "-wal")
    with wal.open("rb") as stream:
        header = stream.read(32)
    if len(header) != 32:
        raise SnapshotError("snapshot_unstable")
    magic, version, page_size = struct.unpack(">III", header[:12])
    if (magic not in (0x377F0682, 0x377F0683) or version != 3007000
            or page_size != source.execute("PRAGMA page_size").fetchone()[0]
            or (wal.stat().st_size - 32) % (24 + page_size)
            or source.execute("PRAGMA journal_mode").fetchone()[0] != "wal"):
        raise SnapshotError("snapshot_unstable")


@contextmanager
def audit_snapshot(path: Path, report: AuditReport):
    """Exercise SQLite recovery/backup on private files, then discard all copies."""
    with TemporaryDirectory(prefix="localizer-audit-") as temp, closing(
        sqlite3.connect(Path(temp) / "verified.db")
    ) as db:
        copy = Path(temp) / "snapshot.db"
        wal = freeze(path, copy)
        report.storage["wal_present"] = wal
        with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True, timeout=0)) as source:
            source.execute("PRAGMA query_only = ON")
            source.execute("PRAGMA trusted_schema = OFF")
            if wal:
                _check_wal(copy, source)
            if source.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
                raise SnapshotError("store_unreadable")
            if source.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise SnapshotError("store_unreadable")
            report.storage["integrity"] = "ok"
            try:
                _backup(source, db)
            except sqlite3.Error as exc:
                raise SnapshotError("backup_failed") from exc
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise SnapshotError("backup_failed")
        report.storage["backup"] = "ok"
        db.row_factory = sqlite3.Row
        yield db


def _layout(db, table):
    # All identifiers come from the packaged schema, never from the supplied file.
    return {r[1]: (r[2].upper(), r[3], r[5]) for r in db.execute(f"PRAGMA table_info({table})")}


def _catalog(db, kind):
    return {row[0]: (row[1], " ".join(row[2].lower().split())) for row in db.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type=? AND sql IS NOT NULL", (kind,)
    )}


def inspect_schema(db, report: AuditReport) -> bool:
    """Compare v2 with the writer's actual schema, including partial-index predicates."""
    tables = _catalog(db, "table")
    if "metadata" not in tables or not {"key", "value"} <= _layout(db, "metadata").keys():
        raise SnapshotError("schema_mismatch")
    version = db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
    raw = version[0] if version else None
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 9:
        report.storage["schema_version"] = int(raw)
    if raw != str(SCHEMA_VERSION):
        raise SnapshotError("schema_unsupported")
    history = "tm_source_history" in tables
    if not history:
        # Early read-only v2 files predate additive history. Never run upgrades here.
        report.add("storage", "history_unavailable", severity="warning", action="check_schema")
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(_SCHEMA)
        for name in sorted(_catalog(reference, "table")):
            if not history and name == "tm_source_history":
                continue
            if name not in tables or not _layout(reference, name).items() <= _layout(db, name).items():
                report.add("storage", "schema_mismatch", subject={"table": name}, action="check_schema")
                return False
        actual = _catalog(db, "index")
        for name, definition in sorted(_catalog(reference, "index").items()):
            if not history and definition[0] == "tm_source_history":
                continue
            if actual.get(name) != definition:
                report.add("storage", "index_mismatch", severity="warning", action="check_schema",
                           dimension=name, evidence={"index": name, "missing": name not in actual})
    report.storage["history_available"] = history
    report.storage["status"] = "readable"
    return True
