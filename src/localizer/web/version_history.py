"""Suggest the new-task version from the current collector's persisted run history."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from localizer.config.models import ProjectConfig, validate_game_version


def _increment_version(value: object) -> str | None:
    if not isinstance(value, (str, int)):
        return None
    try:
        version = validate_game_version(str(value))
        suffix = re.search(r"[0-9]+$", version)
        if suffix is None:
            return None
        digits = suffix.group()
        next_digits = str(int(digits) + 1).zfill(len(digits))
        return validate_game_version(version[:suffix.start()] + next_digits)
    except ValueError:
        return None


def _recorded_at(*values: object) -> datetime:
    for value in values:
        if isinstance(value, str):
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def suggested_game_version(config: ProjectConfig, runs: Iterable[dict]) -> str:
    # The caller already collected only this variant's workspace and output.
    # An old run may be republished today, so prefer its original creation time.
    latest = None
    suggestion = config.project.game_version
    for run in runs:
        task = run.get("task") or {}
        artifact = run.get("artifact") or {}
        manifest = artifact.get("metadata") or {}
        release = manifest.get("release")
        if not isinstance(release, dict):
            release = {}
        project_ids = (task.get("project_id"), manifest.get("project_id"))
        if any(project_id and project_id != config.project.id for project_id in project_ids):
            continue
        if task.get("variant") and task["variant"] != config.active_variant:
            continue
        release_env = task.get("release_env")
        if release_env and release_env != config.build.compatibility_metadata.env:
            continue
        release_variants = (task.get("release_variant"), release.get("variant"))
        if any(variant and variant != config.build.variant for variant in release_variants):
            continue
        # Older single-source snapshots have no release identity. If two service
        # configurations share a workspace, the recorded source can disambiguate them.
        if not config.active_variant and not release_env and not any(release_variants):
            source = task.get("source_path")
            if isinstance(source, str) and config.paths.source:
                path = Path(source)
                if path.is_absolute() and not path.is_relative_to(config.paths.source):
                    continue
        values = (task.get("version"), release.get("version"), manifest.get("game_version"))
        for value in values:
            candidate = _increment_version(value)
            if candidate is not None:
                break
        else:
            continue
        stamp = _recorded_at(task.get("created_at"), artifact.get("created_at"), run.get("updated_at"))
        key = (stamp, run.get("run_id") or "")
        if latest is None or key > latest:
            latest, suggestion = key, candidate
    return suggestion
