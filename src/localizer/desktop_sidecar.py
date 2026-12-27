"""Dashboard process for a desktop host. Stdout is the handshake channel."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import webbrowser
from contextlib import closing
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

from pydantic import ValidationError

from localizer.config.loader import ConfigLoadError, load_project_config, read_project_config
from localizer.web import DashboardCollector, DashboardServer
from localizer.web.server import DashboardBindError


def _handshake(project_id: str, port: int, config_path: Path, writable: bool) -> dict:
    return {
        "protocol_version": 2 if writable else 1,
        "pid": os.getpid(),
        "port": port,
        "project_id": project_id,
        "config_path": str(config_path),
        "mode": "read_write" if writable else "read_only",
    }


class _DesktopSession:
    def __init__(self, busy):
        self.token = secrets.token_hex(32)
        self.busy = busy
        self.lock = threading.Lock()
        self.in_flight = False
        self.closing = False


class _DesktopHandler(DashboardServer.handler_class):
    @property
    def read_only_reason(self):
        return None if self.server.desktop_session else "desktop"

    def _discard_rejected_body(self) -> None:
        # Reply before waiting for any data. Closing with a patch still arriving can
        # reset the connection on Windows and hide the 403/405/409 from the window.
        try:
            self.connection.settimeout(0.25)
            self._drain_bounded(0)
        except OSError:
            pass  # The response already requested connection close.

    def _authorized(self, session: _DesktopSession) -> bool:
        # The exact loopback authority excludes DNS rebinding. The per-window
        # token travels in the iframe fragment and in same-origin request headers.
        host = f"127.0.0.1:{self.server.server_port}"
        token = self.headers.get("X-Localizer-Session", "")
        if self.headers.get("Host") == host and secrets.compare_digest(
            token.encode("utf-8"), session.token.encode("ascii")
        ):
            return True
        self.close_connection = True
        self._json({"error": "desktop_session_required"}, HTTPStatus.FORBIDDEN)
        self._discard_rejected_body()
        return False

    def render_index_html(self, html: str) -> str:
        html = super().render_index_html(html)
        if self.server.desktop_session:
            bootstrap = (
                "<script>window.localizerDesktopSession = "
                "new URLSearchParams(location.hash.slice(1)).get('session') || '';</script>"
            )
            html = html.replace("</head>", bootstrap + "</head>", 1)
        return html

    def _method_not_allowed(self) -> None:
        # The read-only server rejects writes before reading their request bodies.
        self.close_connection = True
        super()._method_not_allowed()
        self._discard_rejected_body()

    def _dispatch(self, route: str, params: dict) -> None:
        session = self.server.desktop_session
        if session and route != "/" and not self._authorized(session):
            return
        if route == "/api/health":
            self._json(_handshake(
                self.collector.config.project.id, self.server.server_port,
                self.collector.config_path, session is not None,
            ))
            return
        super()._dispatch(route, params)

    def do_POST(self) -> None:
        session = self.server.desktop_session
        if session is None:
            super().do_POST()
            return
        if not self._authorized(session):
            return
        route = urlsplit(self.path).path
        if route == "/_desktop/prepare-close":
            with session.lock:
                allowed = not session.in_flight and not session.busy()
                if allowed:
                    session.closing = True
            if allowed:
                self._json({"ready": True})
                return
        else:
            with session.lock:
                allowed = not (session.closing or session.in_flight)
                if route.rstrip("/") == "/api/tasks/preflight" and session.busy():
                    allowed = False
                if allowed:
                    session.in_flight = True
            if allowed:
                self.close_connection = True
                try:
                    super().do_POST()
                finally:
                    with session.lock:
                        session.in_flight = False
                return
        self.close_connection = True
        self._json({
            "error": "desktop_busy",
            "message": "项目有正在处理的操作或排队任务，请等它结束后再试。",
        }, HTTPStatus.CONFLICT)
        self._discard_rejected_body()


class _DesktopServer(DashboardServer):
    handler_class = _DesktopHandler

    def __init__(self, collector, *, base_config, writable):
        super().__init__(collector, host="127.0.0.1", port=0, enable_tasks=writable, base_config=base_config)
        self._httpd.desktop_session = _DesktopSession(self._tasks_busy) if writable else None

    @property
    def session(self):
        return self._httpd.desktop_session


def _serve(
    config_path: Path, variant: str | None, open_browser: bool, *, managed: bool,
    project_root: Path | None, writable: bool,
) -> int:
    try:
        path = config_path.resolve(strict=True)
    except (OSError, RuntimeError):
        print("The selected project YAML does not exist or cannot be accessed.", file=sys.stderr)
        return 2
    if not path.is_file() or (managed and path.suffix.lower() not in {".yaml", ".yml"}):
        print("Select a regular .yaml or .yml project file.", file=sys.stderr)
        return 2
    if project_root is not None:
        try:
            root = project_root.resolve(strict=True)
            inside = root.is_dir() and path.is_relative_to(root)
        except (OSError, RuntimeError):
            inside = False
        if not inside:
            print("The selected project is no longer in the selected directory.", file=sys.stderr)
            return 2
    base = load_project_config(path) if writable else read_project_config(path)
    try:
        selected = base.for_variant(variant)
    except ValueError:
        print("Select a resource variant with --variant or paths.default_variant.", file=sys.stderr)
        return 2
    if writable and os.name == "nt":
        # A new project may select its first tokenizer in the settings UI.
        # Initialize NumPy before this thread blocks on the control pipe:
        # importing it first from a Windows HTTP worker can hang.
        try:
            import numpy
        except ImportError:
            pass  # The existing preflight reports missing tokenizer dependencies.
    collector = DashboardCollector(selected, path, path.parent, read_live_tm=writable)
    with _DesktopServer(collector, base_config=base, writable=writable) as server:
        # Use the public renderer so a missing catalog or mandatory script fails startup.
        with closing(HTTPConnection(*server.address, timeout=5)) as connection:
            connection.request("GET", "/")
            with connection.getresponse() as response:
                response.read()
                if response.status != 200:
                    print("Cannot load the packaged Dashboard assets.", file=sys.stderr)
                    return 1
        hello = _handshake(selected.project.id, server.address[1], path, writable)
        if server.session:
            hello["session_token"] = server.session.token
        print(json.dumps(hello), flush=True)
        if open_browser:
            url = f"http://127.0.0.1:{server.address[1]}/"
            print(f"Dashboard: {url}\nType shutdown or close this window to exit.", file=sys.stderr)
            webbrowser.open(url)
        # The supervising parent holds stdin open. EOF also covers an unexpected exit.
        for line in sys.stdin:
            if line.strip() == "shutdown":
                break
    return 0


def _init_project(root: Path) -> int:
    """One managed, offline operation. Report only fixed messages on the control pipe."""
    from localizer.application.project_init import initialize_project, validate_project_id

    try:
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        line = stream.readline(65537)
        if not line or len(line) > 65536:
            raise ValueError("invalid request size")
        spec = json.loads(line)
        if not isinstance(spec, dict) or set(spec) != {
            "project_id", "name", "game_version", "source", "source_locale",
            "target_locale", "adapters", "adapter_options",
        }:
            raise ValueError("unknown project settings")
        validate_project_id(spec["project_id"])
        parent = root.resolve(strict=True)
        target = parent / spec["project_id"]
        if not parent.is_dir() or target.resolve().parent != parent:
            raise ValueError("invalid project location")
        source = Path(spec.pop("source"))
        if not source.is_absolute() or not source.is_dir():
            print("invalid-source", flush=True)
            return 2
        if target.is_relative_to(source.resolve()):
            print("overlap", flush=True)
            return 2
        initialize_project(target, source=source, **spec)
    except FileExistsError:
        print("exists", flush=True)
        return 2
    except PermissionError:
        print("permission", flush=True)
        return 2
    except (ConfigLoadError, TypeError, AttributeError, ValueError, OSError, RuntimeError):
        print("invalid", flush=True)
        return 2
    print("created", flush=True)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="localizer-sidecar")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("desktop-init", help="Create one project for the desktop host")
    create.add_argument("--project-root", type=Path, required=True)
    create.add_argument("--managed", action="store_true", required=True)
    desktop = commands.add_parser("desktop-server", help="Serve the local project Dashboard")
    desktop.add_argument("--config", type=Path, required=True)
    desktop.add_argument("--project-root", type=Path, help="Require the resolved project file to remain under this directory")
    desktop.add_argument("--variant")
    host = desktop.add_mutually_exclusive_group()
    host.add_argument("--open-browser", action="store_true", help="Open the ready Dashboard in the default browser")
    host.add_argument("--managed", action="store_true", help="Wait for the desktop host to attach process cleanup")
    desktop.add_argument("--enable-tasks", action="store_true", help="Enable task actions for the desktop host")
    desktop.add_argument("--port", type=int, choices=[0], default=0, help="Assign a free loopback port")
    args = parser.parse_args(argv)
    if args.command == "desktop-init":
        if getattr(sys.stdin, "buffer", sys.stdin).readline(16) not in (b"start\n", "start\n"):
            return 1
        return _init_project(args.project_root)
    if args.enable_tasks and not args.managed:
        parser.error("--enable-tasks requires --managed")
    try:
        # If the host dies between spawn and Windows job assignment, the pipe
        # closes here before any configuration is read or port is opened.
        if args.managed and sys.stdin.readline() != "start\n":
            return 1
        return _serve(args.config, args.variant, args.open_browser, managed=args.managed,
                      project_root=args.project_root, writable=args.enable_tasks)
    except ConfigLoadError as exc:
        # YAML and validation exceptions can include the values in the user's file.
        reason = "Cannot read or validate the selected project YAML."
        if isinstance(exc.__cause__, ValidationError):
            for issue in exc.__cause__.errors():
                loc = tuple(issue["loc"])
                if loc[:2] == ("resources", "adapters") and loc[-1:] == ("type",):
                    reason = "Invalid or unavailable resource adapter type."
                    break
        print(reason, file=sys.stderr)
        return 2
    except (DashboardBindError, OSError, HTTPException):
        print("Cannot start or communicate with the local Dashboard.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
