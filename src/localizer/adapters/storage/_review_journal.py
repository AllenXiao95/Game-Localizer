"""Durable evidence for the gap between a TM transaction and an external audit log."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

from localizer.infrastructure.atomic_io import AtomicIO


class _ReviewJournal:
    """Store one unfinished batch per workspace and log, with a process-lifetime lock."""

    def __init__(self, database, workspace, log):
        self.database = Path(database).resolve()
        workspace, log = workspace.resolve(), log.resolve()
        scope = b"\0".join(os.fsencode(os.path.normcase(p)) for p in (workspace, log))
        self.key = "pending_review_" + sha256(scope).hexdigest()
        self.lock = log.with_name(log.name + ".lock")
        # Drafts, skips and deferrals must work even with no TM database.
        self.marks = workspace / (self.key + ".pending")

    def stage(self, events, mode, tm=None, history=None):
        if not events:
            return
        payload = {
            "events": [e._payload() for e in events],
            "mode": mode, "history": history or {},
        }
        if mode == "mark":
            AtomicIO.write_json(self.marks, payload)
        else:
            # Same transaction as tm_entries and tm_source_history. Never replace
            # an outstanding batch or commit the caller's transaction here.
            tm.connection.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                (self.key, json.dumps(payload, ensure_ascii=False)),
            )

    def clear(self, mode):
        if mode == "mark":
            self.marks.unlink(missing_ok=True)
        else:
            with closing(sqlite3.connect(self.database.as_uri() + "?mode=rw", uri=True, timeout=15)) as db, db:
                db.execute("DELETE FROM metadata WHERE key = ?", (self.key,))

    def read(self):
        if self.marks.is_file():
            payload = json.loads(AtomicIO.read_text(self.marks))
            if payload["mode"] != "mark":
                raise ValueError("invalid pending mark")
            return payload
        if self.database.is_file():
            # Probe without creating or migrating a TM on dashboard startup.
            with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone():
                    row = db.execute("SELECT value FROM metadata WHERE key = ?", (self.key,)).fetchone()
                    if row:
                        payload = json.loads(row[0])
                        if payload["mode"] not in {"commit", "revert"}:
                            raise ValueError("invalid pending TM write")
                        return payload
        return None

    def needs_recovery(self):
        # No writes, no schema migration, and no requirement for a valid TM
        # when opening a previously untouched project in view-only mode.
        try:
            return self.read() is not None
        except sqlite3.DatabaseError:
            if self.lock.exists():
                raise
            return False

    @contextmanager
    def exclusive(self):
        # Never unlink the lock file. Another writer may already have its handle.
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        with self.lock.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
