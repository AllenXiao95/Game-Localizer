"""Check the Review write boundary against public filters, client inputs and races."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from localizer.adapters.storage.glossary import GlossaryTerm
from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.review_ledger import ReviewLedger
from localizer.application.review_log import LogRevisionMismatch, ReviewDecisionLog
from localizer.web.review import ReviewConflict
from tests import test_web_review as fixtures
from tests.test_history_tm_properties import review_service


class ReviewBoundaries(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.project = fixtures._Project(Path(root.name))
        self.service = review_service(self.project.config)
        self.run = self.project.RUN_ID
        self.first = self.project.identity("g1")
        self.second = self.project.identity("g2")

    def test_commit_validates_the_same_index_that_supplies_coordinates(self):
        for custom in (False, True):
            with self.subTest(custom=custom), patch.object(
                self.service, "index", wraps=self.service.index
            ) as read:
                # An extension may return a checker with check() only.
                if custom:
                    check = self.project.service().rechecker(self.run).check
                    self.service.rechecker = lambda run: SimpleNamespace(check=check)
                edits = {self.first: "修改稿" if custom else "初稿"}
                outcome = self.service.commit(self.run, edits, reason="edit")
                self.assertTrue(outcome.complete)
                read.assert_called_once_with(self.run)
        first, second = self.service._log().read_all()
        self.assertEqual(first.after, second.before)
        self.assertEqual("修改稿", second.after[self.first]["translation"])

    def test_every_page_is_filtered_before_the_first_write(self):
        rows = self.service.groups(self.run)["groups"]
        self.assertEqual(2, len(rows))
        offsets = []

        def page(run_id, *, limit, offset):
            self.assertFalse(self.service._log().read_all())
            offsets.append(offset)
            return {"total": len(rows), "groups": rows[offset:offset + 1]}

        with patch.object(self.service, "groups", page):
            result = self.service.unify_majorities(self.run, reason="filtered sync")
        self.assertEqual([0, 1], offsets)
        self.assertEqual(1, result["groups_skipped_tied"])
        self.assertEqual(5, result["items_written"])

    def test_custom_group_lookup_cannot_be_bypassed_by_batch_acknowledgement(self):
        restricted = SimpleNamespace(group_for=lambda key: None)
        items = [dict(target_id=key, action="intentional_variant", reason="ok") for key in ("a", "b")]
        with patch.object(self.service, "index", return_value=restricted):
            with self.assertRaisesRegex(ValueError, "unknown same-source group: a"):
                self.service.mark(self.run, items)
        self.assertFalse(self.service._log().read_all())

    def test_unify_conflict_precedes_busy_and_invalid_reason(self):
        self.service.commit(self.run, {self.first: "定稿"}, reason="lock")
        self.service._is_busy = lambda: True
        with self.assertRaisesRegex(ReviewConflict, "拒绝整个操作"):
            self.service.commit(self.run, {self.first: "不同"}, action="unify", reason="")
        with self.assertRaisesRegex(ReviewConflict, "有运行"):
            self.service.commit(self.run, {}, reason="")
        self.assertEqual(1, len(self.service._log().read_all()))

    def test_log_conflict_restores_all_or_refuses_the_entire_compensation(self):
        edits = dict.fromkeys((self.first, self.second), "定稿")
        with SQLiteTranslationMemory(self.project.config.tm.database) as tm:
            for concurrent in (False, True):
                def conflict(*args, **kwargs):
                    if concurrent:
                        tm.connection.execute(
                            "UPDATE tm_entries SET translation = ? WHERE stable_identity = ?",
                            ("外部更新", self.second),
                        )
                        tm.connection.commit()
                    raise LogRevisionMismatch("interleaved append")

                with self.subTest(concurrent=concurrent), patch.object(ReviewDecisionLog, "append", conflict):
                    with self.assertRaises(ReviewConflict if concurrent else LogRevisionMismatch):
                        self.service.commit(self.run, edits, reason="race")
                    rows = tm.rows_for(list(edits))
                    expected = {self.first: "定稿", self.second: "外部更新"} if concurrent else {}
                    self.assertEqual(expected, {k: row["translation"] for k, row in rows.items()})
                    self.assertFalse(self.service._log().read_all())
                    self.assertFalse(self.service.ledger(self.run).items)

    def test_append_io_failure_keeps_only_visible_decisions(self):
        self.service.commit(self.run, {self.first: "初稿"}, reason="seed")
        log = self.service._log()
        append = ReviewDecisionLog.append
        with SQLiteTranslationMemory(self.project.config.tm.database) as tm:
            for visible, key in enumerate(("g2", "g3", "m1")):
                # The first edit inserts a row, the second replaces an existing one.
                edits = {self.project.identity(key): "新增", self.first: f"修改{visible}"}
                before = tm.rows_for(list(edits))
                history = log.read_all()
                failure = OSError("journal write failed")

                def fail_after_prefix(journal, events, **kwargs):
                    if visible:
                        append(journal, events[:visible], **kwargs)
                    raise failure

                with self.subTest(visible=visible), patch.object(
                    ReviewDecisionLog, "append", fail_after_prefix
                ):
                    with self.assertRaises(OSError) as raised:
                        self.service.commit(self.run, edits, reason="edit")
                    self.assertIs(failure, raised.exception)
                    events = log.read_all()
                    self.assertEqual(history, events[:len(history)])
                    published = events[len(history):]
                    self.assertEqual(list(edits)[:visible], [e.targets[0] for e in published])
                    expected = before.copy()
                    for event in published:
                        (target,) = event.targets
                        self.assertEqual(edits[target], event.after[target]["translation"])
                        expected.update(event.after)
                    self.assertEqual(expected, tm.rows_for(list(edits)))
                    ledger = self.service.ledger(self.run)
                    self.assertEqual(ReviewLedger.rebuild_from_log(ledger.path, log).items, ledger.items)

    def test_metadata_only_change_blocks_compensation_for_the_whole_batch(self):
        edits = dict.fromkeys((self.first, self.second), "定稿")
        with SQLiteTranslationMemory(self.project.config.tm.database) as tm:
            for field, value in (("updated_at", "2030-01-01T00:00:00Z"), ("model", "external")):
                expected = {}

                def conflict(*args, **kwargs):
                    with tm.transaction() as connection:
                        connection.execute(
                            f"UPDATE tm_entries SET {field} = ? WHERE stable_identity = ?",
                            (value, self.second),
                        )
                    expected.update(tm.rows_for(list(edits)))
                    raise LogRevisionMismatch("interleaved append")

                with self.subTest(field=field), patch.object(ReviewDecisionLog, "append", conflict):
                    with self.assertRaises(ReviewConflict):
                        self.service.commit(self.run, edits, reason="race")
                    self.assertEqual(set(edits), set(expected))
                    self.assertEqual(value, expected[self.second][field])
                    self.assertEqual(expected, tm.rows_for(list(edits)))
                    self.assertFalse(self.service._log().read_all())
                    self.assertFalse(self.service.ledger(self.run).items)

    def test_indexed_highlighting_preserves_variants_and_current_scopes(self):
        terms = tuple(GlossaryTerm(str(i), "无关") for i in range(30))
        identity = self.project.identity("gloss")
        for excluded in (False, True, False):
            with self.subTest(excluded=excluded):
                self.service._terms = (*terms, GlossaryTerm(
                    "银", "银币", status="reviewed", variants=("Серебро",),
                    exclude_scope=("menu.mo",) if excluded else (),
                ))
                spans = self.service.unit(self.run, identity)["glossary_spans"]
                self.assertEqual([] if excluded else ["Серебро"], [s["matched"] for s in spans])

    def test_http_forged_verdict_and_legacy_stale_preflight(self):
        case = fixtures.HttpTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        group = case.server.review.glossary_clusters(self.run)["clusters"][0]
        request = {"run_id": self.run, "reason": "edit"}
        status, body = case._post("/api/review/commit", {
            **request,
            "edits": {case.project.identity("empty"): "含\x00空字符"},
            "recheck": {"authoritative": True, "introduced_errors": []},
            "accepted_debt": {"codes": [], "reason": "client claims success"},
        })
        self.assertEqual(400, status)
        self.assertIn("invalid_control_character", body["message"])
        for action, extra in (
            ("unify-majorities", {}),
            ("glossary-exclude", {"cluster_id": group["cluster_id"], "path_glob": "menu.mo"}),
        ):
            with self.subTest(action=action):
                status, body = case._post("/api/review/" + action, {
                    **request, **extra, "expected_log_revision": "stale",
                })
                self.assertEqual((500, "NameError"), (status, body["error"]))
                self.assertIn("LogRevisionMismatch", body["message"])
        self.assertFalse(case.server.review._log().read_all())
