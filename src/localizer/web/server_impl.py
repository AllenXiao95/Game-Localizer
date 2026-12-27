"""观测面板与受控本地任务启动器的 HTTP 服务。

刻意只用标准库：面板不应该给这个项目引入 Web 框架依赖，也要能在没装可选依赖的
机器上打开。默认只绑定 127.0.0.1。写接口仅用于保存项目配置和无凭据任务预设、启动/增量重建既有
ProjectRunner，以及 QA 缺陷的单人定点修复；本模块仍不提供多人审核流程、stage 修改或
凭据编辑能力。
"""
from __future__ import annotations

import ipaddress
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from localizer.config import load_project_config
from localizer.config.models import ProjectConfig

from localizer.application.review_log import LogRevisionMismatch

from .collector import DashboardCollector
from .project_config import ConfigConflict, ProjectSettings, local_request
from .prompt_workbench import PROMPT_POSTS, prompt_request
from .review import ReviewConflict, ReviewService, ReviewUnavailable
from .review_recovery import recovery_operations, safe_revert
from .tasks import TaskProfileStore, TaskService
from .version_history import suggested_game_version

STATIC_ROOT = Path(__file__).resolve().parent / "static"

# 任务方法名和成功状态来自固定白名单，不能由请求指定方法名。
_TASK_POSTS = {
    "/api/tm/audit": ("audit_tm", HTTPStatus.OK),
    "/api/quality/evaluate": ("evaluate_quality", HTTPStatus.OK),
    "/api/tm/onboard/preview": ("preview_onboarding", HTTPStatus.OK),
    "/api/tm/onboard/apply": ("apply_onboarding", HTTPStatus.OK),
    "/api/task-profiles": ("save_profile", HTTPStatus.CREATED),
    "/api/tasks/preflight": ("preflight", HTTPStatus.OK),
    "/api/tasks/confirm-stale": ("confirm_stale", HTTPStatus.OK),
    "/api/tasks/run": ("submit", HTTPStatus.ACCEPTED),
    "/api/tasks/rebuild": ("submit_rebuild", HTTPStatus.ACCEPTED),
    "/api/tasks/publish": ("submit_publish", HTTPStatus.ACCEPTED),
}
_CONFIG_POSTS = {"/api/config/validate", "/api/config/save", "/api/config/tokenizer/download"}
_POST_ROUTES = {
    *_CONFIG_POSTS,
    *PROMPT_POSTS,
    *_TASK_POSTS,
    "/api/review/recheck",
    "/api/review/decisions",
    "/api/review/commit",
    "/api/review/unify",
    "/api/review/unify-majorities",
    "/api/review/glossary-exclude",
    "/api/review/revert",
}

# 审查提交一次最多 100 条编辑，每条译文可以很长；默认 64 KB 装不下。
_BODY_LIMITS = {
    **{route: 16 << 20 for route in PROMPT_POSTS},
    "/api/tm/audit": 1024,
    "/api/quality/evaluate": 4 << 20,
    "/api/tm/onboard/preview": 8 << 20,
    "/api/tm/onboard/apply": 8 << 20,
    "/api/review/commit": 1 << 20,
    "/api/review/decisions": 1 << 20,
    "/api/review/recheck": 1 << 20,
}


class _PayloadTooLarge(ValueError):
    """请求体超限。单独一类，好映射成 413 而不是 400。"""


# 超出上限之后还愿意读走多少字节，**只为了让 413 能送达**。
# 不读就直接关连接，客户端会在还没写完 body 时撞上 RST，看到的是
# ConnectionReset 而不是我们的错误响应；不设上限地读，又等于把攻击者
# 想让我们读的字节数全读完。这个余量只覆盖「稍微超一点」的正常客户端。
_DRAIN_MARGIN = 1 << 16


class _Handler(BaseHTTPRequestHandler):
    server_version = "localizer-dashboard"
    protocol_version = "HTTP/1.1"
    read_only_reason: Optional[str] = None

    def __init__(
        self,
        *args,
        collectors: Dict[str, DashboardCollector],
        task_services: Dict[str, TaskService],
        reviews: Dict[str, ReviewService],
        default_variant: str,
        **kwargs,
    ) -> None:
        self._collectors = collectors
        self._task_services = task_services
        self._reviews = reviews
        self._default_variant = default_variant
        self.collector = collectors[default_variant]
        self.tasks = task_services.get(default_variant)
        self.review = reviews.get(default_variant)
        super().__init__(*args, **kwargs)

    # 默认实现会把每条请求打到 stderr，跑起来很吵；保留错误日志即可。
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        params = parse_qs(parsed.query)
        try:
            self._activate_variant(self._single(params, "variant"))
            self._dispatch(route, params)
        except BrokenPipeError:
            pass
        except ValueError as exc:
            self._error(exc, HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # 面板不应该因为单个视图异常而整体挂掉
            self._error(exc, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        if not self._task_services or route not in _POST_ROUTES:
            self._method_not_allowed()
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json":
            self._json(
                {"error": "invalid_content_type"},
                status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            )
            return
        if self.headers.get("X-Localizer-Action") != "1":
            self._drain_bounded(65536)
            self.close_connection = True
            self._json({"error": "action_header_required"}, status=HTTPStatus.FORBIDDEN)
            return
        try:
            # 审查提交一次最多 100 条编辑，每条译文可以很长 —— 64 KB 不够。
            limit = _BODY_LIMITS.get(route, 65536)
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > limit:
                raise _PayloadTooLarge(f"request body must be 1-{limit} bytes")
            body = self.rfile.read(length).decode("utf-8")
            if route == "/api/quality/evaluate" or route in PROMPT_POSTS:
                from localizer.application.eval_cases import decode_json
                payload = decode_json(body)
            else:
                payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
            if route in PROMPT_POSTS:
                self._prompt_workbench(route, payload)
                return
            self._activate_variant(payload.get("variant"))
            if route in _CONFIG_POSTS:
                self._project_config(route, payload)
            elif route in _TASK_POSTS:
                method, status = _TASK_POSTS[route]
                result = getattr(self.tasks, method)(payload)
                if method == "confirm_stale" and result.get("task") is not None:
                    status = HTTPStatus.ACCEPTED
                self._json(result, status=status)
            else:
                self._review_post(route, payload)
        except _PayloadTooLarge as exc:
            # 超限时我们没有读走请求体。HTTP/1.1 是持久连接，直接回响应再关，
            # 客户端往往还在写 body —— 它撞上 RST，看到的是 ConnectionReset
            # 而不是我们的 413。1 MiB 的体在开发机上大多能挤进 socket 缓冲区，
            # 所以「看着是好的」，换个慢一点的 runner 就间歇性失败。
            # 有界读走一点再关：守规矩的客户端拿得到 413，
            # 攻击者也没法让我们把它想让我们读的字节数全读完。
            self._drain_bounded(limit)
            self.close_connection = True
            self._json(
                {"error": "payload_too_large", "message": str(exc)},
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
        except (ReviewConflict, LogRevisionMismatch) as exc:
            # 冲突不是失败：有运行在跑，或者别人先提交了。重新读一遍再来。
            self._error(exc, HTTPStatus.CONFLICT)
        except ReviewUnavailable as exc:
            self._json(
                {"error": "review_unavailable", "message": str(exc)},
                status=HTTPStatus.NOT_FOUND,
            )
        except (ValueError, FileNotFoundError, FileExistsError) as exc:
            self._error(exc, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._error(exc, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _prompt_workbench(self, route: str, payload: dict) -> None:
        if not local_request(self):
            self._json({"error": "local_workbench_only"}, status=HTTPStatus.FORBIDDEN)
            return
        variant = payload.get("variant", self._default_variant)
        if not isinstance(variant, str) or variant not in self._task_services:
            self._json({"error": "invalid_variant"}, status=HTTPStatus.BAD_REQUEST)
            return
        from localizer.application.prompt_proposal import WorkbenchError
        try:
            result = prompt_request(self.server.project_settings, variant, route, payload)
        except ConfigConflict as exc:
            self._error(exc, HTTPStatus.CONFLICT)
        except WorkbenchError as exc:
            self._error(exc, HTTPStatus.BAD_REQUEST)
        except Exception:
            # Never echo a filesystem path, configuration, parser input or evaluation text.
            self._json({"error": "prompt_unavailable", "message": "无法读取或更新提示词材料，请检查项目文件。"},
                       status=HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            self._json(result)

    def _project_config(self, route: str, payload: Optional[dict] = None, *, query=None) -> None:
        if not self.tasks or not local_request(self):
            self._json({"error": "local_configuration_only"}, status=HTTPStatus.FORBIDDEN)
            return
        settings = self.server.project_settings
        variant = self.collector.config.active_variant
        try:
            if route == "/api/config/tokenizer":
                result = settings.check_tokenizer(variant, self._single(query, "model"),
                                                  self._single(query, "revision"))
            elif route == "/api/config/tokenizer/download":
                result = settings.download_tokenizer(variant, payload)
            elif payload is None:
                result = settings.read(variant)
            else:
                result = settings.update(variant, payload, save=route == "/api/config/save")
        except ConfigConflict as exc:
            self._error(exc, HTTPStatus.CONFLICT)
        except ValueError as exc:
            self._error(exc, HTTPStatus.BAD_REQUEST)
        except Exception:
            # Never echo a parser traceback, configuration contents or credentials.
            self._json({"error": "config_unavailable", "message": "配置不可用，请检查项目文件。"},
                       status=HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            self._json(result)

    def _drain_bounded(self, limit: int) -> None:
        """读走并丢弃至多 `limit + _DRAIN_MARGIN` 字节。"""
        try:
            remaining = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            return
        budget = min(max(remaining, 0), limit + _DRAIN_MARGIN)
        while budget > 0:
            chunk = self.rfile.read(min(budget, 65536))
            if not chunk:
                break
            budget -= len(chunk)

    def _method_not_allowed(self) -> None:
        self._json(
            {"error": "method_not_allowed",
             "message": "仅项目配置、任务预设保存、本地任务启动与 QA 缺陷定点修复支持 POST；"
                        "批量人工翻译与校对仍在 ParaTranz 完成"},
            status=HTTPStatus.METHOD_NOT_ALLOWED,
        )

    def _respond(self, payload, missing: str) -> None:
        if payload is None:
            self._json({"error": "not_found", "message": missing}, status=HTTPStatus.NOT_FOUND)
        else:
            self._json(payload)

    def _review_get(self, run_id: str, tail: str, params: dict) -> None:
        service = self.review
        if service is None:
            self._json({"available": False, "reason": "审查视图只在回环地址上启用"})
            return
        view = tail[len("review"):].lstrip("/")
        try:
            if not view or view == "session":
                result = service.session(run_id)
            elif view == "glossary":
                result = service.glossary_clusters(run_id)
            elif view == "glossary-units":
                result = service.glossary_units(run_id, self._single(params, "cluster_id") or "")
            elif view == "groups":
                majority = self._single(params, "has_majority")
                result = service.groups(
                    run_id,
                    limit=self._int(params, "limit", 100),
                    offset=self._int(params, "offset", 0),
                    has_majority=None if majority is None else majority == "1",
                    query=self._single(params, "q") or "",
                )
            elif view == "units":
                result = service.units(
                    run_id,
                    code=self._single(params, "code") or "empty_translation",
                    limit=self._int(params, "limit", 200),
                    offset=self._int(params, "offset", 0),
                )
            elif view == "unit":
                unit = service.unit(run_id, self._single(params, "stable_identity") or "")
                self._respond(unit, "该词条不在本次运行的审查索引里")
                return
            elif view == "decisions":
                result = service.decisions(run_id, limit=self._int(params, "limit", 100))
            elif view == "recovery":
                result = recovery_operations(
                    service,
                    run_id,
                    action=self._single(params, "action") or "unify",
                    limit=self._int(params, "limit", 100),
                )
            else:
                self._respond(None, view)
                return
            self._json(result)
        except ReviewUnavailable as exc:
            self._json({"available": False, "reason": str(exc)})

    def _review_post(self, route: str, payload: dict) -> None:
        service = self.review
        if service is None:
            self._method_not_allowed()
            return
        run_id = str(payload.get("run_id", ""))
        revision = payload.get("expected_log_revision")
        if route == "/api/review/recheck":
            self._json(service.recheck(
                run_id, dict(payload.get("edits") or {}), scope=payload.get("scope"),
            ))
            return
        if route == "/api/review/decisions":
            self._json(service.mark(
                run_id, list(payload.get("items") or []), expected_log_revision=revision,
            ))
            return

        audit = {"reason": str(payload.get("reason", "")), "expected_log_revision": revision}
        if route == "/api/review/commit":
            result = service.commit(
                run_id,
                dict(payload.get("edits") or {}),
                **audit,
                accepted_debt=payload.get("accepted_debt"),
                allow_remote_override=bool(payload.get("allow_remote_override")),
            ).as_dict()
        elif route == "/api/review/unify":
            result = service.unify(
                run_id,
                str(payload.get("group_id", "")),
                str(payload.get("translation", "")),
                **audit,
                allow_remote_override=bool(payload.get("allow_remote_override")),
            ).as_dict()
        elif route == "/api/review/unify-majorities":
            result = service.unify_majorities(run_id, **audit)
        elif route == "/api/review/glossary-exclude":
            result = service.exclude_glossary_scope(
                run_id, str(payload.get("cluster_id", "")), str(payload.get("path_glob", "")),
                **audit,
            )
        elif route == "/api/review/revert":
            result = safe_revert(service, run_id, list(payload.get("decision_ids") or []), **audit)
        else:  # pragma: no cover —— 白名单已经挡住
            self._method_not_allowed()
            return
        self._json(result)

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    do_DELETE = do_PATCH = do_PUT

    # ------------------------------------------------------------------ route

    def _dispatch(self, route: str, params: dict) -> None:
        if route == "/":
            self._static("index.html", "text/html; charset=utf-8")
        elif route == "/api/overview":
            self._json(self.collector.overview())
        elif route in ("/api/config", "/api/config/tokenizer"):
            self._project_config(route, query=params)
        elif route == "/api/runs":
            runs = self.collector.list_runs()
            self._json({
                "runs": runs,
                "suggested_version": suggested_game_version(self.collector.config, runs),
            })
        elif route == "/api/task-profiles":
            profiles = {
                "enabled": self.tasks is not None,
                "profiles": self.tasks.list_profiles() if self.tasks else [],
            }
            if self.read_only_reason:
                profiles["read_only_reason"] = self.read_only_reason
            self._json(profiles)
        elif route == "/api/tasks":
            self._json({
                "enabled": self.tasks is not None,
                "tasks": self.tasks.list_tasks() if self.tasks else [],
            })
        elif route == "/api/tasks/stale-formal":
            if self.tasks is None:
                self._method_not_allowed()
            else:
                self._json(self.tasks.stale_for_run(self._single(params, "run_id") or ""))
        elif route.startswith("/api/tasks/"):
            task_id = unquote(route[len("/api/tasks/"):])
            self._respond(self.tasks.task(task_id) if self.tasks else None, "未知任务")
        elif route == "/api/file":
            raw = self._single(params, "path")
            payload = self.collector.read_text_file(unquote(raw)) if raw else None
            self._respond(payload, "文件不存在或不在工作区/输出目录内")
        elif route.startswith("/api/runs/"):
            run_id, _, tail = route[len("/api/runs/"):].partition("/")
            run_id = unquote(run_id)
            if tail.startswith("review"):
                self._review_get(run_id, tail, params)
                return
            if tail == "qa":
                payload = self.collector.qa_issues(
                    run_id,
                    severity=self._single(params, "severity"),
                    code=self._single(params, "code"),
                    query=self._single(params, "q"),
                    limit=self._int(params, "limit", 200),
                    offset=self._int(params, "offset", 0),
                )
            elif not tail:
                payload = self.collector.run_detail(run_id)
            else:
                payload = None
            self._respond(payload, f"未知运行：{run_id}")
        else:
            self._respond(None, route)

    def _activate_variant(self, value: object) -> None:
        requested = str(value or self._default_variant).strip()
        if requested not in self._collectors:
            choices = sorted(name for name in self._collectors if name)
            raise ValueError(
                f"unknown variant {requested!r}; available: {choices or ['(single source)']}"
            )
        self.collector = self._collectors[requested]
        self.tasks = self._task_services.get(requested)
        self.review = self._reviews.get(requested)

    @staticmethod
    def _single(params: dict, key: str) -> Optional[str]:
        values = params.get(key)
        return values[0] if values else None

    @staticmethod
    def _int(params: dict, key: str, default: int) -> int:
        raw = params.get(key)
        if not raw:
            return default
        try:
            return int(raw[0])
        except (TypeError, ValueError):
            return default

    # ----------------------------------------------------------------- render

    def _error(self, exc: Exception, status: HTTPStatus) -> None:
        self._json({"error": type(exc).__name__, "message": str(exc)}, status=status)

    def _json(self, payload, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send(body, "application/json; charset=utf-8", status)

    def _static(self, name: str, content_type: str) -> None:
        path = STATIC_ROOT / name
        if not path.is_file():
            self._json({"error": "missing_asset", "message": name},
                       status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        body = path.read_bytes()
        if name == "index.html":
            # Keep the HTTP response self-contained under the existing inline-only CSP,
            # while allowing the recovery slice to live in a small separately-tested
            # source file instead of making the already large dashboard HTML larger.
            extension = STATIC_ROOT / "review-recovery.js"
            if extension.is_file():
                marker = b"</body>"
                if marker not in body:
                    self._json(
                        {"error": "invalid_asset", "message": "index.html has no </body>"},
                        status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    )
                    return
                script = b"\n<script>\n" + extension.read_bytes() + b"\n</script>\n"
                body = body.replace(marker, script + marker, 1)
        self._send(body, content_type)

    def _send(self, body: bytes, content_type: str,
              status: HTTPStatus = HTTPStatus.OK) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 面板完全自包含，不加载任何外部资源。
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; img-src data:",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            # 请求体没读完就回了响应（例如 413）。必须显式告诉客户端别复用，
            # 否则残留字节会被当成下一个请求。
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


class DashboardBindError(RuntimeError):
    pass


class DashboardServer:
    handler_class = _Handler
    review_service_class = ReviewService

    def _review_options(self) -> dict:
        return {}

    def __init__(
        self,
        collector: DashboardCollector,
        host: str = "127.0.0.1",
        port: int = 8765,
        enable_tasks: Optional[bool] = None,
        *,
        base_config: Optional[ProjectConfig] = None,
    ) -> None:
        if enable_tasks is None:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = host.lower() == "localhost"
            enable_tasks = loopback
        self.collectors, base_workspace = self._variant_scopes(collector, base_config)
        self.default_variant = collector.config.active_variant
        if not self.collectors.get(self.default_variant):
            self.default_variant = ""
        self.collector = self.collectors[self.default_variant]

        # 不同资源变体共享同一 SQLite TM，因此所有 variant 必须进入同一个
        # 单 worker 队列；否则 RU/PT 页面各自排队仍可能同时写 TM。
        self._task_executor = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="localizer-task")
            if enable_tasks
            else None
        )
        shared_profiles = TaskProfileStore(base_workspace) if enable_tasks else None
        self._tm_maintenance_lock = threading.RLock()
        self.task_services = {
            name: TaskService(
                item.config,
                executor=self._task_executor,
                profiles=shared_profiles,
                is_busy=self._tasks_busy,
                maintenance_lock=self._tm_maintenance_lock,
            )
            for name, item in self.collectors.items()
        } if enable_tasks else {}
        self.tasks = self.task_services.get(self.default_variant)

        # 审查与文件读取仍按 variant 隔离；忙碌判据则覆盖所有变体。
        self.reviews = {
            name: self.review_service_class(
                item.config,
                output_root=item.output,
                workspace_root=item.workspace,
                is_busy=self._tasks_busy,
                **self._review_options(),
            )
            for name, item in self.collectors.items()
        } if enable_tasks else {}
        self.review = self.reviews.get(self.default_variant)
        try:
            self._httpd = ThreadingHTTPServer(
                (host, port),
                partial(
                    self.handler_class,
                    collectors=self.collectors,
                    task_services=self.task_services,
                    reviews=self.reviews,
                    default_variant=self.default_variant,
                ),
            )
        except OSError as exc:
            self._stop_tasks()
            # Windows 上 10013/10048 很常见：Hyper-V、WSL 或 WinNAT 会成段保留动态端口，
            # 报出来的却是「权限不足」，很容易被误判成要管理员权限。
            raise DashboardBindError(
                f"无法在 {host}:{port} 启动面板：{exc}。\n"
                f"该端口可能被占用或被系统保留。换一个端口：--port 8080，"
                f"或用 --port 0 让系统分配。\n"
                f"Windows 可用 `netsh interface ipv4 show excludedportrange protocol=tcp` "
                f"查看被保留的区间。"
            ) from exc
        self._httpd.project_settings = ProjectSettings(
            self.collectors, self.task_services, self.reviews, self._tm_maintenance_lock, self._tasks_busy,
        )
        self._thread: Optional[threading.Thread] = None

    def _tasks_busy(self) -> bool:
        """有 queued/running 的任务时禁止审查写入。

        TM 是单写者，而且跑到一半的运行会读到半截数据。
        """
        return any(service._local_busy() for service in self.task_services.values())

    @staticmethod
    def _variant_scopes(
        collector: DashboardCollector,
        base_config: Optional[ProjectConfig] = None,
    ) -> tuple[dict[str, DashboardCollector], Path]:
        variants = collector.config.paths.variants
        if not variants:
            return {"": collector}, Path(collector.config.paths.workspace)
        # 各变体和共享预设来自同一份未投影配置，避免重复追加 /live/pts。
        base = base_config if base_config is not None else load_project_config(collector.config_path)
        collectors = {
            name: DashboardCollector(
                base.for_variant(name),
                collector.config_path,
                collector.repo_root,
                read_live_tm=collector.read_live_tm,
            )
            for name in sorted(variants)
        }
        return collectors, Path(base.paths.workspace)

    @property
    def address(self) -> Tuple[str, int]:
        return self._httpd.server_address[0], self._httpd.server_address[1]

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}/"

    def start_background(self) -> "DashboardServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def _stop_tasks(self) -> None:
        for service in self.task_services.values():
            service.shutdown()
        if self._task_executor is not None:
            self._task_executor.shutdown(wait=False, cancel_futures=False)

    def stop(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._httpd.shutdown()
        self._httpd.server_close()
        self._stop_tasks()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> "DashboardServer":
        return self.start_background()

    def __exit__(self, *exc_info) -> None:
        self.stop()


class VariantRequired(ValueError):
    """多变体项目没说清要看哪个变体。"""


def build_collector(
    config_path: Path,
    repo_root: Optional[Path] = None,
    *,
    variant: Optional[str] = None,
) -> DashboardCollector:
    """构造面板收集器。

    多目录项目（只配 `paths.sources`）**必须先投影成单目录配置**，否则有两个
    后果，而且第二个更安静也更糟：

    1. `paths.source` 是 None，`overview()` 在 `_path_status(None)` 直接
       `TypeError: expected str, bytes or os.PathLike object, not NoneType`；
    2. 就算把崩溃挡掉，`paths.workspace` / `paths.output` 指的是**根目录**，
       而 run 实际落在 `<root>/<variant>/` 下 —— 面板会正常打开、然后显示
       「没有运行」。那读起来像「什么都没跑过」，而不是「你在看错的目录」。

    `for_variant()` 已经做了这件事，dashboard 此前从来没调过它。
    """
    config_path = Path(config_path).resolve()
    config = load_project_config(config_path)
    try:
        config = config.for_variant(variant)
    except ValueError as exc:
        raise VariantRequired(
            f"{exc}\n"
            f"面板启动时需要一个初始资源目录：用 `--variant <名字>` 指定，"
            f"或在 project.yaml 里设 `paths.default_variant`；启动后可在页面切换。"
        ) from exc
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    return DashboardCollector(config, config_path, root)


def serve(config_path: Path, *, host: str = "127.0.0.1", port: int = 8765,
          repo_root: Optional[Path] = None, variant: Optional[str] = None) -> None:
    collector = build_collector(config_path, repo_root, variant=variant)
    _run_server(DashboardServer(collector, host, port))


def _run_server(server: DashboardServer) -> None:
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
