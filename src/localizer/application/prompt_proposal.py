"""Reviewable, content-bound patches. No path or executable operation comes from a patch."""
from __future__ import annotations

import json
from difflib import SequenceMatcher
from hashlib import sha256
from itertools import islice
from pathlib import Path
from uuid import uuid4

import yaml

from localizer.adapters.storage.glossary import GlossaryGuardError, GlossaryLoadError, GlossaryRepository
from localizer.application.prompt_bundle import (
    baseline_status, bundle_manifest, digest, material_paths, read_materials, state_directory,
)
from localizer.application.prompt_lint import lint, locked_path, unsafe
from localizer.application.resource_inventory import inspect_resources
from localizer.config.loader import ConfigLoadError, read_project_config
from localizer.infrastructure.atomic_io import AtomicIO


class WorkbenchError(ValueError):
    """Only safe diagnostics from this boundary should be shown by the CLI."""


_SUFFIXES = {
    "prompt": (".md", ".txt"), "background": (".md", ".txt"),
    "glossary": (".yaml", ".yml", ".json"), "rules": (".yaml", ".yml"),
}


def _check_file(path: Path, name: str) -> None:
    if (locked_path(path) or locked_path(path.resolve()) or path.resolve() != path.absolute()
            or not path.is_file() or path.stat().st_nlink != 1 or path.suffix.lower() not in _SUFFIXES[name]
            or path.name.casefold().startswith(".env") or path.stat().st_size > 8 * 1024 * 1024):
        raise WorkbenchError(f"Choose a regular, unlinked {name} material outside locked cases (up to 8 MiB).")


def _changes(old: bytes, new: bytes) -> list[dict]:
    before, after = (data.decode().splitlines(keepends=True) for data in (old, new))
    return [{"line": i + 1, "remove": before[i:j], "insert": after[k:m]}
            for tag, i, j, k, m in SequenceMatcher(None, before, after).get_opcodes()
            if tag != "equal"]


def _replay(original: bytes, edits: list) -> bytes:
    lines = original.decode().splitlines(keepends=True)
    cursor, result = 0, []
    for edit in edits:
        start = edit["line"] - 1
        stop = start + len(edit["remove"])
        if not cursor <= start <= stop <= len(lines) or lines[start:stop] != edit["remove"]:
            raise WorkbenchError("Patch no longer matches the source.")
        result.extend(lines[cursor:start])
        result.extend(edit["insert"])
        cursor = stop
    return "".join(result + lines[cursor:]).encode()


class PromptProject:
    """One read-only snapshot. Recreate it under the decision lock before writing."""

    def __init__(self, path: Path):
        self.path = path.resolve(strict=True)
        try:
            data = AtomicIO.read_bytes(self.path)
            raw = yaml.safe_load(data.decode("utf-8-sig"))
            self.config = config = read_project_config(self.path)
            if data != AtomicIO.read_bytes(self.path):
                raise WorkbenchError("Project settings changed. Retry.")
        except (ConfigLoadError, yaml.YAMLError, UnicodeError, RecursionError):
            raise WorkbenchError("Invalid project settings.") from None
        self.settings = sha256(data).hexdigest()
        self.directory = state_directory(config)
        self.paths = {key: p for key, p in material_paths(config).items() if p}
        self.sources = [p for p in (config.paths.source, *config.paths.sources.values()) if p]
        self.protected = {self.path, config.tm.database, config.quality_gate.legacy_debt_baseline,
                          *config.environment.dotenv_files}
        if config.review.decisions_file:
            self.protected.add((self.path.parent / config.review.decisions_file).resolve())
        if (len(set(self.paths.values())) != len(self.paths) or self.directory.resolve() != self.directory
                or any(self.directory.is_relative_to(root) for root in self.sources)
                or any(unsafe(value) for value in (config.project.id, config.languages.source, config.languages.target))):
            raise WorkbenchError("Unsafe project identity, aliased materials or workbench directory.")
        for key, target in self.paths.items():
            section, field = (("prompt", "template" if key == "prompt" else key)
                              if key in ("prompt", "background") else (key, "file"))
            configured = self.path.parent / raw[section][field]
            if (configured.absolute() != target or target in self.protected or not target.is_relative_to(self.path.parent)
                    or target.is_relative_to(self.directory) or any(target.is_relative_to(root) for root in self.sources)):
                raise WorkbenchError(f"Expected an isolated, project-local {key} file outside source resources.")
            _check_file(target, key)
        self.files = read_materials(config)
        self.manifest = bundle_manifest(config, self.files)
        self.baseline = baseline_status(config, self.manifest)
        self.findings = lint(config, self.files)

    def inspect(self) -> dict:
        return {"bundle": self.manifest, "findings": self.findings, "baseline": self.baseline,
                "valid": not any(f["severity"] == "error" for f in self.findings)}

    def _check_safe_source(self) -> None:
        if any(f["code"] in ("private_or_runtime_input", "invalid_utf8") for f in self.findings):
            raise WorkbenchError("Remove unsafe material before generating patches.")

    def editable_materials(self) -> dict[str, str]:
        """Only expose text that can also safely appear on the removed side of a patch."""
        self._check_safe_source()
        return {name: data.decode() for name, data in self.files.items()}

    def propose_text(self, replacements: dict[str, str]) -> dict:
        """Inline input from a local client. A value is never interpreted as a path."""
        if not isinstance(replacements, dict) or not all(isinstance(v, str) for v in replacements.values()):
            raise WorkbenchError("Expected UTF-8 material text.")
        return self._proposal({k: v.encode() for k, v in replacements.items()}, uuid4().hex)

    def propose(self, replacements: dict[str, Path]) -> dict:
        changes = {}
        for key, candidate in replacements.items():
            if key not in self.paths:
                raise WorkbenchError("Only configured materials can be changed.")
            _check_file(candidate, key)
            if candidate.resolve() in self.protected or any(candidate.resolve().is_relative_to(r) for r in self.sources):
                raise WorkbenchError("Do not use resources, project settings or runtime files as materials.")
            changes[key] = AtomicIO.read_bytes(candidate)
        return self._proposal(changes, uuid4().hex)

    def scaffold(self, style: str, *, samples: int = 0, variant: str | None = None) -> dict:
        """Only count adapter-exposed semantics. Never copy samples or their translations."""
        if not style.strip() or len(style) > 500 or unsafe(style) or "\n" in style or "\r" in style:
            raise WorkbenchError("Provide one safe style goal (1–500 characters).")
        if not 0 <= samples <= 50:
            raise WorkbenchError("Choose 0–50 samples.")
        config = self.config.for_variant(variant)
        languages = config.languages
        lines = [f"Translate game text from {languages.source} to {languages.target}.",
                 f"Style: {style.strip()}", "Use the reviewed glossary. Preserve placeholders, markup and line breaks."]
        if samples:
            inventory = inspect_resources(config)
            units = list(islice((unit for item in inventory.resources for unit in item.units), samples))
            if not units:
                raise WorkbenchError("No translation units available for sampling.")
            if any(u.context for u in units):
                lines.append("Use the supplied context to disambiguate short UI strings.")
            if any(u.plural_index is not None for u in units):
                lines.append("Match the requested plural form without changing numeric fields.")
            if any(u.placeholders for u in units):
                lines.append("Keep each repeated placeholder occurrence and its format specifier.")
            if any("\n" in u.source_text for u in units):
                lines.append("Keep multi-line messages aligned with the source.")
        replacement = ("\n".join(lines) + "\n").encode()
        return self._proposal({"prompt": replacement}, uuid4().hex)

    def _proposal(self, changes: dict[str, bytes], nonce: str) -> dict:
        if self.baseline["status"] not in ("unlocked", "locked", "drift"):
            raise WorkbenchError("Resolve the missing, damaged or incomplete baseline first.")
        self._check_safe_source()
        if not changes or changes.keys() - self.files.keys():
            raise WorkbenchError("Select at least one configured material.")
        updated = {**self.files, **changes}
        if any(len(data) > 8 * 1024 * 1024 for data in updated.values()):
            raise WorkbenchError("Material exceeds 8 MiB.")
        findings = lint(self.config, updated)
        for item in findings:
            if item["severity"] == "error":
                raise WorkbenchError(f"Invalid proposal: {item['material']} / {item['code']}.")
        if updated["glossary"] != self.files["glossary"]:
            repo = GlossaryRepository(self.paths["glossary"])
            try:
                repo.validate_replacement(repo.parse(self.files["glossary"].decode()),
                                          repo.parse(updated["glossary"].decode()))
            except (GlossaryGuardError, GlossaryLoadError, ValueError, TypeError):
                raise WorkbenchError("Glossary protection refused the replacement.") from None
        patches = {name: _changes(old, updated[name]) for name, old in self.files.items() if old != updated[name]}
        if not patches:
            raise WorkbenchError("No changes to propose.")
        body = {"kind": "prompt-proposal", "schema_version": 1, "nonce": nonce, "settings": self.settings,
                "previous_baseline": self.baseline.get("baseline_id"), "source": self.manifest,
                "proposed": bundle_manifest(self.config, updated), "patches": patches, "findings": findings}
        return {**body, "proposal_id": digest(body)}

    def replay(self, proposal: dict) -> dict[str, bytes]:
        """Recompute every field. Matching a caller-supplied digest alone is insufficient."""
        try:
            if proposal["source"] != self.manifest or proposal["settings"] != self.settings:
                raise WorkbenchError("Stale proposal. Review the current bundle and propose again.")
            nonce = proposal["nonce"]
            if not isinstance(nonce, str) or len(nonce) != 32 or not all(c in "0123456789abcdef" for c in nonce):
                raise WorkbenchError("Invalid proposal identity.")
            changes = {k: _replay(self.files[k], edits) for k, edits in proposal["patches"].items()}
            if digest(self._proposal(changes, nonce)) != digest(proposal):
                raise WorkbenchError("Invalid or stale proposal.")
            if (self.directory / f"rejected-{proposal['proposal_id']}.json").exists():
                raise WorkbenchError("This proposal has already been rejected.")
            return changes
        except WorkbenchError:
            raise
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError, RecursionError):
            raise WorkbenchError("Malformed proposal.") from None

    def export(self, proposal: dict, path: Path) -> None:
        """Exclusive creation. An output argument can never replace project state."""
        self.replay(proposal)
        resolved = path.resolve()
        if (resolved.suffix.lower() != ".json" or locked_path(resolved) or resolved in self.protected
                or resolved.is_relative_to(self.directory) or any(resolved.is_relative_to(r) for r in self.sources)):
            raise WorkbenchError("Choose a new JSON proposal outside project inputs and workbench state.")
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(proposal, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
