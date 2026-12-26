"""Public, deterministic TM maintenance report. No application or storage dependencies."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json


SCHEMA_VERSION = 1
# Bound output for damaged stores without concealing how many checks failed.
EXAMPLES_PER_CODE = 100


def digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(raw.encode("utf-8")).hexdigest()


class AuditReport:
    """Finding identity follows the subject, not a timestamp, row position or current severity."""

    def __init__(self, project_id: str, variant: str, scope: str):
        self.subject = dict(project_id=project_id, variant=variant, scope=scope,
                            tm_revision=None, project_snapshot=None)
        self.storage = dict(status="unavailable", integrity="not_checked", backup="not_checked",
                            schema_version=None, authoritative=None)
        self.correlation = dict(status="disabled" if scope == "tm" else "not_checked", variants=[])
        # Null means that evidence was unavailable. In particular a missing DB is not an empty TM.
        self.summary = dict(entries=None, history=None, formal=None, shadow=None, quarantined=None,
                            legacy=None, by_origin=None, by_review_state=None, by_classification=None,
                            stale_formal=None, history_hits=None, unreachable=None)
        self._findings = []
        self._codes = Counter()
        self._levels = Counter()

    def add(self, scope: str, code: str, *, subject=None, evidence=None, severity="error",
            action="inspect_store", repair_possible=False, dimension=""):
        self._codes[code] += 1
        self._levels[severity] += 1
        if self._codes[code] > EXAMPLES_PER_CODE:
            return
        subject = subject or {}
        key = [self.subject["project_id"], scope, code, dimension, subject.get("table"),
               subject.get("stable_identity")]
        if subject.get("table") == "tm_source_history":
            key.append(subject.get("source_fingerprint"))
        if scope == "lifecycle_drift":
            key.extend((self.subject["scope"], self.subject["variant"]))
        self._findings.append(dict(
            schema_version=SCHEMA_VERSION, finding_id=digest(key), code=code, severity=severity,
            scope=scope, subject=subject, evidence=evidence or {}, next_action=action,
            repair_possible=repair_possible,
        ))

    def result(self) -> dict:
        rank = {"error": 0, "warning": 1, "info": 2}
        findings = sorted(self._findings, key=lambda f: (rank[f["severity"]], f["code"], f["finding_id"]))
        count = sum(self._codes.values())
        summary = dict(self.summary, findings=count, findings_by_severity=dict(sorted(self._levels.items())),
                       findings_by_code=dict(sorted(self._codes.items())),
                       omitted_findings=count - len(findings))
        return dict(schema_version=SCHEMA_VERSION, kind="tm-audit", subject=self.subject,
                    storage=self.storage, correlation=self.correlation, summary=summary, findings=findings)
