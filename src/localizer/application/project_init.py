"""Create an isolated project only after its configured resources can be planned."""
from __future__ import annotations

import re
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Mapping, Optional, Sequence

import yaml

from localizer.adapters.resources.registry import default_includes
from localizer.application.project_runner import ProjectRunner
from localizer.config import load_project_config
from localizer.config.models import UNCONFIGURED_PROVIDER_MODEL, UNCONFIGURED_PROVIDER_URL


def validate_project_id(project_id: str) -> None:
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", project_id)
            or project_id.endswith(".") or PureWindowsPath(project_id).is_reserved()):
        raise ValueError("use a path-safe project id of 1-64 letters, digits, dots, dashes or underscores")


def initialize_project(
    directory: Path, *, project_id: str, source: Path, adapters: Sequence[str],
    source_locale: str, target_locale: str, game_version: str = "1.0.0", name: str = "",
    adapter_options: Optional[Mapping[str, dict]] = None,
) -> dict:
    validate_project_id(project_id)
    root = Path(directory).resolve()
    source = Path(source).resolve(strict=True)
    if root.exists() or Path(directory).is_symlink():
        raise FileExistsError(f"project directory already exists: {root}")
    if not source.is_dir() or root.is_relative_to(source):
        raise ValueError("choose a new project directory outside the game resource folder")
    if not all(re.fullmatch(r"[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*", locale)
               for locale in (source_locale, target_locale)):
        raise ValueError("use language tags such as en-US and zh-Hans")
    if source_locale.casefold() == target_locale.casefold():
        raise ValueError("source and target languages must be different")
    if not adapters or len(set(adapters)) != len(adapters):
        raise ValueError("select each resource adapter once")
    options = adapter_options or {}
    if set(options) - set(adapters):
        raise ValueError("only supply options for selected adapters")
    resources = []
    for kind in adapters:
        adapter = {"type": kind, "include": default_includes(kind)}
        if kind in options:
            adapter["options"] = options[kind]
        resources.append(adapter)
    data = {
        "schema_version": 1,
        "project": {"id": project_id, "name": name.strip() or project_id, "game_version": game_version},
        "paths": {
            "source": source.as_posix(),
            "workspace": "./.localizer/workspace", "output": "./.localizer/output",
        },
        "cache": {"root": "./.localizer/cache", "scope": "project"},
        "languages": {"source": source_locale, "target": target_locale},
        "resources": {"adapters": resources},
        "tm": {"database": "./.localizer/tm.sqlite", "global_exact_match": "reviewed_only",
               "context_policy": "contextual",
               "commit_policy": "quality_gate"},
        "prompt": {"template": "./prompt.md"},
        "glossary": {"file": "./glossary.yaml"},
        "rules": {"file": "./rules.yaml"},
        "provider": {
            "type": "openai_compatible", "base_url": UNCONFIGURED_PROVIDER_URL,
            "api_key_env": "LOCALIZER_API_KEY", "model": UNCONFIGURED_PROVIDER_MODEL,
        },
        "build": {"artifact_prefix": project_id, "variant": target_locale},
    }
    root.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root.parent, prefix=".localizer-init-") as temp:
        staging = Path(temp) / "project"
        staging.mkdir()
        config = staging / "project.yaml"
        config.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        (staging / "prompt.md").write_text(
            f"Translate game text from {source_locale} to {target_locale}. "
            "Preserve placeholders, markup and line breaks. Use the reviewed glossary.\n",
            encoding="utf-8",
        )
        (staging / "glossary.yaml").write_text("schema_version: 1\nterms: []\n", encoding="utf-8")
        (staging / "rules.yaml").write_text("schema_version: 1\n", encoding="utf-8")
        (staging / ".gitignore").write_text("/.localizer/\n.env\n", encoding="utf-8")
        plan = ProjectRunner(load_project_config(config)).plan()
        if not plan.extracted_units:
            gaps = plan.coverage["skipped_sections"] or plan.coverage["empty_files"]
            detail = f" ({', '.join(gaps[:5])})" if gaps else ""
            raise ValueError("no translation units were extracted, check layout and languages" + detail)
        if root.exists():
            raise FileExistsError(root)
        staging.rename(root)
    return {
        "config": str(root / "project.yaml"),
        "project_id": project_id,
        "tm": str(root / ".localizer" / "tm.sqlite"),
        "files": len(plan.files),
        "resource_coverage": plan.coverage,
        "extracted_units": plan.extracted_units,
        "provider_configured": False,
    }
