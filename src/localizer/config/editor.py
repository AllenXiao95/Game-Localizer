"""Targeted, versioned edits of the existing project YAML, without loading credentials."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from localizer.infrastructure.atomic_io import AtomicIO, AtomicWriteError

from .loader import _resolve_environment, _resolve_paths
from .models import (
    UNCONFIGURED_PROVIDER_MODEL, UNCONFIGURED_PROVIDER_URL, ProjectConfig, TokenizerSection,
    _validate_project_config,
)

# Public keys are deliberately independent of the YAML traversal. In particular,
# a source edit addresses only the selected variant. TM identity and storage,
# paths used to read secrets, publishing and gate policy cannot be patched.
_TOKENIZER = {"provider.tokenizer.model", "provider.tokenizer.revision", "provider.tokenizer.local_files_only"}
_FIELDS = {
    "provider.run_request_limit", "provider.run_token_limit",
    "tm.context_policy", "tm.review_threshold", "prompt.neighbor_context",
    *_TOKENIZER,
    "project.name", "project.game_version", "paths.source",
    "provider.base_url", "provider.model", "provider.api_key_env", "provider.temperature",
    "provider.concurrency", "provider.timeout_seconds",
    "provider.context_window", "provider.max_output_tokens", "tm.global_exact_match",
    "prompt.tm_references", "prompt.reference_limit", "prompt.reference_tokens",
    "build.archive_root", "build.artifact_prefix", "build.release_channel",
    "build.compression", "build.encryption", "build.password_env",
}
_INTEGERS = {
    "provider.run_request_limit", "provider.run_token_limit",
    "prompt.reference_limit", "prompt.reference_tokens",
    "provider.concurrency", "provider.timeout_seconds",
    "provider.context_window", "provider.max_output_tokens",
}
_OPTIONAL = {"build.archive_root", "build.password_env", "provider.tokenizer.model", "provider.tokenizer.revision",
             "provider.run_request_limit"}


class ConfigConflict(RuntimeError):
    """A different editor or a newer active project owns the configuration."""


def public_endpoint(value: str) -> str:
    """Do not echo credentials from old URLs, even in the read-only overview."""
    try:
        parsed = urlsplit(value)
        port = parsed.port
        if (parsed.scheme in ("https", "http") and parsed.hostname and port != 0
                and not any(c in value for c in ("@", "?", "#", "\\"))
                and not any(c.isspace() or not c.isprintable() for c in value)):
            return value
    except ValueError:
        pass
    return ""


def _check_field(key: str, value):
    if key == "tm.review_threshold":
        if type(value) is not int or not 0 <= value <= 100:
            raise ValueError("tm.review_threshold · 请输入 0 到 100 之间的整数。")
        return value
    if value is None and key in _OPTIONAL:
        return None
    if key == "provider.tokenizer.local_files_only":
        if type(value) is not bool:
            raise ValueError("请选择分词器缓存策略。")
        return value
    if key in _INTEGERS:
        if type(value) is not int or not 1 <= value <= 2**31 - 1:
            raise ValueError(f"{key} · 请填写正整数。")
        return value
    if key == "provider.temperature":
        if type(value) not in (int, float) or not 0 <= value <= 2 or not math.isfinite(value):
            raise ValueError("temperature · 请输入 0 到 2 之间的数值。")
        return float(value)
    if not isinstance(value, str) or not value.strip() or len(value) > 2048 or not value.isprintable():
        raise ValueError(f"{key} · 请填写有效的单行文本。")
    value = value.strip()
    if key == "provider.base_url":
        if not public_endpoint(value) or urlsplit(value).path.rstrip("/").endswith("/chat/completions"):
            raise ValueError("请填写服务根地址，不含凭据、查询参数或 /chat/completions。")
    if key == "paths.source" and value.replace("\\", "/").startswith("//"):
        raise ValueError("请选择本机的游戏资源目录。")
    return value


def tokenizer_choice(current, model, revision, local_only):
    """Allow the configured local directory or a Hub ID, never a new arbitrary path."""
    if model is None:
        if revision or local_only:
            raise ValueError("请先选择分词器。")
        return None
    if current is None or model != current.model:
        part = r"[\w-][\w.-]{0,95}"
        if (not re.fullmatch(fr"{part}(?:/{part})?", model, re.ASCII)
                or ".." in model or "--" in model or Path(model).is_dir()):
            raise ValueError("请填写分词器仓库 ID，或选择本地缓存。")
    if revision and (len(revision) > 160 or any(
            not re.fullmatch(r"[\w.-]+", part) or part in (".", "..") for part in revision.split("/"))):
        raise ValueError("请选择有效的分词器版本。")
    return TokenizerSection(model=model, revision=revision, local_files_only=local_only)


def _last_mark(node) -> int:
    while isinstance(node, yaml.CollectionNode) and not node.flow_style:
        node = node.value[-1][1] if isinstance(node, yaml.MappingNode) else node.value[-1]
    return node.end_mark.index


def _set_scalar(text: str, path: tuple[str, ...], value) -> str:
    """Splice a scalar using YAML source marks. Leave other bytes and comments intact."""
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    newline = "\r\n" if "\r\n" in text else "\n"
    literal = json.dumps(value, ensure_ascii=False, allow_nan=False)
    for index, key in enumerate(path):
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("该字段的 YAML 结构不支持局部编辑。")
        matches = [v for k, v in node.value if k.value == key]
        if len(matches) > 1:
            raise ValueError("配置中存在重复字段，请先在文件中修正。")
        if not matches:
            tail = path[index + 1:]
            if node.flow_style:
                for name in reversed(tail):
                    literal = "{" + json.dumps(name) + ": " + literal + "}"
                pos = node.start_mark.index + 1
                insert = json.dumps(key) + ": " + literal + (", " if node.value else "")
            else:
                # Append after the final value's physical line, including any
                # inline comment. A block's end mark can point at the next key.
                pos = _last_mark(node.value[-1][1])
                if pos and text[pos - 1] != "\n":
                    end = text.find("\n", pos)
                    pos = len(text) if end < 0 else end + 1
                indent = " " * node.value[0][0].start_mark.column
                insert = ("" if text[:pos].endswith("\n") else newline) + indent + key + ":"
                for depth, name in enumerate(tail, 1):
                    insert += newline + indent + "  " * depth + name + ":"
                insert += " " + literal + (newline if pos < len(text) or text.endswith("\n") else "")
            return text[:pos] + insert + text[pos:]
        node = matches[0]
    if path == ("provider", "tokenizer") and value is None and isinstance(node, yaml.MappingNode):
        return text[:node.start_mark.index] + "null" + text[_last_mark(node):]
    if not isinstance(node, yaml.ScalarNode) or node.style in ("|", ">"):
        raise ValueError("多行或复合字段请在原配置文件中编辑。")
    start, end = node.start_mark.index, node.end_mark.index
    return text[:start] + (" " if start == end else "") + literal + text[end:]


def _validated(raw: dict, path: Path) -> tuple[ProjectConfig, ProjectConfig]:
    try:
        model = _validate_project_config(raw)
        resolved = _resolve_environment(_resolve_paths(model, path.parent), path)
        return model, resolved
    except ValidationError as exc:
        # Pydantic diagnostics may contain the submitted value, including a key
        # pasted by mistake. Only send the known field name and a safe explanation.
        loc = ".".join(str(v) for v in exc.errors()[0]["loc"] if v != "__root__")
        if loc in ("provider.api_key_env", "build.password_env"):
            raise ValueError("请填写大写环境变量名，不能填写密钥或密码。") from None
        if loc == "project.game_version":
            raise ValueError("游戏版本不能以 v 加数字开头，请使用 1.0.0 这样的版本号。") from None
        if loc == "build":
            raise ValueError("AES-256 需要密码环境变量，未加密时请将其留空。") from None
        label = loc if loc in _FIELDS else "project.yaml"
        raise ValueError(f"{label} · 字段值不符合项目配置规范。") from None
    except (ValueError, TypeError, OSError, RuntimeError):
        raise ValueError("无法解析配置中的路径或项目设置。") from None


class ProjectDocument:
    def __init__(self, path: Path, variant: str):
        self.path = path
        self.variant = variant
        if path.is_symlink() or not path.is_file() or path.resolve() != path:
            raise ConfigConflict("配置文件位置已变化，请重新打开项目。")
        self.original = AtomicIO.read_bytes(path)
        self.revision = self.version(self.original)
        try:
            self.text = self.original.decode("utf-8-sig")
            self.raw = yaml.safe_load(self.text)
        except (UnicodeError, yaml.YAMLError):
            raise ValueError("项目文件不是有效的 UTF-8 YAML。") from None
        if not isinstance(self.raw, dict):
            raise ValueError("项目配置必须是 YAML 对象。")
        self.model, self.config = _validated(self.raw, path)

    def version(self, data: bytes) -> str:
        # Bind even identical copies of a file to the current path and variant.
        scope = json.dumps([str(self.path), self.variant]).encode()
        return hashlib.sha256(scope + b"\0" + data).hexdigest()

    def fields(self, model: ProjectConfig) -> dict:
        tokenizer = model.provider.tokenizer
        fields = {
            "provider.tokenizer.model": tokenizer.model if tokenizer else None,
            "provider.tokenizer.revision": tokenizer.revision if tokenizer else None,
            "provider.tokenizer.local_files_only": bool(tokenizer and tokenizer.local_files_only),
        }
        for key in sorted(_FIELDS - _TOKENIZER):
            section, name = key.split(".")
            value = getattr(getattr(model, section), name)
            if key == "paths.source":
                value = (model.paths.sources[self.variant] if self.variant else value).as_posix()
            if key == "provider.base_url":
                value = "" if value.rstrip("/") == UNCONFIGURED_PROVIDER_URL else public_endpoint(value)
            if key == "provider.model" and value == UNCONFIGURED_PROVIDER_MODEL:
                value = ""
            fields[key] = value
        return fields

    def prepare(self, changes: dict):
        if not isinstance(changes, dict) or not changes or set(changes) - _FIELDS:
            raise ValueError("请仅提交项目配置页中已修改的字段。")
        if any(isinstance(t, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
               for t in yaml.scan(self.text)):
            raise ValueError("包含 YAML 锚点或别名，请在原配置文件中编辑。")
        current = self.fields(self.model)
        expected = copy.deepcopy(self.raw)
        text = self.text
        edits = {key: _check_field(key, value) for key, value in changes.items()}
        edits = {key: value for key, value in edits.items() if value != current[key]}
        if edits.keys() & _TOKENIZER:
            selected = {**current, **edits}
            model_id = selected["provider.tokenizer.model"]
            if model_id != current["provider.tokenizer.model"]:
                # Never carry a pinned commit over to a different repository.
                if current["provider.tokenizer.revision"] and "provider.tokenizer.revision" not in changes:
                    raise ValueError("更换分词器时请重新选择版本或清空原版本。")
            tokenizer = tokenizer_choice(
                self.model.provider.tokenizer, model_id, selected["provider.tokenizer.revision"],
                selected["provider.tokenizer.local_files_only"],
            )
            if not tokenizer or not self.model.provider.tokenizer:
                for key in _TOKENIZER:
                    edits.pop(key, None)
                edits["provider.tokenizer"] = None if not tokenizer else {
                    "model": tokenizer.model, "revision": tokenizer.revision,
                    "local_files_only": tokenizer.local_files_only,
                }
        for key, value in sorted(edits.items()):
            path = tuple(key.split("."))
            if key == "paths.source" and self.variant:
                path = ("paths", "sources", self.variant)
            mapping = expected
            for part in path[:-1]:
                mapping = mapping.setdefault(part, {})
            mapping[path[-1]] = value
            text = _set_scalar(text, path, value)
        if text == self.text:
            raise ValueError("没有需要保存的更改。")
        try:
            actual = yaml.safe_load(text)
        except yaml.YAMLError:
            actual = None
        if actual != expected:
            raise ValueError("无法安全保留原 YAML 结构，请在文件中编辑。")
        if {"provider.context_window", "provider.max_output_tokens"} & changes.keys():
            p = expected["provider"]
            if int(p.get("max_output_tokens", 4096)) >= int(p.get("context_window", 32000)):
                raise ValueError("最大输出必须小于上下文窗口。")
        model, config = _validated(actual, self.path)
        if {"provider.base_url", "provider.model"} & changes.keys() and model.provider.needs_setup:
            raise ValueError("请同时填写服务根地址和模型 ID。")
        encoding = "utf-8-sig" if self.original.startswith(b"\xef\xbb\xbf") else "utf-8"
        return model, config, text.encode(encoding)

    def preview_id(self, data: bytes) -> str:
        return self.version(self.revision.encode() + data)

    def commit(self, data: bytes) -> Path:
        """Coordinate Web and desktop writers without locking a replaced inode."""
        directory = self.path.parent / ".localizer" / "config-backups"
        if directory.resolve() != directory:
            raise ConfigConflict("备份目录指向了其他位置，未保存配置。")
        directory.mkdir(parents=True, exist_ok=True)
        backup = directory / f"{self.path.stem}-{self.revision}.bak"
        lock = directory / "config.lock"
        if backup.is_symlink() or lock.is_symlink():
            raise ConfigConflict("备份或锁文件位置异常，未保存配置。")
        try:
            with lock.open("a+b") as stream:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if self.path.resolve() != self.path or AtomicIO.read_bytes(self.path) != self.original:
                    raise ConfigConflict("配置已变化，请重新读取后再修改。")
                if not backup.exists():
                    AtomicIO.write_bytes(backup, self.original)
                if AtomicIO.read_bytes(backup) != self.original:
                    raise ConfigConflict("配置备份校验失败，未保存配置。")
                if self.path.resolve() != self.path or AtomicIO.read_bytes(self.path) != self.original:
                    raise ConfigConflict("配置已变化，请重新读取后再修改。")
                AtomicIO.write_bytes(self.path, data)
        except (OSError, AtomicWriteError):
            raise ConfigConflict("配置或备份无法写入，请检查文件权限和其他编辑窗口。") from None
        return backup
