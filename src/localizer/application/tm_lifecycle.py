"""Correlate stored versions with the same adapter inventory used by preflight."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256

from localizer.application.resource_inventory import inspect_resources
from localizer.config.models import ProjectConfig
from localizer.domain.tm_audit import AuditReport, digest


class ProjectEvidence:
    def __init__(self, config: ProjectConfig, report: AuditReport):
        self.report = report
        self.versions = defaultdict(dict)
        self.files = set()
        self.history = defaultdict(set)
        self.unseen = []
        scope = report.subject["scope"]
        if scope == "tm":
            return

        variants = sorted(config.paths.sources) if scope == "all" and config.paths.sources else [config.active_variant]
        complete = True
        for name in variants:
            view = config if name == config.active_variant else config.for_variant(name)
            try:
                state = self._scan(view)
            except Exception:
                # An unavailable mount or a broken third-party adapter must not
                # erase the intrinsic audit or leak its error / resource contents.
                state = dict(variant=name, status="unavailable")
            report.correlation["variants"].append(state)
            complete &= state["status"] == "complete"

        status = "complete" if complete else ("partial" if self.versions else "unavailable")
        report.correlation["status"] = status
        report.subject["project_snapshot"] = digest([
            config.project.id, config.languages.source, config.languages.target, report.correlation["variants"]
        ])
        if not complete:
            report.add("lifecycle_drift", "snapshot_incomplete", severity="warning",
                       evidence={"coverage": status}, action="check_scope")
        if self.versions:
            report.summary.update(stale_formal=0)
            report.correlation["matched_entries"] = 0
        # A single selected client never proves absence in a shared library.
        if complete and len(variants) == max(1, len(config.paths.sources)):
            report.summary["unreachable"] = 0

    def _scan(self, config):
        inventory = inspect_resources(config, strict_scan=True)
        coverage = inventory.coverage
        incomplete = any(coverage[k] for k in (
            "skipped_sections", "ignored_symlinks", "unrecognized_files", "empty_files"
        ))
        units = {}
        files = set()
        for resource in inventory.resources:
            for unit in resource.units:
                key = unit.stable_identity
                if key in units:
                    raise ValueError("ambiguous project snapshot")
                units[key] = unit.source_fingerprint
                files.add((unit.adapter_id, unit.relative_path))
        signature = sha256()
        for identity, fingerprint in sorted(units.items()):
            signature.update((identity + fingerprint).encode("ascii"))
            self.versions[identity][config.active_variant] = fingerprint
        self.files.update(files)
        return dict(variant=config.active_variant, files=len(inventory.resources), units=len(units),
                    fingerprint=signature.hexdigest(), status="partial" if incomplete or not units else "complete")

    def archive(self, unit):
        versions = self.versions.get(unit.stable_identity)
        if versions and unit.source_fingerprint in versions.values():
            self.history[unit.stable_identity].add(unit.source_fingerprint)

    def observe(self, unit, subject, *, formal, legacy):
        summary = self.report.summary
        versions = self.versions.get(unit.stable_identity)
        if not versions:
            # A missing file, a changed include glob or a legacy basename alias
            # cannot prove a deleted coordinate. Only compare inventoried files.
            if (summary["unreachable"] is not None and not legacy
                    and (unit.adapter_id, unit.relative_path) in self.files):
                summary["unreachable"] += 1
                if len(self.unseen) < 5:
                    self.unseen.append(unit.stable_identity)
            return
        self.report.correlation["matched_entries"] += 1
        history = self.history.get(unit.stable_identity)
        if history:
            # A current exact version masks its history even when blocked.
            history.discard(unit.source_fingerprint)
        if not formal:
            return
        stale = {name: fp for name, fp in versions.items()
                 if fp != unit.source_fingerprint and not (history and fp in history)}
        if stale:
            summary["stale_formal"] += 1
            self.report.add("lifecycle_drift", "stale_formal", subject=subject, severity="warning",
                            evidence={"current_fingerprints": stale}, action="review_drift", repair_possible=True)

    def finish(self):
        if self.versions and self.report.storage["history_available"]:
            self.report.summary["history_hits"] = sum(bool(v) for v in self.history.values())
        if self.unseen:
            self.report.add("lifecycle_drift", "unseen_coordinates", severity="info", action="check_scope",
                            evidence={"count": self.report.summary["unreachable"], "examples": self.unseen})
