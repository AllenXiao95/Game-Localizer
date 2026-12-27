"""Project configuration shared by the local Dashboard and its desktop host."""
from __future__ import annotations

import ipaddress
import sqlite3
import threading

from localizer.application.project_runner import ProjectRunner
from localizer.config.editor import ConfigConflict, ProjectDocument, tokenizer_choice
from localizer.config.models import _model_data
from localizer.infrastructure.token_counting import (
    _offline_environment, build_token_counter, download_tokenizer_files, resolve_tokenizer_source,
)

from .tasks import _task_env


def _cached_ids(cache):
    # List repository names only. Load just the selected model and revision.
    try:
        return sorted(p.name[len("models--"):].replace("--", "/") for p in cache.glob("models--*")
                      if p.is_dir() and not p.is_symlink())
    except OSError:
        return []


def local_request(handler) -> bool:
    address, port = handler.server.server_address[:2]
    hosts = {f"{address}:{port}", f"localhost:{port}"}
    host = handler.headers.get("Host", "").lower()
    origin = handler.headers.get("Origin")
    return (ipaddress.ip_address(address).is_loopback
            and ipaddress.ip_address(handler.client_address[0]).is_loopback
            and host in hosts and (origin is None or origin.lower() == "http://" + host))


class ProjectSettings:
    def __init__(self, collectors, tasks, reviews, lock, busy):
        self.collectors = collectors
        self.tasks = tasks
        self.reviews = reviews
        self.lock = lock
        self.busy = busy
        self._probe_lock = threading.Lock()
        self._download_lock = threading.Lock()

    def _document(self, variant):
        current = self.collectors[variant]
        doc = ProjectDocument(current.config_path, variant)
        if set(doc.config.paths.variants or {""}) != set(self.collectors):
            raise ConfigConflict("资源环境已变化，请重新打开项目。")
        for key, collector in self.collectors.items():
            if _model_data(doc.config.for_variant(key)) != _model_data(collector.config):
                raise ConfigConflict("磁盘配置与当前运行配置不同，请重新打开项目。")
        return doc

    @staticmethod
    def _view(doc, model, config, revision):
        return {
            "variant": doc.variant,
            "revision": revision,
            "fields": doc.fields(model),
            "project_id": config.project.id,
            "source_locale": config.languages.source,
            "target_locale": config.languages.target,
            "workflow": config.workflow.mode,
            "adapters": [item.type for item in config.resources.adapters],
            "yaml_layouts": [item.options.get("layout", "nested") for item in config.resources.adapters
                             if item.type == "yaml"],
            "needs_setup": config.provider.needs_setup,
            "cached_tokenizers": _cached_ids(config.cache.tokenizers),
            "tokenizer_download_offline": _offline_environment(),
            "commit_policy": config.tm.commit_policy,
            "paths": {
                "config": str(doc.path),
                "source": str(config.paths.source),
                "workspace": str(config.paths.workspace),
                "output": str(config.paths.output),
                "tm": str(config.tm.database),
                "tokenizers": str(config.cache.tokenizers),
                "prompt": str(config.prompt.template),
                "rules": str(config.rules.file),
                "glossary": str(config.glossary.file),
            },
        }

    def read(self, variant):
        with self.lock:
            doc = self._document(variant)
            return self._view(doc, doc.model, self.collectors[variant].config, doc.revision)

    def current_path(self, variant):
        """Match the running project, including every variant, before editing shared materials."""
        with self.lock:
            return self._document(variant).path

    def check_tokenizer(self, variant, model=None, revision=None):
        """Resolve an exact local snapshot and exercise the real counter, never the Hub."""
        config = self.collectors[variant].config
        current = config.provider.tokenizer
        if model is None:
            if current is None:
                return {"status": "builtin"}
            model, revision = current.model, current.revision
        if model.replace("\\", "/").startswith("//"):
            return {"status": "unavailable"}
        local = tokenizer_choice(current, model, revision, True)
        cache = config.cache.tokenizers
        # Keep a slow import/load out of the task admission lock. Limit memory
        # when two windows or edits ask to load different snapshots together.
        with self._probe_lock:
            try:
                source = resolve_tokenizer_source(local, cache)
            except (OSError, RuntimeError, ValueError):
                # A missing local directory must not be sent to a remote Hub.
                try:
                    tokenizer_choice(None, model, revision, True)
                except ValueError:
                    return {"status": "unavailable"}
                return {"status": "missing"}
            try:
                counter = build_token_counter(local, cache)
                if counter("Localizer 分词检查") < 1:
                    return {"status": "invalid"}
            except Exception as exc:
                # Library errors may contain private paths or credentials.
                if isinstance(exc, ImportError) or isinstance(exc.__cause__, ImportError):
                    return {"status": "unavailable"}
                return {"status": "invalid"}
            return {"status": "ready", "source": str(source)}

    def download_tokenizer(self, variant, payload):
        """Allow a draft Hub selection, with the cache and network policy fixed by the project."""
        allowed = {"variant", "revision", "model", "tokenizer_revision"}
        if set(payload) - allowed or payload.get("variant", "") != variant:
            raise ValueError("配置请求包含未知字段或资源环境不匹配。")
        model = payload.get("model")
        revision = payload.get("tokenizer_revision")
        if not isinstance(model, str) or not model or (revision is not None and not isinstance(revision, str)):
            raise ValueError("请填写分词器仓库 ID，或选择本地缓存。")
        # Do not grant the existing local-directory exception to a download.
        choice = tokenizer_choice(None, model, revision, False)
        with self.lock:
            doc = self._document(variant)
            if payload.get("revision") != doc.revision:
                raise ConfigConflict("配置已变化，请重新读取后再修改。")
            active = doc.config.provider.tokenizer
            if active and active.local_files_only:
                raise ValueError("请先将任务加载策略改为允许下载并保存配置。")
            cache = doc.config.cache.tokenizers
            if not self._download_lock.acquire(blocking=False):
                raise ConfigConflict("已有分词器正在下载，请稍后重新检查。")
        try:
            # Never use temporary task credentials or block the shared TM lock
            # while waiting for network I/O. Recheck if another window won.
            with _task_env(None):
                result = self.check_tokenizer(variant, choice.model, choice.revision)
                downloaded = result["status"] == "missing"
                if downloaded:
                    download_tokenizer_files(choice, cache)
                    result = self.check_tokenizer(variant, choice.model, choice.revision)
            return {**result, "downloaded": downloaded, "cached_tokenizers": _cached_ids(cache)}
        finally:
            self._download_lock.release()

    def update(self, variant, payload, *, save):
        allowed = {"variant", "revision", "changes"}
        if save:
            allowed.add("preview_id")
        if set(payload) - allowed or payload.get("variant", "") != variant:
            raise ValueError("配置请求包含未知字段或资源环境不匹配。")
        with self.lock:
            if save and self._download_lock.locked():
                raise ConfigConflict("已有分词器正在下载，请稍后重新检查。")
            if save and self.busy():
                raise ConfigConflict("其他任务正在运行或排队，请稍后再保存配置。")
            doc = self._document(variant)
            if payload.get("revision") != doc.revision:
                raise ConfigConflict("配置已变化，请重新读取后再修改。")
            changes = payload.get("changes")
            model, base, data = doc.prepare(changes)
            if "paths.source" in changes:
                root = base.for_variant(variant).paths.source
                # Check against the shared parents, including sibling variants.
                if (not root.is_dir() or base.tm.database.is_relative_to(root)
                        or any(root.is_relative_to(folder) or folder.is_relative_to(root)
                               for folder in (base.paths.workspace, base.paths.output))):
                    raise ValueError("请选择有效的资源目录，避免包含工作区、输出目录或 TM。")
            projections = {name: base.for_variant(name) for name in self.collectors}
            selected = projections[variant]
            preview = doc.preview_id(data)
            if save and payload.get("preview_id") != preview:
                raise ConfigConflict("配置内容已变化，请重新验证。")
            # Never apply settings that also retarget the TM or silently change
            # workspaces. The live services retain their queues and review logs.
            for name, config in projections.items():
                old = self.collectors[name].config
                if (old.project.id != config.project.id or old.languages != config.languages
                        or old.tm.database != config.tm.database
                        or old.paths.workspace != config.paths.workspace or old.paths.output != config.paths.output):
                    raise ConfigConflict("该更改会影响 TM 身份或运行目录，未保存。")
        # Resource scans can take time. Re-read both the config and task state
        # before committing, without holding up normal task admission here.
        plan = self._coverage(selected, changes)
        if not save:
            return {"preview_id": preview, "plan": plan, "fields": doc.fields(model),
                    "needs_setup": selected.provider.needs_setup}
        with self.lock:
            if self._download_lock.locked():
                raise ConfigConflict("已有分词器正在下载，请稍后重新检查。")
            if self.busy():
                raise ConfigConflict("其他任务正在运行或排队，请稍后再保存配置。")
            backup = doc.commit(data)
            for name, config in projections.items():
                self.tasks[name].use_project_config(config)
                self.collectors[name].config = config
                self.reviews[name].config = config
            view = self._view(doc, model, selected, doc.version(data))
            return {**view, "backup": str(backup), "plan": plan}

    @staticmethod
    def _coverage(config, changes):
        try:
            plan = ProjectRunner(config).plan()
            if not plan.extracted_units:
                raise ValueError("empty plan")
        except (OSError, ValueError, RuntimeError, sqlite3.Error, UnicodeError):
            if {"paths.source", "tm.global_exact_match", "tm.context_policy"} & changes.keys():
                raise ValueError("无法生成翻译计划，请检查资源目录、适配器、规则和 TM。") from None
            # A model/packaging change can be prepared while game data is offline.
            return None
        result = {
            "total": plan.extracted_units,
            "tm_hits": plan.tm_hits,
            "pending": len(plan.pending),
            "embedded": sum(item.embedded_translations for item in plan.files),
            "filtered": len(plan.filtered),
        }
        if {"tm.context_policy", "tm.review_threshold"} & changes.keys() or plan.reuse_analysis.get("examples"):
            result["reuse_analysis"] = plan.reuse_analysis
            result["resource_coverage"] = plan.coverage
        if plan.withheld or any(plan.coverage.get(key) for key in (
            "unrecognized_files", "paired_files", "empty_files", "ignored_symlinks", "skipped_sections",
        )):
            result["resource_coverage"] = plan.coverage
            result["withheld_translations"] = plan.as_dict()["withheld_translations"]
        return result
