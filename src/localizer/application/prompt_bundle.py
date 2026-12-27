"""Content identity shared by the offline workbench, planning and release metadata."""
from __future__ import annotations

import json
import re
from hashlib import sha256
from pathlib import Path

from localizer.application.prompt import PromptComposer
from localizer.config.models import ProjectConfig
from localizer.infrastructure.atomic_io import AtomicIO


def digest(value: object) -> str:
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(body.encode()).hexdigest()


def material_paths(config: ProjectConfig) -> dict[str, Path | None]:
    return {
        "prompt": config.prompt.template,
        "background": config.prompt.background,
        "glossary": config.glossary.file,
        "rules": config.rules.file,
    }


def read_materials(config: ProjectConfig) -> dict[str, bytes]:
    return {key: AtomicIO.read_bytes(path) for key, path in material_paths(config).items() if path is not None}


def material_text(data: bytes) -> str:
    """Match Path.read_text(encoding='utf-8') while retaining original bytes for digests."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def bundle_manifest(config: ProjectConfig, materials: dict[str, bytes]) -> dict:
    """Keep installation paths, credentials, examples and text out of the manifest."""
    prompt = config.prompt
    record = {
        "schema_version": 1, "kind": "prompt-bundle",
        "assembler": PromptComposer.ASSEMBLER, "protocol": PromptComposer.PROTOCOL,
        "project_id": config.project.id,
        "source_locale": config.languages.source, "target_locale": config.languages.target,
        "context": {
            "neighbors": prompt.neighbor_context, "tm_references": prompt.tm_references,
            "reference_limit": prompt.reference_limit, "reference_tokens": prompt.reference_tokens,
        },
        "materials": {
            key: {"sha256": sha256(materials[key]).hexdigest(), "bytes": len(materials[key])}
            if key in materials else None for key in material_paths(config)
        },
    }
    return {**record, "revision": digest(record)}


def state_directory(config: ProjectConfig) -> Path:
    # Direct ProjectConfig callers can supply relative paths or Windows short names.
    # Normalize only the shared template directory. Links inside state must still fail closed.
    parent = config.prompt.template.parent.resolve()
    return parent / ".localizer" / "prompt-workbench" / digest(config.project.id)


def baseline_status(config: ProjectConfig, manifest: dict, *, deciding: bool = False) -> dict:
    """Only a matching, intact acceptance receipt authorizes a baseline reference."""
    from localizer.application.eval_cases import decode_json

    try:
        root = state_directory(config)
        if root.resolve() != root or (not deciding and (root / "pending.json").exists()):
            return {"status": "incomplete"}
        path = root / "baseline.json"
        if not path.exists() and not path.is_symlink():
            if root.is_dir() and any(root.glob("accepted-*.json")):
                return {"status": "missing"}
            return {"status": "unlocked"}
        if path.resolve() != path:
            return {"status": "invalid"}
        content = AtomicIO.read_bytes(path)
        record = decode_json(content.decode())
        identity = record.pop("baseline_id")
        if (digest(record) != identity or type(record["schema_version"]) is not int or record["schema_version"] != 1
                or record["decision"] != "accepted" or record["gate_passed"] is not True
                or record["suite"] not in ("dev", "locked")
                or record["after"]["gate_passed"] is not True
                or record["after"]["bundle_revision"] != record["bundle"]["revision"]
                or not all(re.fullmatch(r"[a-f0-9]{64}", value) for value in (
                    record["review_id"], record["fingerprint"], record["bundle"]["revision"]))):
            return {"status": "invalid"}
        receipt = root / f"accepted-{identity}.json"
        if receipt.resolve() != receipt or AtomicIO.read_bytes(receipt) != content:
            return {"status": "invalid"}
        if record["bundle"] != manifest:
            return {"status": "drift", "expected_revision": record["bundle"]["revision"],
                    "baseline_id": identity}
        return {"status": "locked", "baseline_id": identity, "review_id": record["review_id"],
                "suite": record["suite"], "fingerprint": record["fingerprint"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return {"status": "invalid"}
