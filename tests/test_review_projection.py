"""Review queries should project one fresh snapshot regardless of result size."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from localizer.adapters.storage.glossary import GlossaryTerm
from localizer.application.review_index import INDEX_FILENAME, ReviewIndex
from localizer.web.review_coordinator import CoordinatedReviewService


class ReviewProjectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = SimpleNamespace(
            glossary=SimpleNamespace(file=root / "glossary.json"),
            review=SimpleNamespace(decisions_file=root / "decisions.jsonl", reviewer="operator"),
            tm=SimpleNamespace(database=root / "tm.sqlite3"),
        )
        self.service = CoordinatedReviewService(config, output_root=root, workspace_root=root)

    def test_visibility_across_page_boundaries_uses_one_index_read(self):
        groups = [
            {
                "group_id": str(i), "source": f"menu {i:04d}", "variant_count": 2,
                "members": [{"stable_identity": f"{i}-{text}", "translation": text}
                            for text in ("甲", "乙")],
            }
            for i in range(1003)
        ]
        path = self.service.output / "preview" / "run" / "reports" / INDEX_FILENAME
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"schema_version": 1, "same_source_groups": groups}))
        hidden = {"0", "499", "501", "1001"}
        self.service.mark("run", [
            {"target_id": key, "action": "intentional_variant", "reason": "context"}
            for key in sorted(hidden)
        ])
        expected = [g["group_id"] for g in groups if g["group_id"] not in hidden]
        for offset, size in [(0, 501), (497, 7), (500, 500), (998, 1), (999, 3)]:
            with self.subTest(offset=offset), patch.object(
                self.service, "index", wraps=self.service.index
            ) as read:
                result = self.service.groups("run", offset=offset, limit=size)
                self.assertEqual(len(expected), result["total"])
                self.assertEqual(len(hidden), result["intentional_variant_hidden"])
                self.assertEqual(expected[offset:offset + min(500, size)],
                                 [row["group_id"] for row in result["groups"]])
                read.assert_called_once_with("run")
        self.assertEqual(len(expected), self.service.session("run")["counters"]["same_source_groups"])

    def test_glossary_lookup_preserves_exact_scope_and_rejects_only_matching_ambiguity(self):
        cluster = {
            "source_term": "Save", "required_target": "存档", "scope": "menu/*",
            "violation_count": 2, "violation_identities": ["a", "b"],
        }
        index = ReviewIndex({
            "units": {"a": {"relative_path": "menu/a"}, "b": {"relative_path": "help/b"}},
            "glossary_clusters": [cluster],
        })
        target = GlossaryTerm("Save", "存档", scope="menu/*")
        other = GlossaryTerm("Save", "节约", scope="menu/*")
        self.service._terms = (GlossaryTerm("Save", "存档"), other, other, target)
        self.assertEqual(["a"], self.service._current_glossary_clusters(index)[0]["violation_identities"])
        self.service._terms = (other,)
        self.assertEqual([cluster], self.service._current_glossary_clusters(index))
        self.service._terms = (target, target)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.service._current_glossary_clusters(index)

    def test_bulk_writes_respect_the_public_group_filter(self):
        from tests.test_web_review import _Project
        project = _Project(self.service.output)

        class NoAccess(CoordinatedReviewService):
            def groups(self, run_id, **kwargs):
                return {"total": 0, "groups": []}

        service = NoAccess(project.config, output_root=project.config.paths.output,
                           workspace_root=project.config.paths.workspace)
        result = service.unify_majorities(project.RUN_ID, reason="sync visible groups")
        self.assertEqual(0, result["items_written"])
        self.assertFalse(service._log().read_all())

    def test_session_revision_cannot_postdate_its_visibility_snapshot(self):
        from tests.test_web_review import _Project
        project = _Project(self.service.output)
        service = CoordinatedReviewService(project.config, output_root=project.config.paths.output,
                                           workspace_root=project.config.paths.workspace)
        group = service.groups(project.RUN_ID)["groups"][0]
        read = service._intentional_variant_signatures

        def interleaved():
            snapshot = read()
            service.mark(project.RUN_ID, [dict(action="intentional_variant", reason="context",
                                               target_id=group["group_id"])])
            return snapshot

        with patch.object(service, "_intentional_variant_signatures", interleaved):
            previous = service.session(project.RUN_ID)
        current = service.session(project.RUN_ID)
        self.assertNotEqual(previous["counters"], current["counters"])
        self.assertNotEqual(previous["log_revision"], current["log_revision"])
