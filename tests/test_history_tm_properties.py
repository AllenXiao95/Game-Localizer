"""Bounded, reproducible properties over branch histories, authority and recovery."""
import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from itertools import combinations, permutations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from localizer.adapters.storage.sqlite_tm import HUMAN_REVIEW_FIELDS, SQLiteTranslationMemory, TMEntry
from localizer.application.local_build import BuildMode
from localizer.application.paratranz_sync import (
    VALID_STAGES, ParaTranzItem, ParaTranzStagePolicy, ThreeWayParaTranzMerger,
)
from localizer.application.scan import ResourceScanner
from localizer.cli.main import review_retire
from localizer.domain.translation_unit import TranslationUnit
from localizer.web.review import ReviewConflict
from localizer.web.review_coordinator import CoordinatedReviewService
from localizer.web.review_recovery import recovery_operations
from localizer.web.tasks import TaskService
from tests.test_rebuild_from_run import CHILD, PARENT, _CountingProvider, _Project
from tests.test_task_identity_and_resume import _config
from tests.test_web_review import _Project as ReviewProject


def formal(unit):
    return TMEntry(
        unit.stable_identity, unit.project_id, unit.adapter_id, unit.relative_path,
        unit.logical_key, unit.source_text, unit.source_fingerprint, f"译文 {unit.source_text}",
        "machine", "unreviewed", "coordinate_exact", quality_state="passed", is_formal=True,
    )


def review_service(config):
    return CoordinatedReviewService(
        config, output_root=config.paths.output, workspace_root=config.paths.workspace
    )


class HistoryProperties(unittest.TestCase):
    def test_branch_roundtrip_and_retirement(self):
        """3ad1686, #44. Retiring one human decision removes only its exact fallback."""
        unit = TranslationUnit("p", "gettext", "menu.mo", "key", "A", "ru", "zh")
        variants = [formal(replace(unit, source_text=s)) for s in ("А", "B", "界", "e\u0301")]
        with TemporaryDirectory() as root:
            for i, order in enumerate(permutations(variants)):
                sources = [e.source_text for e in order]
                with self.subTest(order=sources), SQLiteTranslationMemory(Path(root) / str(i)) as tm:
                    for entry in order:
                        tm.upsert(entry)
                    for entry in order:
                        requested = replace(entry, is_formal=False)
                        self.assertEqual((), tm.stale_formal_identities([requested]))
                        hit = tm.lookup(unit.stable_identity, source_fingerprint=entry.source_fingerprint)
                        self.assertEqual(entry.translation, hit.translation)
                    chosen = order[i % 3]
                    tm.apply_human_review([replace(chosen, translation="定稿", **HUMAN_REVIEW_FIELDS)])
                    self.assertEqual(1, tm.retire_human_entries([unit.stable_identity]))
                    for entry in order:
                        hit = tm.lookup(unit.stable_identity, source_fingerprint=entry.source_fingerprint)
                        if entry == chosen:
                            self.assertIsNone(hit)
                        else:
                            self.assertEqual(entry.translation, hit.translation)
                            self.assertEqual("coordinate_history", hit.match_scope)

    def test_stale_preview_and_apply(self):
        """#60. Legacy formal arguments, Web and CLI must agree even under a concurrent edit."""
        for api, count, edit in product(("tm", "web", "cli"), (1, 2, 3), (None, "translation", "model")):
            with self.subTest(api=api, count=count, edit=edit), TemporaryDirectory() as root:
                project = _Project(Path(root))
                config = project.config()
                units = project.runner(_CountingProvider()).plan().pending
                requested = [formal(u) for u in units]
                current = [formal(replace(u, source_text="old " + u.source_text)) for u in units]
                stale = {e.stable_identity for e in current[:count]}
                with SQLiteTranslationMemory(config.tm.database) as tm:
                    tm.upsert_many(requested[count:])  # exact history for all other coordinates
                    tm.upsert_many(current)
                    before = tm.rows_for([e.stable_identity for e in current])

                    def change_last():
                        if edit:
                            key = max(stale)  # late conflict must also roll back earlier rows
                            with tm.transaction() as conn:
                                sql = f"UPDATE tm_entries SET {edit} = ? WHERE stable_identity = ?"
                                conn.execute(sql, ("other", key))
                            before[key][edit] = "other"

                    args = api, project, requested, stale, tm, change_last
                    history = requested[count:]
                    if edit:
                        with self.assertRaisesRegex(RuntimeError, "changed since confirmation"):
                            self._apply(*args)
                    else:
                        self.assertEqual(count, self._apply(*args))
                        history += current[:count]
                        for key in stale:
                            del before[key]
                    self.assertEqual(before, tm.rows_for([e.stable_identity for e in current]))
                    query = "SELECT stable_identity, source_fingerprint, translation FROM tm_source_history"
                    self.assertCountEqual(
                        [(e.stable_identity, e.source_fingerprint, e.translation) for e in history],
                        map(tuple, tm.connection.execute(query)),
                    )

    def _apply(self, api, project, requested, stale, tm, change_last):
        if api == "tm":
            # Empty and equally numerous but different confirmations cannot authorize deletion.
            subset = [e for e in requested if e.stable_identity in stale]
            wrong = (stale - {min(stale)}) | {requested[-1].stable_identity}
            for rejected in (set(), wrong):
                with self.assertRaisesRegex(RuntimeError, "candidates changed"):
                    tm.retire_stale_formal_entries(subset, expected_identities=rejected)
            tokens = {k: tm.row_revision_token(row) for k, row in tm.rows_for(stale).items()}
            change_last()
            return tm.retire_stale_formal_entries(
                requested, expected_identities=stale, expected_rows=tokens
            )
        if api == "web":
            config = project.config()
            service = TaskService(config)
            try:
                request = dict(version="1", source_path=str(config.paths.source), mode="preview")
                preview = service.preflight(request)
                self.assertEqual(stale, set(preview["stale_formal"]["identities"]))
                change_last()
                return service.confirm_stale({"preflight_id": preview["preflight_id"]})["removed"]
            finally:
                service.shutdown()
        retire = SQLiteTranslationMemory.retire_stale_formal_entries

        def after_backup(db, entries, **kwargs):
            self.assertEqual(stale, {e.stable_identity for e in entries})
            change_last()
            return retire(db, entries, **kwargs)

        output = io.StringIO()
        hook = patch.object(SQLiteTranslationMemory, "retire_stale_formal_entries", after_backup)
        with hook, redirect_stdout(output):
            review_retire(project.config_path, stale=True, variant=None, apply=True, backup=None)
        return json.loads(output.getvalue())["removed"]

    def test_rebuild_promotion(self):
        """#55. Exhaust every parent failure subset, including zero-work release."""
        keys = _Project.KEYS
        for size in range(len(keys) + 1):
            for failed, mode in product(combinations(keys, size), BuildMode):
                with self.subTest(failed=failed, mode=mode), TemporaryDirectory() as root:
                    project = _Project(Path(root))
                    parent = _CountingProvider(fail=failed)
                    project.runner(parent).run(mode=BuildMode.PREVIEW, run_id=PARENT)
                    provider = _CountingProvider()
                    child = project.runner(provider).rebuild_from_run(PARENT, mode=mode, run_id=CHILD)
                    retried = {project.identity(k) for k in failed}
                    self.assertCountEqual(retried, provider.requested)
                    self.assertEqual(set(parent.requested) - retried, set(child.rebuild.reused))
                    self.assertEqual(size, child.machine_successes)
                    plan = project.runner(_CountingProvider()).plan()
                    expected = set(parent.requested) if mode is BuildMode.RELEASE else set()
                    self.assertEqual(expected, set(plan.translations))
                    self.assertEqual(len(expected), plan.tm_hits)

    def test_unification_is_atomic_for_any_protected_member(self):
        """#52. A single divergent human decision vetoes local and bulk consolidation."""
        for size in (3, 5, 7):
            cases = [(f"{n}.mo", str(n), "Общий текст", "甲" if n <= size // 2 else "乙") for n in range(size)]
            for index in range(size):
                with self.subTest(size=size, protected=index), TemporaryDirectory() as root:
                    project = ReviewProject(Path(root), cases=cases)
                    cfg = project.config
                    service = review_service(cfg)
                    run = project.RUN_ID
                    protected = project.identity(str(index))
                    service.commit(run, {protected: "人工决定"}, reason="context")
                    group = service.groups(run)["groups"][0]
                    ids = [unit.stable_identity for unit in project.units]
                    with SQLiteTranslationMemory(cfg.tm.database) as tm:
                        before = tm.rows_for(ids)
                        actions = ((service.unify, (group["group_id"], "甲")), (service.unify_majorities, ()))
                        for action, args in actions:
                            with self.assertRaises(ReviewConflict):
                                action(run, *args, reason="merge")
                            self.assertEqual(before, tm.rows_for(ids))
                            self.assertEqual(1, len(service._log().read_all()))
                        marker = dict(action="intentional_variant", target_id=group["group_id"], reason="context")
                        service.mark(run, [marker])
                        self.assertEqual(0, service.groups(run)["total"])
                        self.assertEqual(0, service.unify_majorities(run, reason="merge")["items_written"])
                        self.assertEqual(before, tm.rows_for(ids))

    def test_selective_recovery(self):
        """#46/#47. A newer edit blocks exactly those revert batches that include it."""
        for mask, changed in product(range(1, 8), (None, 0, 1, 2)):
            with self.subTest(mask=mask, changed=changed), TemporaryDirectory() as root:
                project = ReviewProject(Path(root))
                service = review_service(project.config)
                run = project.RUN_ID
                group = next(g for g in service.groups(run)["groups"] if len(g["members"]) == 3)
                service.unify(run, group["group_id"], "统一", reason="merge")
                rows = recovery_operations(service, run, action="unify")["operations"][0]["coordinates"]
                ids = [row["stable_identity"] for row in rows]
                selected = [i for i in range(3) if mask & (1 << i)]
                decisions = [rows[i]["decision_id"] for i in selected]
                if changed is not None:
                    service.commit(run, {ids[changed]: "新改动"}, reason="edit")
                service._index_path(run).unlink()  # the log's after-image must suffice
                with SQLiteTranslationMemory(project.config.tm.database) as tm:
                    expected = tm.rows_for(ids)
                    if changed in selected:
                        with self.assertRaises(ReviewConflict):
                            service.revert(run, decisions)
                    else:
                        result = service.revert(run, decisions)
                        self.assertEqual(len(selected), result["restored"])
                        for i in selected:
                            del expected[ids[i]]
                    self.assertEqual(expected, tm.rows_for(ids))

    def test_remote_authority(self):
        """C1/C2. Blank remote values require consent and touched rows resist machine writes."""
        with TemporaryDirectory() as root, SQLiteTranslationMemory(Path(root) / "tm") as tm:
            for stage, blank, promoted in product(sorted(VALID_STAGES), ("", "\t\n", " \u3000"), (False, True)):
                with self.subTest(stage=stage, blank=blank, promoted=promoted):
                    key = f"{stage}.{blank!r}.{promoted}"
                    local = ParaTranzItem(key, "source", "人工译文", 1, "human")
                    remote = replace(local, translation=blank, stage=stage)
                    merged = ThreeWayParaTranzMerger().merge([local], [local], [remote])
                    self.assertEqual((local,), merged.merged)
                    self.assertEqual(["remote_empty_would_clear_local"], [c.reason for c in merged.conflicts])
                    unit = TranslationUnit("p", "paratranz", "a.json", key, "source", "en", "zh",
                                           translation=local.translation, metadata={"stage": stage})
                    row = ParaTranzStagePolicy().to_tm_entry(unit)
                    tm.upsert(row)
                    machine = replace(formal(unit), is_formal=promoted)
                    self.assertEqual((row.stable_identity,) if stage else (), tm.upsert_many([machine]))
                    expected = local.translation if stage else machine.translation
                    actual = tm.rows_for([row.stable_identity])[row.stable_identity]
                    self.assertEqual(expected, actual["translation"])

    def test_nested_file_coordinates(self):
        """R14. Selecting any ancestor below the active root preserves the scanned coordinate."""
        with TemporaryDirectory() as root:
            base = Path(root).resolve()
            file = base / "game" / "beta" / "界面" / "file names" / "menu.mo"
            file.parent.mkdir(parents=True)
            file.touch()
            sources = {"live": base / "game", "beta": base / "game" / "beta"}
            for variant, source in sources.items():
                svc = TaskService(_config(base, sources=sources).for_variant(variant))
                self.addCleanup(svc.shutdown)
                for path in (file, *file.parents):
                    with self.subTest(variant=variant, path=path):
                        cfg = svc._overridden_config(path, "1")
                        adapter = cfg.resources.adapters[0]
                        scan = ResourceScanner().scan(
                            cfg.paths.source, includes=adapter.include, excludes=adapter.exclude
                        )
                        actual = [r.relative_path for r in scan.resources]
                        self.assertEqual([file.relative_to(source).as_posix()], actual)
                    if path == source:
                        break

    def test_resume_requires_an_interrupted_unowned_preview_with_checkpoint(self):
        """R15. Cross owner state with every interrupted status, mode and checkpoint presence."""
        with TemporaryDirectory() as root:
            path = Path(root).resolve()
            svc = TaskService(_config(path))
            self.addCleanup(svc.shutdown)
            source = path / "game"
            states = ("queued", "running", "completed")
            for status, live, saved, mode in product(states, (False, True), (False, True), BuildMode):
                with self.subTest(status=status, live=live, saved=saved, mode=mode):
                    snapshot = dict(status=status, task_id="t", mode=mode.value,
                                    version="1", source_path=str(source))
                    (path / "task-request.json").write_text(json.dumps(snapshot), encoding="utf-8")
                    checkpoint = path / "checkpoint.json"
                    checkpoint.unlink(missing_ok=True)
                    if saved:
                        checkpoint.write_text("{}", encoding="utf-8")
                    svc._tasks = {"t": snapshot} if live else {}
                    params = dict(version="1", mode=mode, source=source, dotenv_path=None)
                    if not live and saved and status != "completed" and mode is BuildMode.PREVIEW:
                        self.assertEqual("t", svc._validate_resume(path, **params))
                    else:
                        with self.assertRaises(FileExistsError):
                            svc._validate_resume(path, **params)
