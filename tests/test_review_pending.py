"""Review failure boundaries that survive a retry or a change of workspace."""
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.review_ledger import ReviewLedger
from localizer.application.review_log import ReviewDecisionLog
from localizer.web.review import ReviewConflict
from localizer.web.review_coordinator import CoordinatedReviewService
from tests.test_history_tm_properties import formal, review_service
from tests.test_web_review import _Project


class PendingReviewTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.project = _Project(Path(root.name))
        self.config = self.project.config
        self.service = review_service(self.config)
        self.run_id = self.project.RUN_ID
        self.first, self.second = map(self.project.identity, ("g1", "g2"))

    def _fail_ledger_save(self, operation, *args, **kwargs):
        with patch.object(ReviewLedger, "save", side_effect=OSError("ledger unavailable")):
            with self.assertRaisesRegex(OSError, "ledger unavailable"):
                operation(self.run_id, *args, **kwargs)

    def test_failed_append_restores_new_and_overwritten_source_history(self):
        def history(key):
            sql = "SELECT * FROM tm_source_history WHERE stable_identity = ?"
            return {row["source_fingerprint"]: dict(row) for row in tm.connection.execute(sql, (key,))}

        with SQLiteTranslationMemory(self.config.tm.database) as tm:
            for key, archived in ((self.first, False), (self.second, True)):
                with self.subTest(archived=archived):
                    unit = next(u for u in self.project.units if u.stable_identity == key)
                    old = formal(replace(unit, source_text="Старый текст"))
                    if archived:
                        tm.upsert(replace(old, translation="旧存档", model="earlier"))
                        tm.upsert(formal(unit))
                    tm.upsert(old)
                    before = tm.rows_for([key])
                    saved = history(key)
                    self.assertEqual(archived, old.source_fingerprint in saved)
                    with patch.object(ReviewDecisionLog, "append", side_effect=OSError("log full")):
                        with self.assertRaisesRegex(OSError, "log full"):
                            self.service.commit(self.run_id, {key: "新定稿"}, reason="replace")
                    self.assertEqual(before, tm.rows_for([key]))
                    self.assertEqual(saved, history(key))

    def test_mark_recovers_cursor_and_items_without_creating_tm(self):
        self._fail_ledger_save(self.service.mark, [
            dict(action="draft", target_id=self.first, translation="草稿"),
            dict(action="skip", target_id=self.second),
        ])
        events = self.service._log().read_all()
        self.assertEqual(["draft", "skip"], [e.action for e in events])
        self.assertFalse(self.config.tm.database.exists())
        for _ in range(2):
            restarted = review_service(self.config)
            ledger = ReviewLedger.load(restarted._ledger_path(self.run_id))
            self.assertEqual(self.second, ledger.cursor)
            self.assertEqual({
                self.first: dict(state="draft", translation="草稿", decision_id=events[0].decision_id),
                self.second: dict(state="skipped", decision_id=events[1].decision_id),
            }, ledger.items)
            self.assertEqual(events, restarted._log().read_all())
            self.assertFalse(self.config.tm.database.exists())

    def test_next_commit_recovers_previous_batch_before_append_and_preserves_cursor(self):
        cursor = self.project.identity("g3")
        self.service.mark(self.run_id, [dict(action="draft", target_id=cursor, translation="保留")])
        self._fail_ledger_save(self.service.commit, {self.first: "第一批"}, reason="first")
        log = self.service._log()
        draft, first = log.read_all()
        append = ReviewDecisionLog.append

        def check_prior_batch(journal, events, **kwargs):
            ledger = ReviewLedger.load(self.service._ledger_path(self.run_id))
            self.assertEqual(cursor, ledger.cursor)
            self.assertEqual("committed", ledger.state_of(self.first))
            self.assertEqual(first.decision_id, ledger.items[self.first]["decision_id"])
            return append(journal, events, **kwargs)

        with patch.object(ReviewDecisionLog, "append", check_prior_batch):
            self.service.commit(self.run_id, {self.second: "第二批"}, reason="second")
        ledger = self.service.ledger(self.run_id)
        self.assertEqual(cursor, ledger.cursor)
        self.assertEqual("committed", ledger.state_of(self.second))
        self.assertEqual([draft, first], log.read_all()[:-1])
        self.assertEqual(ReviewLedger.rebuild_from_log(ledger.path, log).items, ledger.items)

    def test_corrupt_recovery_evidence_never_rolls_back_a_published_row(self):
        self._fail_ledger_save(self.service.commit, {self.first: "定稿"}, reason="verify")
        log = self.service._log()
        shard, = log.shards()
        original = shard.read_bytes()
        with SQLiteTranslationMemory(self.config.tm.database) as tm:
            rows = tm.rows_for([self.first])
            key, payload = tm.connection.execute(
                "SELECT key, value FROM metadata WHERE key LIKE 'pending_review_%'"
            ).fetchone()
            for field in ("decision_id", "decided_at", "run_id", "after"):
                with self.subTest(missing=field):
                    damaged = json.loads(payload)
                    del damaged["events"][0][field]
                    with tm.transaction() as db:
                        db.execute("UPDATE metadata SET value=? WHERE key=?", (json.dumps(damaged), key))
                    with self.assertRaises(ReviewConflict):
                        review_service(self.config)
                    self.assertEqual(rows, tm.rows_for([self.first]))
            with tm.transaction() as db:
                db.execute("UPDATE metadata SET value=? WHERE key=?", (payload, key))
            for damaged in (original[:-7], original * 2, original.replace(b"verify", b"changed")):
                shard.write_bytes(damaged)
                with self.assertRaises(ReviewConflict):
                    review_service(self.config)
                self.assertEqual(rows, tm.rows_for([self.first]))
                self.assertEqual({}, self.service.ledger(self.run_id).items)
            shard.write_bytes(original)
            ledger = review_service(self.config).ledger(self.run_id)
            self.assertEqual("committed", ledger.state_of(self.first))

    def test_another_workspace_cannot_consume_pending_commit_for_the_same_run(self):
        self._fail_ledger_save(self.service.commit, {self.first: "定稿"}, reason="verify")
        event, = self.service._log().read_all()
        other = CoordinatedReviewService(
            self.config, output_root=self.config.paths.output,
            workspace_root=self.project.root / "other",
        )
        self.assertFalse(other._ledger_path(self.run_id).exists())
        self.assertFalse(self.service._ledger_path(self.run_id).exists())
        owner = review_service(self.config)
        ledger = ReviewLedger.load(owner._ledger_path(self.run_id))
        self.assertEqual("committed", ledger.state_of(self.first))
        self.assertEqual(event.decision_id, ledger.items[self.first]["decision_id"])
        self.assertFalse(other._ledger_path(self.run_id).exists())
