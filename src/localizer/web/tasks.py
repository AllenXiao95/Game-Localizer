"""受控的本地任务启动与无凭据预设存储。

这不是本地审核系统。它只把一次运行的 version/source/mode 覆盖挂到既有
ProjectRunner 上；所有长期凭据和压缩密码仍只能由 project.yaml 引用环境变量。
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from localizer.application._run_views import _bundle_paths, _run_counts
from localizer.application.local_build import BuildMode
from localizer.application.artifact import ReleaseBundle
from localizer.application.publish import PublishOrchestrator
from localizer.adapters.storage.sqlite_tm import (
    SQLiteTranslationMemory, TMEntry, TMGuardError, _retirement_candidates,
)
from localizer.application.tm_onboarding import TMOnboarding
from localizer.migrations.tm_seed import TMSeedImportRefused
from localizer.application.project_runner import ProjectRunner, StaleFormalEntryError
from localizer.application.translation_plan import TranslationPlan
from localizer.application.quality_gate import QualityGateError
from localizer.config.models import ProjectConfig, _model_data, _validate_project_config
from localizer.infrastructure.atomic_io import AtomicIO
from localizer.infrastructure.dotenv import temporary_dotenv
from localizer.infrastructure.workspace import validate_run_id

from ._run_owner import _OWNER_LOCK, _claim, _owner_is_alive, _read_owner
from ._task_queue import _TaskQueue, _failure, _now


_RELEASE_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PROFILE_ID_RE = _RELEASE_VALUE_RE
_PLAN_CHANGED = (
    "preflight is stale because source, TM, rules, glossary, Prompt or "
    "configuration changed; run preflight again"
)
# Interrupted previews can resume only after the live-owner check.
_INTERRUPTED_STATES = frozenset({"queued", "running"})
_RESUMABLE_STATES = frozenset({"failed", "waiting_confirmation"}) | _INTERRUPTED_STATES


def _source_path(value: object, *, label: str = "source_path") -> Path:
    source = Path(str(value or "")).expanduser().resolve(strict=True)
    if not source.is_file() and not source.is_dir():
        raise ValueError(f"{label} must be an existing file or directory")
    return source


# The dashboard's preflight threads and background executor share os.environ.
# Readers without overrides can run together. A temporary override needs exclusivity.
_ENV_ACCESS = threading.Condition()
_env_readers = 0


@contextmanager
def _task_env(dotenv_path: Optional[str]):
    global _env_readers
    if dotenv_path:
        with _ENV_ACCESS:
            _ENV_ACCESS.wait_for(lambda: _env_readers == 0)
            with temporary_dotenv([Path(dotenv_path)], override=True):
                yield
        return
    with _ENV_ACCESS:
        _env_readers += 1
    try:
        yield
    finally:
        with _ENV_ACCESS:
            _env_readers -= 1
            _ENV_ACCESS.notify_all()


def _scope_pattern(relative: str, pattern: str) -> str:
    """把一条 include 模式限制到某棵子树里，同时保留它原本的文件类型过滤。

    `ResourceScanner._matches` 用 `fnmatch`：`*` 会跨 `/`，而以 `**/` 开头的
    模式还有一条「剥掉前缀再试一次」的兜底。所以 `**/*.mo` 等价于 `*.mo`，
    加上前缀就成了 `gui/*.mo` —— 它同时匹配 `gui/menu.mo` 和 `gui/sub/x.mo`。

    **不要**写成 `gui/**/*.mo`：那个模式匹配不到 `gui/menu.mo`（实测），
    选中一个子目录会漏掉它正下方的全部文件。
    """
    cleaned = pattern.replace("\\", "/")
    if cleaned.startswith("**/"):
        cleaned = cleaned[3:]
    if cleaned == "**":
        cleaned = "*"
    return f"{relative}/{cleaned}"


def _validate_version(value: object) -> str:
    version = str(value or "").strip()
    if not _RELEASE_VALUE_RE.fullmatch(version):
        raise ValueError(
            "version must be 1-64 path-safe characters: letters, digits, dot, dash or underscore"
        )
    if re.match(r"^[vV]\d", version):
        raise ValueError("version must not start with 'v'; release naming adds it")
    return version


def _validate_mode(value: object) -> BuildMode:
    try:
        return BuildMode(str(value or "preview"))
    except ValueError as exc:
        raise ValueError("mode must be preview or release") from exc


class TaskProfileStore:
    """一个项目一个本地 JSON 文件；只存非敏感任务参数。"""

    def __init__(self, workspace: Path) -> None:
        self.path = Path(workspace).resolve() / "web" / "task-profiles.json"
        self._lock = threading.Lock()

    def list(self) -> list[dict]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(AtomicIO.read_text(self.path))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ValueError(
                "task profile store is unreadable; refusing to overwrite"
            ) from exc
        if not isinstance(raw, dict) or raw.get("schema_version") != 1:
            raise ValueError("unsupported task profile store schema")
        profiles = raw.get("profiles")
        if not isinstance(profiles, list) or not all(
            isinstance(item, dict) for item in profiles
        ):
            raise ValueError("task profile store contains invalid profiles")
        # schema v1 的旧预设没有 variant；API 统一补成空字符串，页面可以在
        # 单目录项目和升级后的多变体项目之间使用同一份渲染逻辑。
        return [{**item, "variant": str(item.get("variant") or "")} for item in profiles]

    def save(self, payload: Mapping[str, Any]) -> dict:
        name = str(payload.get("name") or "").strip()
        if not name or len(name) > 100:
            raise ValueError("profile name must be 1-100 characters")
        profile_id = str(payload.get("id") or self._slug(name)).strip()
        if not _PROFILE_ID_RE.fullmatch(profile_id):
            raise ValueError("profile id must be a path-safe identifier")
        source = _source_path(payload.get("source_path"))
        profile = {
            "id": profile_id,
            "name": name,
            "version": _validate_version(payload.get("version")),
            "source_path": str(source),
            "mode": _validate_mode(payload.get("mode")).value,
            "dotenv_path": self._dotenv_path(payload.get("dotenv_path")),
            "variant": str(payload.get("variant") or "").strip(),
        }
        with self._lock:
            profiles = self.list()
            profiles = [item for item in profiles if item.get("id") != profile_id]
            profiles.append(profile)
            profiles.sort(key=lambda item: (str(item.get("name", "")), item["id"]))
            AtomicIO.write_json(
                self.path, {"schema_version": 1, "profiles": profiles}
            )
        return profile

    @staticmethod
    def _slug(name: str) -> str:
        candidate = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-._")
        return (candidate[:56] or "profile") + "-" + uuid.uuid4().hex[:6]

    @staticmethod
    def _dotenv_path(value: object) -> Optional[str]:
        raw = str(value or "").strip()
        if not raw:
            return None
        path = Path(raw).expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError("dotenv_path must be an existing file")
        return str(path)


@dataclass(frozen=True)
class _RunRequest:
    """Validated overrides shared by planning, admission and worker execution."""

    version: str
    mode: BuildMode
    source: Path
    dotenv_path: Optional[str]
    variant: str

    def fields(self) -> dict:
        return {
            "version": self.version,
            "source_path": str(self.source),
            "source_kind": "file" if self.source.is_file() else "directory",
            "dotenv_path": self.dotenv_path,
            "mode": self.mode.value,
            "variant": self.variant,
        }

    def fingerprint(self, preflight: Mapping[str, Any]) -> str:
        if (self.version, str(self.source), self.mode.value, self.dotenv_path, self.variant) != (
            preflight["version"], preflight["source_path"], preflight["mode"],
            preflight["dotenv_path"], preflight.get("variant", self.variant),
        ):
            raise ValueError("task parameters changed after preflight; run preflight again")
        return preflight["plan_fingerprint"]


class TaskService(_TaskQueue):
    """串行执行本地任务，避免两个运行并发写同一 SQLite TM。"""

    def __init__(
        self,
        config: ProjectConfig,
        *,
        runner_factory: Callable[[ProjectConfig], ProjectRunner] = ProjectRunner,
        executor: Optional[ThreadPoolExecutor] = None,
        profiles: Optional[TaskProfileStore] = None,
        is_busy=None,
        maintenance_lock=None,
    ) -> None:
        self.config = config
        self.variant = config.active_variant
        self.profiles = profiles or TaskProfileStore(config.paths.workspace)
        self.runner_factory = runner_factory
        super().__init__(executor)
        self._preflights: Dict[str, dict] = {}
        self._is_busy = is_busy or self._local_busy
        self._maintenance_lock = maintenance_lock or threading.RLock()
        self._audit_lock = threading.Lock()

    def use_project_config(self, config: ProjectConfig) -> None:
        """Called under the shared admission lock, with no active tasks."""
        with self._lock:
            self.config = config
            self._preflights.clear()

    def list_profiles(self) -> list[dict]:
        return self.profiles.list()

    def audit_tm(self, payload: Mapping[str, Any]) -> dict:
        from localizer.application.tm_audit import audit_tm

        if set(payload) - {"variant", "scope"} or not isinstance(payload.get("variant", ""), str):
            raise ValueError("Expected only a resource variant and audit scope")
        self._validate_variant(payload)
        if not self._audit_lock.acquire(blocking=False):
            raise ValueError("A TM audit is already running")
        try:
            return audit_tm(self.config, scope=payload.get("scope", "active"))
        finally:
            self._audit_lock.release()

    def evaluate_quality(self, payload: Mapping[str, Any]) -> dict:
        from localizer.application.eval_cases import case_index, manifest
        from localizer.application.quality_eval import evaluate

        self._validate_variant(payload)
        if payload.get("validate_only") is True:
            if set(payload) - {"variant", "cases", "suite", "validate_only"}:
                raise ValueError("Case validation takes only inline cases and a suite")
            suite = payload.get("suite", "dev")
            return manifest(case_index(payload.get("cases"), suite), suite)
        if set(payload) - {"variant", "cases", "candidates", "baseline", "suite"}:
            raise ValueError("Expected inline evaluation data only")
        return evaluate(payload.get("cases"), payload.get("candidates"),
                        review_threshold=self.config.tm.review_threshold,
                        baseline=payload.get("baseline"), suite=payload.get("suite", "dev"))

    def save_profile(self, payload: Mapping[str, Any]) -> dict:
        variant = self._validate_variant(payload)
        return self.profiles.save({**payload, "variant": variant})

    def _request(self, payload: Mapping[str, Any]) -> _RunRequest:
        variant = self._validate_variant(payload)
        return _RunRequest(
            _validate_version(payload.get("version")),
            _validate_mode(payload.get("mode")),
            _source_path(payload.get("source_path")),
            TaskProfileStore._dotenv_path(payload.get("dotenv_path")),
            variant,
        )

    def _plan(self, request: _RunRequest, *, warmup: bool = False):
        config = self._overridden_config(request.source, request.version)
        runtime = None
        with _task_env(request.dotenv_path):
            runner = self.runner_factory(config)
            plan = runner.plan()
            if warmup and not (isinstance(plan, TranslationPlan) and plan.requires_review):
                prepare = getattr(runner, "prepare_translation_runtime", None)
                if callable(prepare) and plan.as_dict().get("pending_units", 0) > 0:
                    source = getattr(prepare(), "resolved_source", None)
                    runtime = {
                        "tokenizer_ready": True,
                        "tokenizer_source": str(source) if source is not None else None,
                    }
        return config, plan, runtime

    def preflight(self, payload: Mapping[str, Any]) -> dict:
        """只读扫描资源和 TM，不调用 Provider、不创建 run 工作区。"""
        started_with = self.config
        request = self._request(payload)
        config, plan, runtime = self._plan(request, warmup=True)
        preflight_id = uuid.uuid4().hex
        result = {
            "preflight_id": preflight_id,
            "created_at": _now(),
            **request.fields(),
            **plan.as_dict(),
        }
        result["stale_formal"] = self._stale_formal_preview(config, plan)
        if runtime is not None:
            result["runtime"] = runtime
        with self._lock:
            if self.config is not started_with:
                raise ValueError("项目配置已变化，请重新预检。")
            self._preflights[preflight_id] = result
            # 预检是短生命周期页面状态，限制内存中最多保留最近 20 份。
            stale = sorted(
                self._preflights.values(), key=lambda item: item["created_at"]
            )[:-20]
            for item in stale:
                self._preflights.pop(item["preflight_id"], None)
        return dict(result)

    def _onboarding(self, payload: Mapping[str, Any], *, applying: bool = False):
        self._validate_variant(payload)
        allowed = {"variant", "seed", "fingerprint", "accepted_by" if applying else "template"}
        if set(payload) - allowed:
            raise ValueError("use the configured resource root and an optional inline Seed")
        service = TMOnboarding(self.config)
        try:
            seed = service.loader.load_payload(payload["seed"]) if "seed" in payload else None
        except TMSeedImportRefused as exc:
            raise ValueError(str(exc)) from exc
        return service, seed

    def preview_onboarding(self, payload: Mapping[str, Any]) -> dict:
        service, seed = self._onboarding(payload)
        review = service.preview(seed)
        if payload.get("template"):
            if payload.get("fingerprint") != review.summary["fingerprint"]:
                raise ValueError("资源或 TM 已变化，请重新预检后下载模板。")
            return review.template()
        return review.as_dict()

    def apply_onboarding(self, payload: Mapping[str, Any]) -> dict:
        with self._maintenance_lock:
            service, seed = self._onboarding(payload, applying=True)
            if self._is_busy():
                raise ValueError("有任务正在运行，请等待结束后再修改共享 TM。")
            try:
                receipt = service.apply(
                    seed, fingerprint=payload.get("fingerprint"),
                    accepted_by=payload.get("accepted_by"),
                )
            except TMGuardError as exc:
                raise ValueError(str(exc)) from exc
            with self._lock:
                self._preflights.clear()
            return receipt

    def confirm_stale(self, payload: Mapping[str, Any]) -> dict:
        """人工确认资源更新后失效的 formal 记录，并按需恢复原 checkpoint。"""
        variant = self._validate_variant(payload)
        run_id = str(payload.get("run_id") or "").strip()
        preflight_id = str(payload.get("preflight_id") or "").strip()
        if bool(run_id) == bool(preflight_id):
            raise ValueError("confirm-stale requires exactly one of run_id or preflight_id")

        with self._maintenance_lock:
            if self._is_busy():
                raise ValueError("有任务正在运行；请等待结束后再修改共享 TM")
            request = self._stale_request(run_id) if run_id else self._preflight(preflight_id)
            params = self._request(request)
            config, plan, _ = self._plan(params)
            if preflight_id and plan.fingerprint != request["plan_fingerprint"]:
                raise ValueError(_PLAN_CHANGED)
            preview = self._stale_formal_preview(config, plan)
            confirmation = request.get("confirmation" if run_id else "stale_formal") or {}
            backup_path, removed = self._retire_confirmed(
                config, plan, preview, confirmation, run_id or preflight_id,
            )
            audit = {
                "schema_version": 1,
                "confirmed_at": _now(),
                "variant": variant,
                "run_id": run_id or None,
                "preflight_id": preflight_id or None,
                "backup": str(backup_path) if backup_path else None,
                "removed": removed,
                "entries": preview["entries"],
            }
            workspace = self.config.paths.workspace
            audit_path = (
                workspace / "runs" / run_id / "review" / "stale-formal-retirement.json"
                if run_id else workspace / "web" / "stale-formal-retirements" / f"{preflight_id}.json"
            )
            AtomicIO.write_json(audit_path, audit)
            if run_id:
                audit["task"] = self.submit({**params.fields(), "run_id": run_id})
            else:
                with self._lock:
                    self._preflights.pop(preflight_id, None)
            return audit

    def _retire_confirmed(self, config, plan, preview, confirmation, label):
        # Even an empty approval must never authorize newly observed rows. The
        # storage layer checks row tokens again inside the write transaction.
        actual = set(preview["identities"])
        if actual != set(confirmation.get("identities") or ()):
            raise ValueError("stale formal candidates changed; inspect and confirm again")
        tokens = {
            item["stable_identity"]: item["old_row_token"]
            for item in confirmation.get("entries") or ()
            if item.get("stable_identity") and item.get("old_row_token")
        }
        if set(tokens) != actual:
            raise ValueError(
                "stale formal confirmation has no complete TM row snapshot; "
                "run a new preflight and confirm again"
            )
        if not actual:
            return None, 0
        entries = [e for e in self._plan_entries(plan) if e.stable_identity in actual]
        backup = self._backup_tm(config, label)
        with SQLiteTranslationMemory(config.tm.database) as tm:
            return backup, tm.retire_stale_formal_entries(
                entries, expected_identities=actual, expected_rows=tokens,
            )

    def _preflight(self, preflight_id: str) -> dict:
        with self._lock:
            preflight = self._preflights.get(preflight_id)
        if preflight is None:
            raise ValueError("unknown or expired preflight_id; run preflight again")
        return preflight

    def _stale_request(self, run_id: str) -> Mapping[str, Any]:
        validate_run_id(run_id)
        request_path = (
            self.config.paths.workspace / "runs" / run_id / "task-request.json"
        )
        previous = json.loads(AtomicIO.read_text(request_path))
        if not isinstance(previous, Mapping):
            raise ValueError("task snapshot must be a JSON object")
        if previous.get("status") not in {"failed", "waiting_confirmation"}:
            raise ValueError("run is not waiting for stale formal confirmation")
        error = previous.get("error") or {}
        if not isinstance(error, Mapping) or error.get("type") != "StaleFormalEntryError":
            raise ValueError("run is not blocked by stale formal entries")
        return previous

    def stale_for_run(self, run_id: str) -> dict:
        """为旧版写成 failed 的 StaleFormalEntryError 即时重建确认清单。"""
        config, plan, _ = self._plan(self._request(self._stale_request(run_id)))
        return self._stale_formal_preview(config, plan)

    @staticmethod
    def _plan_entries(plan) -> list[TMEntry]:
        return _retirement_candidates(getattr(plan, "resources", ()))

    def _stale_formal_preview(self, config: ProjectConfig, plan) -> dict:
        candidates = self._plan_entries(plan)
        # 预检承诺只读；新项目尚无 TM 时也不能顺手创建目录/数据库。
        with SQLiteTranslationMemory(config.tm.database, read_only=True) as tm:
            identities = tm.stale_formal_identities(candidates)
            rows = tm.rows_for(identities)
        current = {entry.stable_identity: entry for entry in candidates}
        entries = []
        for identity in identities:
            old = rows.get(identity)
            new = current.get(identity)
            if old is None or new is None:
                continue
            entries.append(
                {
                    "stable_identity": identity,
                    "relative_path": new.relative_path,
                    "logical_key": new.logical_key,
                    "origin": old.get("origin"),
                    "review_state": old.get("review_state"),
                    "old_source": old.get("source_text"),
                    "new_source": new.source_text,
                    "old_translation": old.get("translation"),
                    "old_row_token": SQLiteTranslationMemory.row_revision_token(old),
                }
            )
        return {
            "count": len(entries),
            "requires_confirmation": bool(entries),
            "identities": [entry["stable_identity"] for entry in entries],
            "entries": entries,
        }

    @staticmethod
    def _backup_tm(config: ProjectConfig, label: str) -> Path:
        safe_label = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-._")[:48]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        destination = (
            config.tm.database.parent
            / "backups"
            / f"tm-before-stale-confirm-{safe_label}-{stamp}.sqlite3"
        ).resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise FileExistsError(f"backup already exists: {destination}")
        with closing(sqlite3.connect(str(config.tm.database))) as source:
            with closing(sqlite3.connect(str(destination))) as target:
                source.backup(target)
        return destination

    def submit(self, payload: Mapping[str, Any]) -> dict:
        # 与 stale formal 维护共用一把锁：确认页完成“复核→备份→退休→恢复”期间，
        # 不能从另一个请求缝隙插入新任务。RLock 允许确认流程在锁内恢复原任务。
        with self._maintenance_lock:
            request = self._request(payload)
            preflight_id = str(payload.get("preflight_id") or "").strip() or None
            fingerprint = request.fingerprint(self._preflight(preflight_id)) if preflight_id else None
            if preflight_id and self._preflight(preflight_id).get("requires_review"):
                raise ValueError("请先复核冲突译文并重新预检。")
            return self._queue_run(
                self._run_id(payload), request,
                preflight_id=preflight_id, expected_plan_fingerprint=fingerprint,
            )

    def submit_rebuild(self, payload: Mapping[str, Any]) -> dict:
        with self._maintenance_lock:
            variant = self._validate_variant(payload)
            parent_id = validate_run_id(str(payload.get("parent_run_id") or "").strip())
            mode = _validate_mode(payload.get("mode"))
            run_id = self._run_id(payload)
            if run_id == parent_id:
                raise ValueError("rebuild must create a new run; parent runs are immutable")
            parent = self.config.paths.workspace / "runs" / parent_id
            if not parent.is_dir():
                raise FileNotFoundError(f"parent run does not exist: {parent_id}")
            inherited, source, dotenv = self._parent_request(parent)
            version = _validate_version(payload.get("version") or inherited)
            request = _RunRequest(version, mode, source, dotenv, variant)
            return self._queue_run(run_id, request, parent_run_id=parent_id)

    def _run_id(self, payload: Mapping[str, Any]) -> str:
        return validate_run_id(str(payload.get("run_id") or self._default_run_id()).strip())

    def _queue_run(
        self,
        run_id: str,
        request: _RunRequest,
        *,
        preflight_id: Optional[str] = None,
        expected_plan_fingerprint: Optional[str] = None,
        parent_run_id: Optional[str] = None,
    ) -> dict:
        # Both callers hold _maintenance_lock. Do not hold the registry lock here:
        # recovering an interrupted request without owner.lock consults task().
        path = self.config.paths.workspace / "runs" / run_id
        resumed = original = None
        if path.exists():
            if parent_run_id is not None:
                raise FileExistsError(f"child run_id already exists: {run_id}")
            original = self._read_resume(path, request.mode)
            resumed = self._validate_resume(
                path, version=request.version, mode=request.mode,
                source=request.source, dotenv_path=request.dotenv_path, original=original,
            )
        task = {"task_id": uuid.uuid4().hex}
        if parent_run_id is not None:
            task.update(kind="rebuild", parent_run_id=parent_run_id)
        task.update(
            run_id=run_id,
            project_id=self.config.project.id,
            release_variant=self.config.build.variant,
            release_env=self.config.build.compatibility_metadata.env,
            **request.fields(), preflight_id=preflight_id,
            expected_plan_fingerprint=expected_plan_fingerprint, resumed_from_task_id=resumed,
        )
        run = partial(self._run, request, run_id, expected_plan_fingerprint, parent_run_id)
        self._claim_run(path)
        return self._enqueue(
            task, run, path / "task-request.json",
            release=partial(self._release_run, path), original=original,
        )

    def submit_publish(self, payload: Mapping[str, Any]) -> dict:
        with self._maintenance_lock:
            return self._submit_publish(payload)

    def _submit_publish(self, payload: Mapping[str, Any]) -> dict:
        """Queue an explicit publish for an existing, verified release run."""
        variant = self._validate_variant(payload)
        run_id = str(payload.get("run_id") or "").strip()
        validate_run_id(run_id)
        if not self.config.publish.targets:
            raise ValueError("config.publish.targets is empty; nothing to publish")
        release_dir = self.config.paths.output / "release" / run_id
        manifests = sorted(release_dir.glob("*.manifest.json"))
        if len(manifests) != 1:
            raise ValueError(
                f"release run must contain exactly one internal manifest: {release_dir}"
            )
        bundle = ReleaseBundle.load(manifests[0])
        bundle.verify()
        request_path = self.config.paths.workspace / "runs" / run_id / "task-request.json"
        dotenv_path = None
        if request_path.is_file():
            raw = json.loads(AtomicIO.read_text(request_path))
            if isinstance(raw, Mapping):
                dotenv_path = TaskProfileStore._dotenv_path(raw.get("dotenv_path"))
        if self._publishing(run_id):
            raise ValueError(f"publish is already queued or running for {run_id}")
        task = {
            "task_id": uuid.uuid4().hex,
            "kind": "publish",
            "run_id": run_id,
            "manifest": str(manifests[0]),
            "dotenv_path": dotenv_path,
            "variant": variant,
        }
        publish = partial(self._publish, manifests[0], dotenv_path)
        return self._enqueue(task, publish, request_path.with_name("publish-result.json"))

    def _parent_request(self, parent_path: Path) -> tuple[str, Path, Optional[str]]:
        request_path = parent_path / "task-request.json"
        if request_path.is_file():
            try:
                previous = json.loads(AtomicIO.read_text(request_path))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(
                    f"parent task request is unreadable: {request_path}"
                ) from exc
            if not isinstance(previous, Mapping):
                raise ValueError("parent task request must be a JSON object")
            version = _validate_version(previous.get("version"))
            source = _source_path(previous.get("source_path"), label="parent source_path")
            dotenv_path = TaskProfileStore._dotenv_path(previous.get("dotenv_path"))
            return version, source, dotenv_path

        # CLI 创建的父运行没有 WebUI 请求快照；这种情况下复用 Dashboard 当前
        # 已投影的项目配置。多变体项目在 server 构造时已经 for_variant()。
        if self.config.paths.source is None:
            raise ValueError(
                "parent run has no task-request.json and project has no active source"
            )
        source = Path(self.config.paths.source).resolve(strict=True)
        return _validate_version(self.config.project.game_version), source, None

    @staticmethod
    def _read_resume(run_path: Path, mode: BuildMode) -> bytes:
        if mode is not BuildMode.PREVIEW:
            raise FileExistsError(
                f"run_id already exists: {run_path.name}; release runs are immutable"
            )
        try:
            return AtomicIO.read_bytes(run_path / "task-request.json")
        except OSError as exc:
            raise FileExistsError(
                f"run_id already exists and has no readable failed task: {run_path.name}"
            ) from exc

    def _validate_resume(
        self,
        run_path: Path,
        *,
        version: str,
        mode: BuildMode,
        source: Path,
        dotenv_path: Optional[str],
        original: Optional[bytes] = None,
    ) -> Optional[str]:
        """只有参数完全一致、没有存活写入者的 preview 可以复用自己的 checkpoint。"""
        if original is None:
            original = self._read_resume(run_path, mode)
        try:
            previous = json.loads(original.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise FileExistsError(
                f"run_id already exists and has no readable failed task: {run_path.name}"
            ) from exc
        if not isinstance(previous, Mapping):
            raise FileExistsError(
                f"run_id already exists and has no readable task snapshot: {run_path.name}"
            )
        status = previous.get("status")
        if status not in _RESUMABLE_STATES:
            raise FileExistsError(
                f"run_id already exists and is not resumable (status={status!r}): "
                f"{run_path.name}"
            )
        if status in _INTERRUPTED_STATES and self._is_live(previous, run_path):
            raise FileExistsError(
                f"run {run_path.name} 仍在运行中 —— 这不是中断，是并发重入。"
            )
        if not (run_path / "checkpoint.json").is_file():
            raise FileExistsError(
                f"run {run_path.name} has no checkpoint to resume"
            )
        try:
            previous_source = Path(str(previous.get("source_path"))).resolve(strict=True)
        except (OSError, TypeError, ValueError) as exc:
            raise ValueError("failed task source_path is no longer valid") from exc
        expected = (
            str(previous.get("version")),
            str(previous.get("mode")),
            previous_source,
            previous.get("dotenv_path"),
            str(previous.get("variant") or self.variant),
        )
        actual = (version, mode.value, source, dotenv_path, self.variant)
        if expected != actual:
            raise ValueError(
                "failed run parameters differ from this request; use a new run_id"
            )
        previous_task_id = previous.get("task_id")
        return str(previous_task_id) if previous_task_id else None

    _owner_is_alive = staticmethod(_owner_is_alive)

    def _claim_run(self, run_path: Path) -> None:
        try:
            run_path.mkdir(parents=True)
        except FileExistsError:
            if not run_path.is_dir():
                raise
            created = False
        else:
            created = True
        try:
            _claim(run_path / _OWNER_LOCK, _now(), self._owner_is_alive)
        except OSError:
            if created:
                with suppress(OSError):
                    run_path.rmdir()  # Only our still-empty directory.
            raise

    def _release_run(self, run_path: Path) -> None:
        with suppress(OSError):
            (run_path / _OWNER_LOCK).unlink(missing_ok=True)
            # A rejected fresh request left no snapshot or checkpoint.
            if not (run_path / "task-request.json").exists():
                run_path.rmdir()

    def _is_live(self, previous: Mapping[str, Any], run_path: Path) -> bool:
        # The workspace owner is authoritative across dashboard processes.
        lock = run_path / _OWNER_LOCK
        if lock.exists():
            return self._owner_is_alive(_read_owner(lock))
        task_id = previous.get("task_id")
        live = self.task(str(task_id)) if task_id else None
        return bool(live and live.get("status") in _INTERRUPTED_STATES)

    def _run(
        self, request: _RunRequest, run_id: str,
        expected_fingerprint: Optional[str], parent_run_id: Optional[str],
    ) -> dict:
        mode = request.mode
        runner = None
        try:
            config = self._overridden_config(request.source, request.version)
            with _task_env(request.dotenv_path):
                runner = self.runner_factory(config)
                if parent_run_id is not None:
                    result = runner.rebuild_from_run(parent_run_id, mode=mode, run_id=run_id)
                elif expected_fingerprint is not None:
                    plan = runner.plan()
                    if plan.fingerprint != expected_fingerprint:
                        raise RuntimeError(_PLAN_CHANGED)
                    result = runner.run(mode=mode, run_id=run_id, plan=plan)
                else:
                    result = runner.run(mode=mode, run_id=run_id)
            return {"status": "completed", "result": self._run_result(result)}
        except QualityGateError as exc:
            # A rejected release is a completed check with no artifact.
            gate = exc.result
            return {"status": "completed", "error": None, "result": {
                "extracted_units": None,
                "tm_hits": None,
                "machine_successes": None,
                "failed_units": gate.failed_unit_count,
                "quality_gate": self._gate_result(gate, False),
                "output_root": str(self.config.paths.output / mode.value / run_id),
                "artifact": None,
            }}
        except StaleFormalEntryError as exc:
            confirmation = {
                "count": len(exc.identities),
                "requires_confirmation": True,
                "identities": list(exc.identities),
                "entries": [],
            }
            if runner is not None:
                try:
                    confirmation = self._stale_formal_preview(config, runner.plan())
                except Exception:
                    pass  # Missing row tokens prevent retirement until the next preflight.
            return {**_failure(exc), "status": "waiting_confirmation", "confirmation": confirmation}

    @staticmethod
    def _gate_result(gate, passed: bool) -> dict:
        return {"passed": passed, "error_count": gate.error_count,
                "failed_unit_count": gate.failed_unit_count}

    def _run_result(self, result) -> dict:
        build = result.build
        gate = build.quality_gate
        return {
            **_run_counts(result, units_key="extracted_units"),
            "quality_gate": self._gate_result(gate, gate.passed),
            "output_root": str(build.output_root),
            **_bundle_paths(build),
            "rebuild": result.rebuild.as_dict() if getattr(result, "rebuild", None) else None,
        }

    def _publish(self, manifest: Path, dotenv_path: Optional[str]) -> dict:
        with _task_env(dotenv_path):
            results = PublishOrchestrator(security=self.config.security).publish(
                ReleaseBundle.load(manifest), self.config.publish,
            )
        targets = [item.to_dict() for item in results]
        return {"status": "completed", "error": None, "result": {
            "passed": all(item.succeeded for item in results),
            "targets": targets,
            "manifest": str(manifest),
        }}

    def _overridden_config(self, source: Path, version: str) -> ProjectConfig:
        """Keep the same relative_path and TM identity for file, subtree and root scans."""
        data = _model_data(self.config)
        data["project"]["game_version"] = version
        is_file = source.is_file()
        root = self._enclosing_source_root(source) or (source.parent if is_file else source)
        data["paths"]["source"] = root
        relative = source.relative_to(root).as_posix()
        for adapter in data["resources"]["adapters"]:
            if is_file:
                adapter.update(include=[relative], exclude=[])
            elif relative != ".":
                adapter["include"] = [_scope_pattern(relative, p) for p in adapter["include"]]
        overridden = _validate_project_config(data)
        # active_variant 是运行期 PrivateAttr，不参与 model_dump/parse；这里若不
        # 恢复，路径虽然仍在 pts 工作区，Runner/Manifest 的可观测变体却会变空。
        object.__setattr__(overridden, "_active_variant", self.variant)
        return overridden

    def _enclosing_source_root(self, source: Path) -> Optional[Path]:
        """选中项落在哪个已配置的源根里。

        **当前激活的根优先**，不按目录深度。多变体项目里 `paths.source` 已经被
        `for_variant()` 投影成激活变体的根；按深度挑会让 live 与 live/pts 这种
        嵌套布局出事：面板跑在 variant=live 时选中 live/pts 下的文件，会被判给
        pts 根，`relative_path` 比整目录跑法少一层 —— R14 换个形状又回来了。

        落在激活根之外、却属于另一个变体时**拒绝**而不是静默切换：那是两套
        不同的坐标，该由人明确指定 variant。
        """
        paths = self.config.paths
        active = paths.source
        if active is None and paths.sources:
            raise ValueError(
                "多变体项目必须先选定变体（for_variant）才能投影任务源路径："
                f"可选 {sorted(paths.sources)}。未选定时无法判断该用哪一套坐标。"
            )
        if active is not None:
            resolved = Path(active).resolve()
            if source.is_relative_to(resolved):
                return resolved
        for name, candidate in (paths.sources or {}).items():
            if candidate is None:
                continue
            other = Path(candidate).resolve()
            if source.is_relative_to(other):
                raise ValueError(
                    f"{source} 属于变体 {name!r}（{other}），但面板当前激活的源根是 "
                    f"{active}。两个变体是两套坐标；请用对应变体启动 Dashboard，"
                    f"不要让它静默按另一套坐标入库。"
                )
        return None

    def _validate_variant(self, payload: Mapping[str, Any]) -> str:
        """确保请求体选择的资源变体与当前 TaskService 一致。"""
        raw = payload.get("variant")
        requested = (
            self.variant
            if raw is None or str(raw).strip() == ""
            else str(raw).strip()
        )
        if requested != self.variant:
            raise ValueError(
                f"request variant {requested!r} does not match active variant "
                f"{self.variant!r}"
            )
        return self.variant

    @staticmethod
    def _default_run_id() -> str:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-")
        return timestamp + uuid.uuid4().hex[:6]
