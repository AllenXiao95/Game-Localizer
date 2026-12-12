"""Failure injection for Review history and TM recovery."""
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.review_log import ReviewDecisionLog
from localizer.web.review import ReviewConflict
from localizer.web.review_recovery import safe_revert
from tests.test_history_tm_properties import formal, review_service
from tests.test_web_review import _Project


class RecoveryBoundaries(unittest.TestCase):
    def test_audit_after_image_excludes_an_edit_immediately_after_commit(self):
        with TemporaryDirectory() as root:
            project = _Project(Path(root))
            service = review_service(project.config)
            key = project.identity("g1")
            service.commit(project.RUN_ID, {key: "原稿"}, reason="verify")
            decision = service._log().read_all()[0].decision_id
            later = formal(next(u for u in project.units if u.stable_identity == key))
            transaction = SQLiteTranslationMemory.transaction
            with SQLiteTranslationMemory(project.config.tm.database) as writer:
                @contextmanager
                def race(tm):
                    with transaction(tm) as connection:
                        yield connection
                    if tm is not writer:
                        writer.upsert(later)

                with patch.object(SQLiteTranslationMemory, "transaction", race):
                    safe_revert(service, project.RUN_ID, [decision], reason="restore")
                self.assertEqual(later.translation, writer.lookup(key).translation)
                self.assertEqual({key: None}, service._log().read_all()[-1].after)

    def test_failed_log_append_restores_exact_pre_revert_rows(self):
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent), TemporaryDirectory() as root:
                project = _Project(Path(root))
                service = review_service(project.config)
                run = project.RUN_ID
                ids = [project.identity(key) for key in ("g1", "g2")]
                machine = formal(next(u for u in project.units if u.stable_identity == ids[0]))
                with SQLiteTranslationMemory(project.config.tm.database) as tm:
                    tm.upsert(machine)
                    service.commit(run, dict.fromkeys(ids, "人工译文"), reason="verify")
                    decisions = [e.decision_id for e in service._log().read_all()]
                    before = tm.rows_for(ids)
                    revision = service._log().revision()

                    def fail(*args, **kwargs):
                        if concurrent:
                            tm.upsert(replace(machine, translation="later"))
                        raise OSError("log full")

                    with patch.object(ReviewDecisionLog, "append", side_effect=fail):
                        with self.assertRaises((OSError, ReviewConflict)) as failure:
                            safe_revert(service, run, decisions, reason="restore")
                    self.assertEqual(revision, service._log().revision())
                    if concurrent:
                        self.assertEqual("later", tm.lookup(ids[0]).translation)
                        self.assertIsInstance(failure.exception, ReviewConflict)
                    else:
                        self.assertEqual(before, tm.rows_for(ids))
                        self.assertIsInstance(failure.exception, OSError)

    def test_edit_between_preflight_and_restore_is_not_overwritten(self):
        with TemporaryDirectory() as root:
            project = _Project(Path(root))
            service = review_service(project.config)
            run = project.RUN_ID
            key = project.identity("g1")
            service.commit(run, {key: "原稿"}, reason="verify")
            event = service._log().read_all()[0]
            read = SQLiteTranslationMemory.rows_for
            with SQLiteTranslationMemory(project.config.tm.database) as writer:
                def race(tm, keys):
                    rows = read(tm, keys)
                    if rows.get(key, {}).get("translation") == "原稿":
                        writer.connection.execute("UPDATE tm_entries SET translation = ?", ("改稿",))
                        writer.connection.commit()
                    return rows

                with patch.object(SQLiteTranslationMemory, "rows_for", race):
                    with self.assertRaises(ReviewConflict):
                        safe_revert(service, run, [event.decision_id], reason="restore")
                self.assertEqual("改稿", writer.lookup(key).translation)
                self.assertEqual([event], service._log().read_all())

    def test_visible_revert_event_survives_an_append_error(self):
        with TemporaryDirectory() as root:
            project = _Project(Path(root))
            service = review_service(project.config)
            key = project.identity("g1")
            service.commit(project.RUN_ID, {key: "原稿"}, reason="verify")
            decision = service._log().read_all()[0].decision_id
            append = ReviewDecisionLog.append

            def delayed_error(log, *args, **kwargs):
                append(log, *args, **kwargs)
                raise OSError("late log error")

            with patch.object(ReviewDecisionLog, "append", delayed_error):
                with self.assertRaises(OSError):
                    safe_revert(service, project.RUN_ID, [decision], reason="restore")
            self.assertEqual("revert", service._log().read_all()[-1].action)
            self.assertEqual("reverted", service.ledger(project.RUN_ID).state_of(key))
            with SQLiteTranslationMemory(project.config.tm.database) as tm:
                self.assertEqual({}, tm.rows_for([key]))
