"""Transaction, migration and exact source-history boundaries of SQLite TM."""
import sqlite3
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from localizer.adapters.storage.sqlite_tm import (
    HUMAN_REVIEW_FIELDS, SQLiteTranslationMemory, TMGuardError,
)
from tests.test_m3_storage_and_migration import tm_entry


class StorageBoundaries(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "memory.sqlite"
        self.tm = SQLiteTranslationMemory(self.path)
        self.addCleanup(self.tm.close)
        self.base = tm_entry("one", quality_state="passed", is_formal=True, run_id="old")

    def test_old_reader_observes_history_created_after_open(self):
        self.tm.upsert(self.base)
        self.tm.connection.execute("DROP TABLE tm_source_history")
        with SQLiteTranslationMemory(self.path, read_only=True) as reader:
            self.assertIsNone(reader.lookup("one", source_fingerprint="new"))
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                reader.upsert(self.base)
            with SQLiteTranslationMemory(self.path) as writer:
                writer.upsert(replace(self.base, source_fingerprint="new"))
            hit = reader.lookup("one", source_fingerprint=self.base.source_fingerprint)
            self.assertEqual(replace(self.base, match_scope="coordinate_history"), hit)

    def test_reopening_interrupted_v1_migration(self):
        # The column already exists, but the backfill and version update did not finish.
        for stage in (-1, 0, 1, 2, 9):
            self.tm.upsert(tm_entry(str(stage), origin="paratranz", stage=stage))
        with self.tm.transaction() as conn:
            conn.execute("UPDATE metadata SET value='1' WHERE key='schema_version'")
        with self.assertRaisesRegex(RuntimeError, "read-only TM schema version 1"):
            SQLiteTranslationMemory(self.path, read_only=True)
        for read_only in (False, True):
            with SQLiteTranslationMemory(self.path, read_only=read_only) as db:
                for row in db.entries_for_project("wot"):
                    self.assertEqual(row.stage != 0, row.human_authored)

    def test_nested_write_rejects_and_rolls_back_outer_transaction(self):
        self.tm.upsert(self.base)
        with self.assertRaises(sqlite3.OperationalError):
            with self.tm.transaction() as conn:
                conn.execute("DELETE FROM tm_entries")
                self.tm.upsert(self.base)
        self.assertFalse(self.tm.connection.in_transaction)
        self.assertEqual(self.base, self.tm.lookup("one"))

    def test_repeated_coordinates_archive_only_prebatch_formals(self):
        self.tm.upsert(self.base)
        revisions = [replace(self.base, source_fingerprint=str(i)) for i in range(502)]
        self.assertEqual((), self.tm.upsert_many(revisions))
        self.assertEqual(revisions[-1], self.tm.lookup("one"))
        self.assertIsNone(self.tm.lookup("one", source_fingerprint="0"))
        self.assertEqual(
            replace(self.base, match_scope="coordinate_history"),
            self.tm.lookup("one", source_fingerprint=self.base.source_fingerprint),
        )

    def test_late_write_failure_rolls_back_archive_and_current_rows(self):
        self.tm.upsert(self.base)
        self.tm.connection.execute("""
            CREATE TRIGGER fail_last BEFORE INSERT ON tm_entries
            WHEN NEW.stable_identity = 'last' BEGIN SELECT RAISE(ABORT, 'late'); END
        """)
        new = replace(self.base, source_fingerprint="new", **HUMAN_REVIEW_FIELDS)
        for write in (self.tm.upsert_many, self.tm.apply_human_review):
            with self.subTest(write=write), self.assertRaisesRegex(sqlite3.IntegrityError, "late"):
                write([new, replace(new, stable_identity="last")])
            self.assertEqual(self.base, self.tm.lookup("one"))
            self.assertIsNone(self.tm.connection.execute("SELECT 1 FROM tm_source_history").fetchone())

    def test_compensation_requires_complete_current_images_including_absence(self):
        self.tm.upsert(self.base)
        before = self.tm.rows_for(["one"])["one"]
        human = replace(self.base, **HUMAN_REVIEW_FIELDS)
        self.tm.apply_human_review([human, replace(human, stable_identity="two")])
        written = self.tm.rows_for(["one", "two"])
        restore = [{"stable_identity": key, "row": row} for key, row in written.items()]
        self.tm.restore_rows([{"stable_identity": "one", "row": before}, {"stable_identity": "two"}])
        with self.assertRaises(TMGuardError) as public:
            self.tm.restore_rows(restore)
        with self.assertRaises(TMGuardError) as guarded:
            self.tm._restore_if_unchanged(restore, {"one": before, "two": None}, require_human=True)
        self.assertEqual(str(public.exception), str(guarded.exception))
        for expected in (
            {"one": before},
            {"one": before, "two": written["two"]},
            {"one": dict(before, updated_at="changed"), "two": None},
            {"one": None, "two": None},
        ):
            with self.subTest(expected=expected), self.assertRaises(TMGuardError):
                self.tm._restore_if_unchanged(restore, expected)
            self.assertEqual({"one": before}, self.tm.rows_for(["one", "two"]))
        self.assertEqual(written, self.tm._restore_if_unchanged(restore, {"one": before, "two": None}))
        self.assertEqual(written, self.tm.rows_for(["one", "two"]))

    def test_legacy_empty_identity_retains_its_formal_history(self):
        # rows_for deliberately omits an empty key, but pre-existing databases
        # may still hold it and the history archive must not drop that version.
        old = replace(self.base, stable_identity="", source_fingerprint="A")
        self.tm.upsert(old)
        self.assertEqual(("",), self.tm.upsert_many([replace(old, source_fingerprint="B")]))
        archived = self.tm.lookup("", source_fingerprint="A")
        self.assertEqual(replace(old, match_scope="coordinate_history"), archived)
