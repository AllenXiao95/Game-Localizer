"""Shared fields for CLI summaries, task snapshots and dashboard reports."""
from __future__ import annotations


def _run_counts(result, *, units_key: str = "units") -> dict:
    return {
        units_key: result.extracted_units,
        "tm_hits": result.tm_hits,
        "machine_successes": result.machine_successes,
        "failed_units": result.failed_units,
    }


def _bundle_paths(build) -> dict:
    return {
        "artifact": str(build.bundle.artifact) if build.bundle else None,
        "manifest": str(build.bundle.manifest) if build.bundle else None,
    }


def _issue_context(issue: dict) -> dict:
    # Old reports omit provenance. Both views must retain the same debt identity.
    return {
        "relative_path": issue.get("relative_path"),
        "stable_identity": issue.get("stable_identity"),
        "details": issue.get("details") or {},
        "provenance": issue.get("provenance", "unknown"),
    }
