"""Small, redistributable TM health cases. Refs #8."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from typer.testing import CliRunner

from localizer.adapters.storage._tm_freeze import SnapshotError, _freeze
from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.paratranz_sync import ParaTranzStagePolicy
from localizer.application.project_init import initialize_project
from localizer.application.resource_inventory import inspect_resources
from localizer.application.tm_audit import audit_tm
from localizer.cli.main import app
from localizer.config.loader import read_project_config
from localizer.migrations.tm_seed import TMSeedImporter
from tests.test_tm_authority_gate import write_baseline


class StoreCase(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.resource = self.source / "strings.json"
        self.resource.write_text(json.dumps([{"key": "start", "original": "Start %s", "translation": ""}]))
        initialize_project(self.root / "game", project_id="demo", source=self.source,
                           source_locale="en-US", target_locale="zh-Hans", adapters=["paratranz_json"])
        self.path = self.root / "game" / "project.yaml"
        self.config = read_project_config(self.path)
        self.db = self.config.tm.database
        self.unit = inspect_resources(self.config).resources[0].units[0]

    def entry(self, **fields):
        return replace(TMSeedImporter.reviewed_entry(self.unit, "private text"), **fields)

    def write(self, *rows):
        with SQLiteTranslationMemory(self.db) as tm:
            for row in rows:
                tm.upsert(row)

    def before(self):
        # SQLite locks bytes of the volatile SHM index on Windows. Audit never
        # opens it. Observe its size and timestamp while the writer is active.
        return {p.relative_to(self.root): (p.stat().st_mtime_ns,
                                         p.stat().st_size if p.name.endswith("-shm") else p.read_bytes())
                for p in self.root.rglob("*") if p.is_file()}

    def inspect(self, *expected, scope="active"):
        before = self.before()
        report = audit_tm(self.config, scope=scope)
        self.assertEqual(before, self.before())
        self.assertEqual(sorted(expected), sorted(report["summary"]["findings_by_code"]))
        self.assertEqual(1, report["schema_version"])
        self.assertEqual(len(report["findings"]), len({r["finding_id"] for r in report["findings"]}))
        for finding in report["findings"]:
            self.assertEqual(1, finding["schema_version"])
            self.assertIn(finding["scope"], {"tm_invariant", "lifecycle_drift", "storage"})
            self.assertIsInstance(finding["repair_possible"], bool)
            self.assertTrue(finding["next_action"])
        for value in ("private text", "Start %s", "private-key", "another-project", self.root.name):
            self.assertNotIn(value, json.dumps(report))
        return report


class StorageTests(StoreCase):
    @unittest.skipUnless(os.name == "posix", "POSIX record locks")
    def test_audit_does_not_release_process_locks_held_by_another_connection(self):
        import fcntl

        self.write(self.entry())
        with self.db.open("r+b") as holder:
            fcntl.lockf(holder, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
            self.assertEqual("ok", audit_tm(self.config, scope="tm")["storage"]["backup"])
            probe = """
import fcntl, sys
with open(sys.argv[1], 'r+b') as stream:
    try:
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
    except BlockingIOError:
        sys.exit(0)
    sys.exit(1)
"""
            result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(self.db)], check=False)
            self.assertEqual(0, result.returncode)

    def test_absent_corrupt_and_old_files_are_never_created_or_upgraded(self):
        self.assertIsNone(self.inspect("store_missing")["summary"]["entries"])
        self.db.parent.mkdir(parents=True, exist_ok=True)
        for contents in (b"", b"not SQLite"):
            self.db.write_bytes(contents)
            self.inspect("store_unreadable")
        self.db.unlink()
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("UPDATE metadata SET value='1' WHERE key='schema_version'")
        self.assertEqual(1, self.inspect("schema_unsupported")["storage"]["schema_version"])

    def test_committed_wal_is_included_without_touching_sidecars_or_uncommitted_writes(self):
        with SQLiteTranslationMemory(self.db) as tm:
            tm.upsert(self.entry())
            self.assertTrue(Path(str(self.db) + "-wal").stat().st_size)
            with tm.transaction() as db:
                db.execute("UPDATE tm_entries SET translation=''")
                report = self.inspect(scope="tm")
                self.assertEqual(1, report["summary"]["formal"])
                self.assertTrue(report["storage"]["wal_present"])
                self.assertEqual("ok", report["storage"]["backup"])
            self.inspect("unusable_formal")
        closed = self.inspect("unusable_formal")
        self.assertNotEqual(report["subject"]["tm_revision"], closed["subject"]["tm_revision"])

    def test_recovery_refuses_unstable_or_incompatible_snapshot(self):
        self.write(self.entry())
        journal = Path(str(self.db) + "-journal")
        journal.write_bytes(b"rollback required")
        self.inspect("snapshot_unstable")
        journal.unlink()
        with patch("localizer.adapters.storage._tm_freeze._read", side_effect=[b"first", b"second"]):
            with self.assertRaisesRegex(SnapshotError, "snapshot_unstable"):
                _freeze(self.db, self.root / "unstable-copy")
        with patch("localizer.adapters.storage.tm_snapshot._backup", side_effect=sqlite3.Error("private text")):
            self.inspect("backup_failed")
        Path(str(self.db) + "-wal").write_bytes(b"bad")
        self.inspect("snapshot_unstable")

    def test_missing_or_wrong_index_and_additive_history_are_advisory(self):
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("DROP INDEX idx_tm_run")
            db.execute("CREATE INDEX idx_tm_run ON tm_entries(translation)")
            db.execute("DROP INDEX idx_tm_source")
            db.execute("DROP TABLE tm_source_history")
        report = self.inspect("index_mismatch", "history_unavailable")
        self.assertEqual(2, report["summary"]["findings_by_code"]["index_mismatch"])
        self.assertEqual(0, report["summary"]["entries"])
        self.assertIsNone(report["summary"]["history"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE tm_entries")
        self.assertIsNone(self.inspect("history_unavailable", "schema_mismatch")["summary"]["formal"])

    def test_cutover_evidence_and_pending_reviews_are_not_repaired(self):
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("UPDATE metadata SET value='true' WHERE key='authoritative'")
            db.execute("INSERT INTO metadata VALUES ('pending_review_test', 'private text')")
        report = self.inspect("authority_metadata_invalid", "pending_review")
        self.assertEqual(1, report["storage"]["pending_reviews"])
        self.assertTrue(report["storage"]["authoritative"])
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("UPDATE metadata SET value='changed' WHERE key='pending_review_test'")
        updated = self.inspect("authority_metadata_invalid", "pending_review")
        self.assertNotEqual(report["subject"]["tm_revision"], updated["subject"]["tm_revision"])
        self.assertEqual(report["findings"], updated["findings"])

    def test_other_projects_are_not_disclosed_or_counted(self):
        self.write(self.entry(project_id="another-project", stable_identity="private-key"))
        self.assertEqual(0, self.inspect("project_not_found")["summary"]["entries"])
        self.write(self.entry())
        self.assertEqual(1, self.inspect()["summary"]["entries"])

    def test_legitimate_human_replacement_does_not_invalidate_cutover_counts(self):
        legacy = self.root / "old.json"
        legacy.write_text("{}")
        self.write(self.entry(origin="legacy", classification="legacy_clean", is_formal=False,
                              human_authored=False, review_state="unreviewed"))
        with SQLiteTranslationMemory(self.db) as tm:
            tm.record_sync(legacy, sha256(legacy.read_bytes()).hexdigest(), 1)
            tm.switch_authority(
                write_baseline(self.root / "a.json", "behavior_baseline", project_id="demo"),
                write_baseline(self.root / "b.json", "data_baseline", project_id="demo"),
                legacy_source=legacy, project_id="demo",
            )
        self.assertEqual(1, self.inspect()["summary"]["legacy"])
        self.write(self.entry())
        report = self.inspect()
        self.assertTrue(report["storage"]["authoritative"])
        self.assertEqual(0, report["summary"]["legacy"])
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("UPDATE legacy_sync SET imported_count=2")
        self.inspect("authority_metadata_invalid")


class DomainTests(StoreCase):
    def test_null_primary_keys_can_repeat_in_a_damaged_store(self):
        self.write(self.entry())
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("UPDATE tm_entries SET stable_identity=NULL")
            db.execute("INSERT INTO tm_entries SELECT * FROM tm_entries")
        codes = ("identity_mismatch", "coordinate_collision")
        first = self.inspect(*codes)
        self.assertEqual(3, len(first["findings"]))
        self.assertEqual(first, self.inspect(*codes))

    def test_inventory_is_complete_when_finding_examples_are_bounded(self):
        with SQLiteTranslationMemory(self.db) as tm:
            for i in range(103):
                unit = replace(self.unit, logical_key=f"cell-{i}")
                tm.upsert(replace(TMSeedImporter.reviewed_entry(unit, "ok"), translation=""))
        report = self.inspect("unusable_formal", scope="tm")
        self.assertEqual((103, 103, 3), tuple(report["summary"][k]
                                             for k in ("entries", "findings", "omitted_findings")))
        self.assertEqual(100, len(report["findings"]))
        self.assertEqual(report, self.inspect("unusable_formal", scope="tm"))

    def test_multiple_independent_findings_have_stable_ids_without_text(self):
        self.write(self.entry(stable_identity="private-key", source_fingerprint="bad", translation="  "))
        codes = ("identity_mismatch", "source_fingerprint_mismatch", "unusable_formal")
        report = self.inspect(*codes)
        self.assertEqual(report, self.inspect(*codes))
        self.write(self.entry(logical_key="another"))
        changed = self.inspect(*codes)
        self.assertNotEqual(report["subject"]["tm_revision"], changed["subject"]["tm_revision"])
        self.assertTrue({f["finding_id"] for f in report["findings"]} <=
                        {f["finding_id"] for f in changed["findings"]})

    def test_canonical_collision_is_distinct_from_revisions_and_shadow_debt(self):
        self.write(self.entry(), self.entry(stable_identity="private-key", source_text="Other"))
        self.inspect("identity_mismatch", "coordinate_collision", "source_fingerprint_mismatch")
        self.db.unlink()
        self.write(self.entry(origin="legacy", classification="legacy_quarantined", is_formal=False,
                              review_state="quarantined", quality_state="failed", translation="", human_authored=False))
        summary = self.inspect()["summary"]
        self.assertEqual((1, 1, 1), (summary["legacy"], summary["quarantined"], summary["shadow"]))
        self.write(self.entry(origin="legacy", classification="legacy_clean", quality_state="failed",
                              review_state="quarantined", is_formal=False, human_authored=False))
        self.inspect("legacy_state_conflict", "unusable_shadow")

    def test_remote_protection_and_machine_provenance_follow_their_writers(self):
        policy = ParaTranzStagePolicy()
        for stage in (-1, 0, 1, 2, 3, 5, 9):
            self.db.unlink(missing_ok=True)
            remote = policy.to_tm_entry(replace(self.unit, metadata={"stage": stage}, translation="value"))
            self.write(remote)
            self.inspect()
        self.write(replace(remote, human_authored=False))
        self.inspect("authority_conflict")
        self.db.unlink()
        self.write(self.entry(origin="machine", human_authored=False, review_state="unreviewed"))
        self.inspect("missing_provenance")
        self.write(self.entry(origin="machine", review_state="unreviewed", human_authored=False,
                              run_id="run-1", model="synthetic"))
        self.inspect()

    def test_linked_debt_counts_do_not_accept_or_recheck_quality(self):
        self.write(self.entry())  # Deliberately lacks the source's printf token.
        path = self.root / "debt.json"
        self.config.quality_gate.legacy_debt_baseline = path
        self.inspect("debt_unavailable")
        path.write_text(json.dumps({"schema_version": 2, "accepted": [
            self.unit.stable_identity + "::issue::first", self.unit.stable_identity + "::issue::second",
            "missing::issue::third"]}))
        with patch("localizer.application.local_build.LocalBuildPipeline.inspect_unit", side_effect=AssertionError):
            linked = self.inspect()["summary"]["accepted_debt"]
            self.assertEqual(dict(keys=3, linked_keys=2, linked_coordinates=1), linked)


class LifecycleTests(StoreCase):
    def test_retired_only_version_and_current_exact_rejection(self):
        self.write(self.entry(), TMSeedImporter.reviewed_entry(replace(self.unit, source_text="new"), "text"))
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("DELETE FROM tm_entries")
        retired = self.inspect()
        self.assertEqual(1, retired["summary"]["history_hits"])
        self.assertEqual(0, retired["correlation"]["matched_entries"])
        self.write(self.entry(origin="legacy", classification="legacy_quarantined", is_formal=False,
                              review_state="quarantined", quality_state="failed", translation="", human_authored=False))
        report = self.inspect()
        self.assertEqual(1, report["summary"]["history"])
        self.assertEqual(0, report["summary"]["history_hits"])

    def test_shared_coordinate_with_distinct_versions_and_damaged_history(self):
        self.write(self.entry(), TMSeedImporter.reviewed_entry(replace(self.unit, source_text="new"), "text"))
        second = self.root / "second"
        second.mkdir()
        (second / self.resource.name).write_text(self.resource.read_text().replace("Start %s", "third"))
        self.config.paths.sources = {"preview": self.source, "release": second}
        self.config.paths.default_variant = "preview"
        report = self.inspect("stale_formal", scope="all")
        self.assertEqual(1, report["summary"]["history_hits"])
        self.assertEqual({"release"}, set(report["findings"][0]["evidence"]["current_fingerprints"]))
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("UPDATE tm_source_history SET source_text='broken'")
        damaged = self.inspect("source_fingerprint_mismatch", "stale_formal", scope="all")
        self.assertEqual(0, damaged["summary"]["history_hits"])
        self.assertEqual("tm_source_history", damaged["findings"][0]["subject"]["table"])
        self.assertEqual(1, damaged["summary"]["stale_formal"])
        self.assertEqual({"preview", "release"}, set(damaged["findings"][1]["evidence"]["current_fingerprints"]))

    def test_changed_source_and_history_match_agree_with_retirement_policy(self):
        self.write(self.entry())
        updated = replace(self.unit, source_text="Changed")
        self.resource.write_text(self.resource.read_text().replace("Start %s", "Changed"))
        self.assertEqual(1, self.inspect("stale_formal")["summary"]["stale_formal"])
        self.write(TMSeedImporter.reviewed_entry(updated, "Changed translation"))
        self.resource.write_text(self.resource.read_text().replace("Changed", "Start %s"))
        report = self.inspect()
        self.assertEqual((1, 1, 0), tuple(report["summary"][k] for k in ("history", "history_hits", "stale_formal")))
        with SQLiteTranslationMemory(self.db) as tm, tm.transaction() as db:
            db.execute("UPDATE tm_source_history SET quality_state='failed'")
        self.inspect("unusable_formal", "stale_formal", "authority_conflict")

    def test_multiple_variants_partial_inventory_and_tm_only(self):
        self.write(self.entry())
        second = self.root / "second"
        self.config.paths.sources = {"a": self.source, "b": second}
        self.config.paths.default_variant = "a"
        self.resource.write_text(self.resource.read_text().replace('"start"', '"other"'))
        self.assertIsNone(self.inspect()["summary"]["unreachable"])
        self.assertIsNone(self.inspect("snapshot_incomplete", scope="all")["summary"]["unreachable"])
        second.mkdir()
        resource = second / self.resource.name
        resource.write_text(self.resource.read_text().replace('"other"', '"start"'))
        self.assertEqual(0, self.inspect(scope="all")["summary"]["unreachable"])
        resource.write_bytes(self.resource.read_bytes())
        report = self.inspect("unseen_coordinates", scope="all")
        self.assertEqual(1, report["summary"]["unreachable"])
        resource.write_text("{")
        self.inspect("snapshot_incomplete", scope="all")
        with patch("localizer.application.tm_lifecycle.inspect_resources") as scan:
            self.assertIsNone(self.inspect(scope="tm")["subject"]["project_snapshot"])
            scan.assert_not_called()

    def test_an_empty_source_or_ignored_files_cannot_establish_absence(self):
        self.write(self.entry())
        self.resource.unlink()
        report = self.inspect("snapshot_incomplete")
        self.assertIsNone(report["summary"]["unreachable"])
        self.assertIsNone(report["summary"]["stale_formal"])
        self.resource.write_text("[]")
        self.inspect("snapshot_incomplete")


class CommandTests(StoreCase):
    def test_report_is_reproducible_offline_and_existing_files_are_protected(self):
        self.write(self.entry())
        args = ["tm", "audit", str(self.path)]
        target = self.config.paths.workspace / "reports" / "tm-audit.json"
        with patch("localizer.config.loader.load_dotenv_files", side_effect=AssertionError):
            first = CliRunner().invoke(app, args)
            self.assertEqual(0, first.exit_code, first.output)
            self.assertEqual(json.loads(first.output), json.loads(target.read_bytes()))
            before = self.before()
            for path in (self.db, self.path, self.resource, self.resource.parent / "also.json"):
                response = CliRunner().invoke(app, args + ["--report", str(path)])
                self.assertEqual(2, response.exit_code, response.output)
            repeat = CliRunner().invoke(app, args + ["--stdout"])
            self.assertEqual(first.output, repeat.output)
            self.assertEqual(before, self.before())

    def test_missing_tm_is_a_diagnostic_exit_not_an_empty_success(self):
        result = CliRunner().invoke(app, ["tm", "audit", str(self.path), "--scope", "tm", "--stdout"])
        self.assertEqual(1, result.exit_code, result.output)
        self.assertIn("store_missing", json.loads(result.output)["summary"]["findings_by_code"])
        self.assertFalse(self.db.exists())
