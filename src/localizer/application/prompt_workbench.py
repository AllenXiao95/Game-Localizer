"""Offline Prompt Workbench. Proposals and evaluations never authorize a write."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp

from localizer.application import eval_cases, quality_eval
from localizer.application.prompt_bundle import baseline_status, bundle_manifest, digest, read_materials
from localizer.application.prompt_lint import decoded_scalars, unsafe
from localizer.application.prompt_proposal import PromptProject, WorkbenchError
from localizer.infrastructure.atomic_io import AtomicIO


def _summary(report: dict) -> dict:
    """Do not persist case text, provenance, references, checks' payloads or judge output."""
    return {key: report[key] for key in ("case_count", "passed_cases", "hard_failures", "failures",
                                         "references", "metrics", "gate_passed")}


def _candidates(content: str, revision: str):
    data = eval_cases.outputs(content)
    # Optionally require an explicit production-side revision on the candidate set.
    if len(data) == 1 and isinstance(data[0], dict) and "bundle_revision" in data[0]:
        if set(data[0]) != {"bundle_revision", "candidates"} or data[0]["bundle_revision"] != revision:
            raise WorkbenchError("Candidate bundle revision mismatch.")
        return data[0]["candidates"], "declared"
    return data, "supplied_by_operator"


def compare(project: PromptProject, proposal: dict, *, cases: list[Path] | str,
            before: Path | str, after: Path | str, suite: str = "dev", reviewer: str | None = None) -> dict:
    """Run both halves through #9 on a single frozen index, including its regression gate."""
    changes = project.replay(proposal)
    try:
        if isinstance(cases, str) and isinstance(before, str) and isinstance(after, str):
            index = eval_cases.case_index(cases, suite)
        elif isinstance(cases, list) and isinstance(before, Path) and isinstance(after, Path):
            if before.samefile(after):
                raise WorkbenchError("Provide separate before and after candidate files.")
            for path in (*cases, before, after):
                for parent in path.resolve().parents:
                    if (parent.parent.name.casefold() == "cases" and parent.name.casefold() in ("dev", "locked")
                            and parent.name.casefold() != suite):
                        raise WorkbenchError("EvalCase directory does not match the requested suite.")
            index = eval_cases.case_index(None, suite, files=cases)
            before, after = eval_cases.read_utf8(before), eval_cases.read_utf8(after)
        else:
            raise WorkbenchError("Use either input files or inline EvalCase and candidate text.")
        language = project.config.languages
        if any((c["source_locale"], c["target_locale"]) != (language.source, language.target)
               for c in index.values()):
            raise WorkbenchError("EvalCase locales do not match the project.")
        if suite == "locked":
            # Only the evaluation boundary sees locked data. Never pass it to scaffold or lint.
            inserted = ["".join(edit["insert"]) for edits in proposal["patches"].values() for edit in edits]
            for name, data in changes.items():
                if name in ("rules", "glossary"):
                    # A JSON or YAML string can represent a reference entirely as Unicode escapes.
                    inserted.extend(decoded_scalars(name, data.decode(), []))
            if isinstance(reviewer, str):
                inserted.append(reviewer)
            answers = {answer for case in index.values() for answer in case.get("references", ())}
            if any(answer in text for text in inserted for answer in answers):
                raise WorkbenchError("A patch contains locked reference material.")
        old, old_origin = _candidates(before, project.manifest["revision"])
        new, new_origin = _candidates(after, proposal["proposed"]["revision"])
        threshold = project.config.tm.review_threshold
        previous = quality_eval.evaluate_index(index, old, suite=suite, review_threshold=threshold)
        current = quality_eval.evaluate_index(index, new, baseline=previous, suite=suite, review_threshold=threshold)
    except WorkbenchError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise WorkbenchError("Invalid cases or candidates. Check the input files with quality-eval.") from None
    evidence = {
        "schema_version": 1, "kind": "prompt-comparison", "proposal_id": proposal["proposal_id"],
        "suite": suite, "fingerprint": current["fingerprint"], "report_version": current["report_version"],
        "before": {**_summary(previous), "bundle_revision": project.manifest["revision"],
                   "candidates": digest(old), "origin": old_origin},
        "after": {**_summary(current), "bundle_revision": proposal["proposed"]["revision"],
                  "candidates": digest(new), "origin": new_origin},
        "comparison": current["comparison"],
        "failed_checks": [f"{row['case_id']}:{row['index']}:{row['assertion']}" for row in current["checks"]
                          if not row["passed"] and row["blocking"]],
        "semantic": current["semantic_review"].get("comparison"),
        "gate_passed": current["gate_passed"],
    }
    return {**evidence, "review_id": digest(evidence)}


@contextmanager
def _decision(project: PromptProject, proposal: dict, reviewer: str):
    if (not isinstance(reviewer, str) or not reviewer.strip() or not reviewer.isprintable()
            or len(reviewer) > 100 or unsafe(reviewer)):
        raise WorkbenchError("An explicit reviewer name is required.")
    root = project.directory
    root.mkdir(parents=True, exist_ok=True)
    if root.resolve() != root:
        raise WorkbenchError("Unsafe workbench directory.")
    # Exclusive creation coordinates both CLI processes and service callers. The marker also
    # prevents an interrupted multi-file installation from masquerading as a valid baseline.
    marker = root / "pending.json"
    try:
        stream = marker.open("x", encoding="ascii")
    except FileExistsError:
        raise WorkbenchError("A decision is pending. Check its backup before retrying.") from None
    try:
        with stream:
            json.dump({"proposal_id": proposal["proposal_id"]}, stream)
        if baseline_status(project.config, project.manifest, deciding=True) != project.baseline:
            raise WorkbenchError("Baseline changed during review.")
        changes = project.replay(proposal)
        _unchanged(project)
        yield {"schema_version": 1, "proposal_id": proposal["proposal_id"], "reviewer": reviewer.strip(),
               "decided_at": datetime.now(timezone.utc).isoformat()}, changes
    except RecoveryRequired:
        raise
    except BaseException:
        marker.unlink()
        raise
    else:
        marker.unlink()


class RecoveryRequired(WorkbenchError):
    pass


def _unchanged(project):
    if (project.directory.resolve() != project.directory
            or any(p.resolve() != p or p.stat().st_nlink != 1 for p in project.paths.values())
            or project.settings != _settings_revision(project.path)
            or read_materials(project.config) != project.files):
        raise WorkbenchError("Project changed during review. Start again.")


def _settings_revision(path):
    return sha256(AtomicIO.read_bytes(path)).hexdigest()


def reject(path: Path, proposal: dict, *, reviewer: str) -> dict:
    project = PromptProject(path)
    project.replay(proposal)
    with _decision(project, proposal, reviewer) as (decision, _):
        receipt = project.directory / f"rejected-{proposal['proposal_id']}.json"
        if receipt.exists() or receipt.is_symlink():
            raise WorkbenchError("Decision already exists.")
        record = {**decision, "decision": "rejected"}
        AtomicIO.write_json(receipt, record)
    return record


def _restore(path: Path, original: bytes | None, installed: bytes) -> bool:
    """Undo only our own post-image, including a replace followed by an I/O error."""
    if path.resolve() != path or path.is_symlink():
        return False
    current = AtomicIO.read_bytes(path) if path.exists() else None
    if current == original:
        return True
    if current != installed:
        return False
    if original is None:
        path.unlink()
    else:
        AtomicIO.write_bytes(path, original)
    return True


def _install(project, changes, record):
    root = project.directory
    receipt = root / f"accepted-{record['baseline_id']}.json"
    baseline = root / "baseline.json"
    if receipt.exists() or receipt.is_symlink() or baseline.is_symlink():
        raise WorkbenchError("Unsafe baseline destination.")
    original = AtomicIO.read_bytes(baseline) if baseline.exists() else None
    backup = Path(mkdtemp(prefix=f"backup-{record['proposal_id']}-", dir=root))
    backups = {key: project.files[key] for key in changes}
    if original is not None:
        backups["baseline.json"] = original
    for name, data in backups.items():
        AtomicIO.write_bytes(backup / name, data)
        if AtomicIO.read_bytes(backup / name) != data:
            raise WorkbenchError("Could not verify the backup.")
    _unchanged(project)
    if baseline_status(project.config, project.manifest, deciding=True) != project.baseline:
        raise WorkbenchError("Baseline changed during backup.")

    content = (json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    updates = [(project.paths[k], project.files[k], data) for k, data in changes.items()]
    updates.extend([(receipt, None, content), (baseline, original, content)])
    attempted = []
    try:
        for path, previous, new in updates:
            if (path.resolve() != path or path.is_symlink()
                    or (path.exists() and path.stat().st_nlink != 1)
                    or (AtomicIO.read_bytes(path) if path.exists() else None) != previous):
                raise WorkbenchError("A destination changed before replacement.")
            attempted.append((path, previous, new))
            AtomicIO.write_bytes(path, new)
        actual = bundle_manifest(project.config, read_materials(project.config))
        status = baseline_status(project.config, actual, deciding=True)
        if (actual != record["bundle"] or status.get("baseline_id") != record["baseline_id"]
                or status["status"] != "locked" or project.settings != _settings_revision(project.path)):
            raise WorkbenchError("Installed files do not match the reviewed bundle.")
    except BaseException:
        restored = True
        for update in reversed(attempted):
            try:
                if not _restore(*update):
                    restored = False
            except (OSError, RuntimeError):
                restored = False
        if not restored:
            raise RecoveryRequired("Check external changes and the pending decision backup before continuing.") from None
        raise


def accept(path: Path, proposal: dict, *, reviewer: str, review_id: str,
           cases: list[Path] | str, before: Path | str, after: Path | str, suite: str = "dev") -> dict:
    """Re-score the exact inputs, then install only explicitly reviewed file-level patches."""
    project = PromptProject(path)
    result = compare(project, proposal, cases=cases, before=before, after=after, suite=suite, reviewer=reviewer)
    if not result["gate_passed"] or result["review_id"] != review_id:
        raise WorkbenchError("Approval requires the exact passing review ID. Re-evaluate and review the comparison.")
    with _decision(project, proposal, reviewer) as (decision, changes):
        record = {**decision, "decision": "accepted", "gate_passed": True, "review_id": review_id,
                  "bundle": proposal["proposed"], "previous_baseline": proposal["previous_baseline"],
                  "suite": suite, "fingerprint": result["fingerprint"],
                  "before": result["before"], "after": result["after"], "delta": result["comparison"]["delta"]}
        record["baseline_id"] = digest(record)
        _install(project, changes, record)
    return record
