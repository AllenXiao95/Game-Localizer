"""Review existing game text against the real translation plan before seeding TM."""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Optional, Sequence
from uuid import uuid4

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMEntry
from localizer.application.local_build import LocalBuildPipeline
from localizer.application.project_runner import ProjectRunner
from localizer.application.translation_plan import TranslationPlan
from localizer.config.models import ProjectConfig
from localizer.domain.translation_unit import TranslationUnit
from localizer.migrations.tm_seed import TMSeedImporter, TMSeedLoader, backup_tm


def _coordinate(unit: TranslationUnit) -> tuple[str, str, str]:
    return unit.adapter_id, unit.relative_path, unit.logical_key


@dataclass(frozen=True)
class OnboardingReview:
    summary: dict
    rows: list[dict]
    entries: tuple[TMEntry, ...]

    def as_dict(self) -> dict:
        return {**self.summary, "rows": self.rows}

    def template(self) -> dict:
        """Only editable coordinates. Never export a TM hit as a new translation."""
        if self.summary["input"] != "resources":
            raise ValueError("generate the template from resources without --seed")
        fields = ("adapter_id", "relative_path", "logical_key", "source_text", "context")
        return {
            "schema_version": 1,
            "entries": [
                {**{key: row[key] for key in fields}, "translation": ""}
                for row in self.rows
                if row["status"] in {"candidate", "pending", "blocked"} and row["source_text"].strip()
            ],
        }


class TMOnboarding:
    """Only confirmed, validated and currently unoccupied coordinates can be inserted."""

    def __init__(self, config: ProjectConfig) -> None:
        self.config = config
        self.runner = ProjectRunner(config)
        self.loader = TMSeedLoader(
            project_id=config.project.id,
            source_locale=config.languages.source,
            target_locale=config.languages.target,
            adapter_ids=(adapter.type for adapter in config.resources.adapters),
        )

    def preview(self, seed: Optional[Sequence[TranslationUnit]] = None) -> OnboardingReview:
        with SQLiteTranslationMemory(self.config.tm.database, read_only=True) as tm:
            # Scope matches, current rows and protection state must describe one snapshot.
            tm.connection.execute("BEGIN")
            return self._inspect(tm, seed)

    def _inspect(self, tm, seed) -> OnboardingReview:
        plan, qa = self.runner.plan_for_review(tm)
        units = [unit for resource in plan.resources for unit in resource.units]
        by_coordinate = {_coordinate(unit): unit for unit in units}
        inputs = units if seed is None else seed
        counts = Counter(_coordinate(unit) for unit in inputs)
        current = tm.rows_for([unit.stable_identity for unit in units])
        rows, entries = [], []
        digest = sha256()
        for item in inputs:
            coordinate = _coordinate(item)
            unit = by_coordinate.get(coordinate)
            before = current.get(unit.stable_identity) if unit else None
            row = self._decision(
                item, unit, plan, before, qa, duplicate=counts[coordinate] > 1,
                external=seed is not None,
            )
            rows.append(row)
            if unit and unit.stable_identity in plan.decisions:
                row["decision"] = plan.decisions[unit.stable_identity].as_dict()
            if row["status"] == "candidate":
                entries.append(TMSeedImporter.reviewed_entry(unit, row["translation"]))
            # Bind raw inputs too, even if a rule normalizes them to identical text.
            digest.update(json.dumps(
                [row, item.translation, item.context, before], sort_keys=True, ensure_ascii=False
            ).encode("utf-8"))

        summary = {
            "schema_version": 1,
            "project_id": self.config.project.id,
            "variant": self.config.active_variant,
            "source": str(self.config.paths.source),
            "source_locale": self.config.languages.source,
            "target_locale": self.config.languages.target,
            "input": "resources" if seed is None else "seed",
            "plan": plan.as_dict(),
            "total": len(rows),
            "counts": dict(Counter(row["status"] for row in rows)),
            "issue_counts": dict(Counter(code for row in rows for code in row["issues"])),
        }
        digest.update(json.dumps(summary, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        summary["fingerprint"] = digest.hexdigest()
        summary["can_apply"] = bool(entries) and not summary["counts"].get("blocked")
        return OnboardingReview(summary, rows, tuple(entries))

    @staticmethod
    def _decision(
        item: TranslationUnit, unit: Optional[TranslationUnit], plan: TranslationPlan,
        before: Optional[dict], qa: LocalBuildPipeline, *, duplicate: bool, external: bool,
    ) -> dict:
        identity = item.stable_identity
        scope = plan.provenance.get(identity)
        translation = item.translation or ""
        row = {
            "adapter_id": item.adapter_id,
            "relative_path": item.relative_path,
            "logical_key": item.logical_key,
            "source_text": item.source_text,
            "context": unit.context if unit else item.context,
            "translation": translation,
            "scope": scope,
            "issues": [],
            "status": "blocked",
        }
        if duplicate:
            row["issues"] = ["duplicate_coordinate"]
        elif unit is None or unit.stable_identity != identity:
            row["issues"] = ["unknown_coordinate"]
        elif unit.source_fingerprint != item.source_fingerprint:
            row["issues"] = ["stale_source"]
            row["current_source"] = unit.source_text
        elif identity in plan.filtered:
            row["filter_rule"] = plan.filtered[identity]
            if external and translation.strip():
                row["issues"] = ["filtered_coordinate"]
            else:
                row["status"] = "filtered"
        elif scope and scope != "embedded":
            row["current_translation"] = plan.translations[identity]
            row["status"] = "covered"
            if translation.strip() and translation != row["current_translation"]:
                # Repeating a reviewed import compares the same text we would store.
                normalized = qa.inspect_unit(unit, translation, "human").text
                if normalized == row["current_translation"]:
                    row.update(translation=normalized, original_translation=translation)
                else:
                    row["status"] = "conflict"
        elif not external and plan.withheld.get(identity) == "stale_embedded":
            row.update(status="protected", issues=["stale_embedded"])
            if before:
                row.update(current_translation=before["translation"], current_source=before["source_text"])
        elif before:
            # Includes stale formals, non-formal human work and protected remote rows.
            row.update(
                status="protected", current_translation=before["translation"],
                current_source=before["source_text"], scope=before["review_state"],
            )
        elif unit.metadata.get("seed_protection"):
            row.update(status="protected", scope=unit.metadata["seed_protection"])
        elif not unit.source_text.strip():
            row["issues"] = ["empty_source"]
        elif not translation.strip():
            row["status"] = "pending"
        else:
            inspection = qa.inspect_unit(unit, translation, "human")
            row["issues"] = [r.code for r in inspection.records if r.severity == "error"]
            if not external and unit.metadata.get("embedded_review_blocker"):
                row["issues"].append(unit.metadata["embedded_review_blocker"])
            if not row["issues"]:
                row.update(status="candidate", translation=inspection.text)
                if inspection.text != translation:
                    row["original_translation"] = translation
                if external and unit.translation and unit.translation != inspection.text:
                    row["embedded_translation"] = unit.translation
        return row

    def apply(
        self, seed: Optional[Sequence[TranslationUnit]] = None, *,
        fingerprint: str, accepted_by: str,
    ) -> dict:
        if not isinstance(accepted_by, str) or not accepted_by.strip() or len(accepted_by) > 128:
            raise ValueError("--accepted-by is required to attest reviewed translations")
        if not fingerprint:
            raise ValueError("--fingerprint from a fresh preview is required")
        review = self.preview(seed)
        self._verify(review, fingerprint)
        path = self.config.tm.database
        existed = path.is_file()
        receipt_id = uuid4().hex
        with SQLiteTranslationMemory(path) as tm:
            def confirm() -> dict:
                # Under BEGIN IMMEDIATE, re-plan even cross-coordinate and history hits.
                self._verify(self._inspect(tm, seed), fingerprint)
                backup = None
                if existed or tm.connection.execute("SELECT 1 FROM tm_entries LIMIT 1").fetchone():
                    target = path.parent / "backups" / f"tm-before-onboard-{receipt_id}.sqlite3"
                    backup = str(backup_tm(path, target))
                return {
                    "receipt_id": receipt_id,
                    "accepted_by": accepted_by.strip(),
                    "accepted_at": datetime.now(timezone.utc).isoformat(),
                    "project_id": self.config.project.id,
                    "variant": self.config.active_variant,
                    "input": review.summary["input"],
                    "fingerprint": fingerprint,
                    "backup": backup,
                }

            return tm.insert_reviewed_seed(review.entries, confirm=confirm)

    @staticmethod
    def _verify(review: OnboardingReview, fingerprint: str) -> None:
        if review.summary["fingerprint"] != fingerprint:
            raise ValueError("resources, rules, seed or TM changed, inspect again")
        if not review.summary["can_apply"]:
            raise ValueError("no candidates or blocking errors, inspect the onboarding report")
