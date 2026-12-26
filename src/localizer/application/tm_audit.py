"""Opt-in diagnostics for durable TM state. No provider, review or release actions."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from hashlib import sha256
import re
import sqlite3

from localizer.adapters.storage.sqlite_tm import HUMAN_REVIEW_FIELDS, SQLiteTranslationMemory
from localizer.adapters.storage.tm_snapshot import SnapshotError, audit_snapshot, inspect_schema
from localizer.application.paratranz_sync import ParaTranzStagePolicy, VALID_STAGES
from localizer.application.quality_gate import LegacyDebtBaseline
from localizer.application.tm_lifecycle import ProjectEvidence
from localizer.config.models import ProjectConfig
from localizer.domain.tm_audit import AuditReport, digest
from localizer.domain.translation_unit import TranslationUnit


_HEX = re.compile(r"[0-9a-f]{64}")
_LEGACY = {"legacy_clean", "legacy_suspect", "legacy_quarantined", "legacy_unknown"}
_ORIGINS = {"human", "machine", "legacy", "paratranz"}
_REVIEW = {"untranslated", "unreviewed", "suspect", "quarantined", "checked", "reviewed", "locked", "hidden"}
_CUTOVER = ("behavior_baseline_sha256", "data_baseline_sha256", "switched_at", "legacy_sync_sources",
            "legacy_rows_at_switch", "legacy_rows_declared", "legacy_rows_reconciled_against")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _hash(value):
    return isinstance(value, str) and bool(_HEX.fullmatch(value))


def _authority(db, report):
    keys = ("authoritative", "schema_version", *_CUTOVER)
    marks = ", ".join("?" for _ in keys)
    raw = dict(db.execute(f"SELECT key, value FROM metadata WHERE key IN ({marks})", keys))
    metadata = sha256(digest({k: str(raw.get(k)) for k in keys}).encode("ascii"))
    pending = 0
    for key, value in db.execute("SELECT key, value FROM metadata WHERE key GLOB 'pending_review_*' ORDER BY key"):
        metadata.update(digest([key, repr(value)]).encode("ascii"))
        pending += 1
    report.storage["pending_reviews"] = pending
    if pending:
        # Only observe the journal marker. Recovery belongs to Review and can write.
        report.add("storage", "pending_review", severity="warning", action="check_review",
                   evidence={"batches": pending})
    sources, declared, valid_sync = 0, 0, True
    for row in db.execute("SELECT * FROM legacy_sync ORDER BY source_path"):
        metadata.update(digest([repr(field) for field in row]).encode("ascii"))
        sources += 1
        count = row["imported_count"]
        if isinstance(count, int) and count >= 0 and _hash(row["source_hash"]) and _text(row["source_path"]):
            declared += count
        else:
            valid_sync = False
    enabled = raw.get("authoritative")
    if enabled in ("true", "false"):
        report.storage["authoritative"] = enabled == "true"
    problems = []
    if enabled == "true":
        problems.extend(key for key in _CUTOVER[:2] if not _hash(raw.get(key)))
        try:
            datetime.fromisoformat(raw.get("switched_at", ""))
        except (ValueError, TypeError):
            problems.append("switched_at")
        for key in _CUTOVER[3:]:
            value = raw.get(key)
            if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}", value):
                problems.append(key)
        if not problems:
            # Counts at cutover are historical. Later human replacements can
            # legitimately reduce today's inventory of legacy rows.
            if (not valid_sync or not sources or not declared or int(raw["legacy_sync_sources"]) != sources
                    or int(raw["legacy_rows_declared"]) != declared
                    or raw["legacy_rows_at_switch"] != raw["legacy_rows_reconciled_against"]):
                problems.append("legacy_sync")
    elif enabled != "false" or any(key in raw for key in _CUTOVER):
        problems.append("authoritative")
    if problems:
        report.add("storage", "authority_metadata_invalid", evidence={"fields": problems}, action="check_authority")
    return metadata.hexdigest()


def _check_authority(row, unit, subject, report):
    origin, stage = row["origin"], row["stage"]
    formal, human = row["is_formal"], row["human_authored"]
    review, quality = row["review_state"], row["quality_state"]
    classification = row["classification"]
    history = subject["table"] == "tm_source_history"
    missing, conflicts = [], []
    if formal not in (0, 1) or (history and formal != 1):
        conflicts.append("is_formal")
    if human not in (0, 1):
        conflicts.append("human_authored")
    if review not in _REVIEW:
        conflicts.append("review_state")
    if quality not in ("passed", "candidate", "failed"):
        conflicts.append("quality_state")
    if origin != "paratranz" and stage is not None:
        conflicts.append("stage")
    if origin == "human":
        conflicts.extend(key for key, expected in HUMAN_REVIEW_FIELDS.items() if row[key] != expected)
    elif origin == "paratranz":
        if stage not in VALID_STAGES:
            missing.append("stage")
        else:
            expected = ParaTranzStagePolicy().to_tm_entry(unit)
            conflicts.extend(k for k in HUMAN_REVIEW_FIELDS if row[k] != getattr(expected, k))
    elif origin == "machine":
        if human:
            conflicts.append("human_authored")
        if review != "unreviewed":
            conflicts.append("review_state")
        if formal:
            missing.extend(k for k in ("run_id", "model") if not _text(row[k]))
    elif origin == "legacy":
        held = classification in ("legacy_quarantined", "legacy_unknown")
        if not human and review in ("checked", "reviewed", "locked"):
            conflicts.append("human_authored")
        if (classification not in _LEGACY or held != (review == "quarantined")
                or (held and (formal or quality == "passed"))
                or (classification == "legacy_clean" and (quality != "passed" or review == "suspect"))
                or (classification == "legacy_suspect" and review != "suspect")):
            report.add("tm_invariant", "legacy_state_conflict", subject=subject, action="check_migration")
    else:
        missing.append("origin")
    if not _text(row["match_scope"]):
        missing.append("match_scope")
    if origin == "machine" and classification != "native":
        conflicts.append("classification")
    if (formal or history or classification == "legacy_clean") and (
            not _text(row["translation"]) or quality != "passed" or not SQLiteTranslationMemory._usable(row)):
        report.add("tm_invariant", "unusable_formal" if formal or history else "unusable_shadow",
                   subject=subject, evidence={"blank": not _text(row["translation"]), "passed": quality == "passed"},
                   action="review_entry", repair_possible=True)
    if conflicts:
        report.add("tm_invariant", "authority_conflict", subject=subject,
                   evidence={"fields": sorted(set(conflicts))}, action="check_authority")
    if missing:
        report.add("tm_invariant", "missing_provenance", subject=subject, severity="warning",
                   evidence={"fields": missing}, action="check_provenance")


def _check_row(row, table, config, report, seen, null_ids):
    # Only hashes and known field names leave the service. A logical key can
    # itself be source text (for instance a Gettext msgid).
    key, fp = row["stable_identity"], row["source_fingerprint"]
    try:
        revision = SQLiteTranslationMemory.row_revision_token(row)
    except (ValueError, TypeError):
        revision = digest([(k, repr(v)) for k, v in sorted(row.items())])
    identity = key if _hash(key) else digest(repr(key))
    if key is None:
        # SQLite permits NULL in a non-integer PRIMARY KEY on rowid tables.
        fields = tuple(repr(row[k]) for k in ("adapter_id", "relative_path", "logical_key"))
        null_ids[fields] += 1
        identity = digest([fields, null_ids[fields]])
    subject = dict(table=table, stable_identity=identity,
                   source_fingerprint=fp if _hash(fp) else digest(repr(fp)), row_revision=revision)
    try:
        if not all(isinstance(row[k], str) for k in (
                "project_id", "adapter_id", "relative_path", "logical_key", "source_text", "translation")):
            raise ValueError("Invalid row fields")
        unit = TranslationUnit(
            row["project_id"], row["adapter_id"], row["relative_path"], row["logical_key"],
            row["source_text"], config.languages.source, config.languages.target,
            translation=row["translation"], metadata={"stage": row["stage"]},
        )
    except ValueError:
        report.add("tm_invariant", "row_invalid", subject=subject, action="review_entry")
        return subject, None

    coordinate = (unit.stable_identity, fp if table == "tm_source_history" else None)
    if coordinate in seen:
        report.add("tm_invariant", "coordinate_collision", subject=subject,
                   evidence={"canonical_identity": unit.stable_identity, "other_identity": seen[coordinate]},
                   action="check_authority")
    seen.setdefault(coordinate, subject["stable_identity"])
    valid = True
    for actual, expected, code in ((key, unit.stable_identity, "identity_mismatch"),
                                   (fp, unit.source_fingerprint, "source_fingerprint_mismatch")):
        if actual != expected:
            valid = False
            report.add("tm_invariant", code, subject=subject, evidence={"expected": expected},
                       action="review_entry")
    _check_authority(row, unit, subject, report)
    return subject, unit if valid else None


def _debt(config, report):
    path = config.quality_gate.legacy_debt_baseline
    if path is None:
        return Counter()
    try:
        if not path.is_file():
            raise ValueError("Missing baseline")
        baseline = LegacyDebtBaseline.load(path)
    except (OSError, ValueError, RecursionError):
        report.add("storage", "debt_unavailable", severity="warning", action="check_baseline")
        return Counter()
    # Keys establish a coordinate link only. Current QA applicability requires a new run.
    links = Counter(key.partition("::")[0] for key in baseline.accepted)
    report.summary["accepted_debt"] = dict(keys=len(baseline.accepted), linked_keys=0, linked_coordinates=0)
    report.subject["debt_revision"] = digest(sorted(baseline.accepted))
    return links


def _inspect(db, config, report):
    if not inspect_schema(db, report):
        return
    version = sha256(_authority(db, report).encode("ascii"))
    project = ProjectEvidence(config, report)
    summary = report.summary
    summary.update(entries=0, formal=0, shadow=0, legacy=0, quarantined=0, human_authored=0)
    debt = _debt(config, report)
    origins, reviews, classes = Counter(), Counter(), Counter()
    tables = ["tm_entries"]
    if report.storage["history_available"]:
        tables.insert(0, "tm_source_history")
        summary["history"] = 0
    for table in tables:
        seen = {}
        null_ids = Counter()
        version.update(table.encode("ascii"))
        rows = db.execute(f"SELECT * FROM {table} WHERE project_id = ? ORDER BY stable_identity, source_fingerprint",
                          (config.project.id,))
        for raw in rows:
            row = dict(raw)
            subject, unit = _check_row(row, table, config, report, seen, null_ids)
            version.update(subject["row_revision"].encode("ascii"))
            if table == "tm_source_history":
                summary["history"] += 1
                if (unit and row["is_formal"] == 1 and _text(row["translation"])
                        and row["quality_state"] == "passed" and SQLiteTranslationMemory._usable(row)):
                    project.archive(unit)
                continue
            summary["entries"] += 1
            formal = row["is_formal"] == 1
            summary["formal" if formal else "shadow"] += 1
            summary["human_authored"] += int(row["human_authored"] == 1)
            summary["legacy"] += int(row["origin"] == "legacy")
            summary["quarantined"] += int(row["review_state"] == "quarantined")
            origins[row["origin"] if row["origin"] in _ORIGINS else "unknown"] += 1
            reviews[row["review_state"] if row["review_state"] in _REVIEW else "unknown"] += 1
            name = row["classification"]
            classes[name if name in _LEGACY or name in ("native", "paratranz") else "unknown"] += 1
            if unit:
                project.observe(unit, subject, formal=formal, legacy=row["origin"] == "legacy")
                if debt[unit.stable_identity]:
                    summary["accepted_debt"]["linked_coordinates"] += 1
                    summary["accepted_debt"]["linked_keys"] += debt[unit.stable_identity]
    report.subject["tm_revision"] = version.hexdigest()
    summary.update(by_origin=dict(origins), by_review_state=dict(reviews), by_classification=dict(classes))
    if not summary["entries"] and not summary["history"] and db.execute(
            "SELECT 1 FROM tm_entries LIMIT 1").fetchone():
        report.add("storage", "project_not_found", severity="warning", action="check_scope")
    project.finish()


def audit_tm(config: ProjectConfig, *, scope: str = "active") -> dict:
    """Inspect the configured project only. No loading .env, TM initialization or schema migration."""
    if scope not in ("active", "all", "tm"):
        raise ValueError("Expected audit scope active, all or tm")
    if scope == "active" and not config.active_variant:
        config = config.for_variant()
    report = AuditReport(config.project.id, config.active_variant if scope == "active" else "", scope)
    try:
        with audit_snapshot(config.tm.database, report) as db:
            _inspect(db, config, report)
    except (SnapshotError, OSError, sqlite3.Error) as exc:
        code = str(exc) if isinstance(exc, SnapshotError) else "store_unreadable"
        if report.storage["status"] == "readable":
            # An interrupted SQL scan cannot support partial row counts.
            report = AuditReport(config.project.id, report.subject["variant"], scope)
        actions = {"snapshot_unstable": "retry_snapshot", "schema_unsupported": "check_schema",
                   "schema_mismatch": "check_schema"}
        report.add("storage", code, action=actions.get(code, "inspect_store"))
    return report.result()
