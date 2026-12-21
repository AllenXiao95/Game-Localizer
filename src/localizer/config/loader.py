from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping

import yaml
from pydantic import ValidationError

from localizer.infrastructure.dotenv import load_dotenv_files

from .models import ProjectConfig, _model_data, _validate_project_config


class ConfigLoadError(RuntimeError):
    pass


def load_project_config(path: Path) -> ProjectConfig:
    config_path = Path(path).resolve()
    config = _resolve_environment(read_project_config(config_path), config_path)
    try:
        load_dotenv_files(
            config.environment.dotenv_files,
            override=config.environment.override_existing,
        )
    except (OSError, ValueError) as exc:
        raise ConfigLoadError(
            f"cannot load dotenv for project config {config_path}: {exc}"
        ) from exc
    return config


def read_project_config(path: Path) -> ProjectConfig:
    """Read and validate project paths without discovering or loading credentials."""
    config_path = Path(path).resolve()
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigLoadError(f"cannot read project config {config_path}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise ConfigLoadError(f"project config {config_path} must contain a mapping")
    try:
        config = _validate_project_config(raw)
    except ValidationError as exc:
        raise ConfigLoadError(f"invalid project config {config_path}: {exc}") from exc
    return _resolve_paths(config, config_path.parent)


def _resolve_paths(config: ProjectConfig, base: Path) -> ProjectConfig:
    data = _model_data(config)

    def resolve_fields(section: dict, *keys: str) -> None:
        for key in keys:
            if section.get(key) is not None:
                section[key] = _resolve(base, Path(section[key]))

    resolve_fields(data["paths"], "workspace", "output", "source")
    # 多目录项目（正式服/测试服等）的每个变体路径同样按配置文件位置解析。
    data["paths"]["sources"] = {
        name: _resolve(base, Path(value))
        for name, value in (data["paths"].get("sources") or {}).items()
    }
    resolve_fields(data["cache"], "root")
    data["environment"]["dotenv_files"] = [
        _resolve(base, Path(value))
        for value in data["environment"].get("dotenv_files", [])
    ]
    resolve_fields(data["prompt"], "template", "background")
    resolve_fields(data["glossary"], "file")
    resolve_fields(data["rules"], "file")
    resolve_fields(data["tm"], "database")
    resolve_fields(data["quality_gate"], "legacy_debt_baseline")
    for target in data["publish"]["targets"]:
        resolve_fields(target, "destination")
    return _validate_project_config(data)


def _resolve_environment(config: ProjectConfig, config_path: Path) -> ProjectConfig:
    data = _model_data(config)
    explicit = [Path(value).resolve() for value in data["environment"]["dotenv_files"]]
    discovered = []
    if config.environment.auto_discover:
        parents = []
        for parent in [config_path.parent, *config_path.parent.parents]:
            parents.append(parent)
            if (parent / ".git").exists() or (parent / "pyproject.toml").is_file():
                break
        for parent in reversed(parents):
            candidate = parent / ".env"
            if candidate.is_file():
                discovered.append(candidate.resolve())
    ordered = []
    seen = set()
    for path in (*discovered, *explicit):
        normalized = os.path.normcase(str(path))
        if normalized not in seen:
            seen.add(normalized)
            ordered.append(path)
    data["environment"]["dotenv_files"] = ordered
    return _validate_project_config(data)


def _resolve(base: Path, value: Path) -> Path:
    return value.resolve() if value.is_absolute() else (base / value).resolve()
