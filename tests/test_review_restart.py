"""Crash the process between the SQLite commit, audit append and ledger save."""
import os
import unittest
from contextlib import contextmanager
from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.review_ledger import ReviewLedger
from localizer.application.review_log import ReviewDecisionLog
from localizer.config import load_project_config
from localizer.web.review import ReviewConflict
from localizer.web.review_recovery import safe_revert
from tests.test_history_tm_properties import formal, review_service
from tests.test_web_review import _Project

_SPAWN = get_context("spawn")  # Fresh interpreter on both Windows and Unix.
_CRASH = 73
_TARGETS = ("g1", "g2", "g3")


@contextmanager
def _worker(target, *args):
    child = _SPAWN.Process(target=target, args=args)
    child.start()
    try:
        yield child
    finally:
        if child.is_alive():
            child.kill()
        child.join()
        child.close()


def _interrupt(project_path, operation, prefix=0, keys=()):
    config = load_project_config(project_path)
    if operation == "restart":
        with patch.object(ReviewLedger, "save", lambda ledger: os._exit(_CRASH)):
            review_service(config)
        return
    service = review_service(config)
    run = _Project.RUN_ID
    append = ReviewDecisionLog.append

    def stop(log, events, **kwargs):
        if prefix:
            append(log, events[:prefix], **kwargs)
        os._exit(_CRASH)  # Skip exception handlers, finally blocks and atexit hooks.

    with patch.object(ReviewDecisionLog, "append", stop):
        if operation == "commit":
            service.commit(run, dict.fromkeys(keys, "人工译文"), reason="verify")
        else:
            ids = [e.decision_id for e in service._log().read_all() if e.action == "commit"]
            safe_revert(service, run, ids, reason="restore")


def _restart(config, start, ready, done):
    config = load_project_config(config)
    if not start.wait(30):
        raise TimeoutError("writer did not reach audit append")
    ready.set()
    review_service(config)
    done.set()


def _snapshot(tm, keys):
    rows = tm.rows_for(keys)
    history = {key: {} for key in keys}
    for row in tm.connection.execute("SELECT * FROM tm_source_history"):
        history[row["stable_identity"]][row["source_fingerprint"]] = dict(row)
    return {k: (rows.get(k), history[k]) for k in keys}


class ReviewRestartTests(unittest.TestCase):
    def _crash(self, project, *args):
        with _worker(_interrupt, project.config_path, *args) as child:
            child.join(30)
            self.assertEqual(_CRASH, child.exitcode)

    def test_restart_recovers_exactly_the_visible_prefix(self):
        for operation, count in (("commit", len(_TARGETS)), ("revert", 1)):
            for prefix in range(count + 1):
                with self.subTest(operation=operation, prefix=prefix), TemporaryDirectory() as root:
                    self._check_prefix(_Project(Path(root)), operation, prefix)

    def test_second_crash_after_rollback_before_ledger_save(self):
        with TemporaryDirectory() as root:
            self._check_prefix(_Project(Path(root)), "commit", 1, crash_again=True)

    def _check_prefix(self, project, operation, prefix, *, crash_again=False):
        run = project.RUN_ID
        keys = [project.identity(k) for k in _TARGETS]
        service = review_service(project.config)
        cursor = project.identity("m1")
        service.mark(run, [dict(action="draft", target_id=cursor, translation="保留草稿")])
        database = project.config.tm.database
        with SQLiteTranslationMemory(database) as tm:
            # The commit will overwrite an archive, add an archive and insert a new row.
            units = {u.stable_identity: u for u in project.units}
            old = formal(replace(units[keys[0]], source_text="A"))
            tm.upsert(old)
            tm.upsert(formal(replace(units[keys[0]], source_text="B")))
            tm.upsert(replace(old, translation="修订译文"))
            tm.upsert(formal(replace(units[keys[1]], source_text="C")))
            if operation == "revert":
                service.commit(run, dict.fromkeys(keys, "人工译文"), reason="seed")
            before = _snapshot(tm, keys)
        log = service._log()
        previous = log.read_all()

        self._crash(project, operation, prefix, keys)
        events = log.read_all()
        self.assertEqual(previous, events[:len(previous)])
        visible = events[len(previous):]
        self.assertEqual([operation] * prefix, [e.action for e in visible])
        with SQLiteTranslationMemory(database, read_only=True) as tm:
            written = _snapshot(tm, keys)
        for key in keys:
            self.assertNotEqual(before[key], written[key])
        recorded = {key for event in visible for key in event.targets}
        expected = {k: (written if k in recorded else before)[k] for k in keys}
        items = ReviewLedger.rebuild_from_log(service._ledger_path(run), log).items
        if crash_again:
            self._crash(project, "restart")
            with SQLiteTranslationMemory(database, read_only=True) as tm:
                self.assertEqual(expected, _snapshot(tm, keys))
            self.assertNotEqual(items, service.ledger(run).items)
        for _ in range(2):
            restarted = review_service(project.config)
            with SQLiteTranslationMemory(database, read_only=True) as tm:
                self.assertEqual(expected, _snapshot(tm, keys))
            ledger = restarted.ledger(run)
            self.assertEqual(items, ledger.items)
            self.assertEqual(cursor, ledger.cursor)
            self.assertEqual(events, log.read_all())

    def test_external_change_blocks_the_entire_rollback(self):
        with TemporaryDirectory() as root:
            project = _Project(Path(root))
            keys = [project.identity(k) for k in ("g1", "g2")]
            self._crash(project, "commit", 0, keys)
            with SQLiteTranslationMemory(project.config.tm.database) as tm:
                with tm.transaction() as db:
                    db.execute(
                        "UPDATE tm_entries SET model = 'later' WHERE stable_identity = ?", (keys[1],)
                    )
                later = tm.rows_for(keys)
                self.assertEqual("later", later[keys[1]]["model"])
                for _ in range(2):
                    with self.assertRaises(ReviewConflict):
                        review_service(project.config)
                    self.assertEqual(later, tm.rows_for(keys))

    def test_startup_waits_for_a_live_writer(self):
        with TemporaryDirectory() as root:
            project = _Project(Path(root))
            service = review_service(project.config)
            key = project.identity("g1")
            start, ready, done = (_SPAWN.Event() for _ in range(3))
            append = ReviewDecisionLog.append

            def pause(log, events, **kwargs):
                start.set()
                self.assertTrue(ready.wait(30))
                self.assertFalse(done.wait(0.3), "startup raced an active write")
                return append(log, events, **kwargs)

            with _worker(_restart, project.config_path, start, ready, done) as reader:
                with patch.object(ReviewDecisionLog, "append", pause):
                    service.commit(project.RUN_ID, {key: "人工译文"}, reason="verify")
                reader.join(30)
                self.assertEqual(0, reader.exitcode)
            self.assertEqual({key: "人工译文"}, service.human_translations([key]))
