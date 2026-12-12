"""Source consensus must remain exact across both tables and live writers."""
from dataclasses import replace
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from tests.test_m3_storage_and_migration import tm_entry


class ReviewedIndexTests(TestCase):
    def test_consensus_matches_full_scan(self):
        rank = {"checked": 1, "reviewed": 2, "locked": 3}
        states = (*rank, "suspect")
        variants = ("一致", "不一致", "", "一致\0")
        with TemporaryDirectory() as root, SQLiteTranslationMemory(Path(root) / "tm") as tm:
            for i, (left, right, text, archived) in enumerate(product(states, states, variants, range(4))):
                with self.subTest(left=left, right=right, text=text, archived=archived):
                    current, history = [], []
                    for j, (state, value) in enumerate(((left, "一致"), (right, text))):
                        row = tm_entry(f"{i}:{j}", review_state=state, translation=value,
                                       source_fingerprint=str(i), is_formal=True, quality_state="passed")
                        tm.upsert(row)
                        retired = archived & (1 << j)
                        if retired:
                            tm.upsert(replace(row, source_fingerprint="other"))
                        # Avoid platform-dependent clock resolution in rank ties.
                        table, stamp = ("tm_source_history", "archived_at") if retired else ("tm_entries", "updated_at")
                        with tm.transaction() as conn:
                            conn.execute(f"UPDATE {table} SET {stamp}=? WHERE stable_identity=?", (str(j), row.stable_identity))
                        if state in rank and value:
                            (history if retired else current).append(row)
                    expected = None
                    if len({r.translation for r in current + history}) == 1:
                        # Highest rank wins within the preferred table, newest on ties.
                        expected = max(reversed(current or history), key=lambda r: rank[r.review_state])
                    self.assertEqual(expected, tm.lookup_reviewed_source("wot", str(i)))

    def test_reader_sees_new_conflicts_even_on_pre_index_schema(self):
        with TemporaryDirectory() as root, SQLiteTranslationMemory(Path(root) / "tm") as writer:
            good = tm_entry("a", review_state="reviewed", is_formal=True, quality_state="passed")
            writer.upsert(good)
            for legacy in (False, True):
                if legacy:
                    writer.connection.executescript("""
                        DROP TABLE tm_source_history;
                        DROP INDEX IF EXISTS idx_tm_reviewed;
                    """)
                with SQLiteTranslationMemory(writer.path, read_only=True) as reader:
                    key = good.project_id, good.source_fingerprint
                    self.assertEqual(good, reader.lookup_reviewed_source(*key))
                    writer.upsert(replace(good, stable_identity="b", translation="不同", is_formal=False))
                    self.assertEqual(good, reader.lookup_reviewed_source(*key))
                    # A committed change must be visible without recreating the reader.
                    with writer.transaction() as conn:
                        conn.execute("UPDATE tm_entries SET is_formal=1 WHERE stable_identity='b'")
                    self.assertIsNone(reader.lookup_reviewed_source(*key))
                    with writer.transaction() as conn:
                        conn.execute("DELETE FROM tm_entries WHERE stable_identity='b'")
