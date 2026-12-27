"""Exercise the delivered ZIP on a private Win32 desktop. Requires pywin32 and websocket-client."""
import base64
import ctypes
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pywintypes
import websocket
import win32api
import win32con
import win32event
import win32gui
import win32job
import win32process
import win32service
import yaml
from tokenizers import Tokenizer
from tokenizers.models import WordLevel


HTTP = build_opener(ProxyHandler({}))
EXIT_LIMIT = 5


def eventually(probe, description, timeout=20):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = probe()
        if value:
            return value
        time.sleep(0.06)
    raise AssertionError("Timed out waiting for " + description)


def get_json(url):
    with HTTP.open(url, timeout=3) as response:
        return json.load(response)


def endpoint(url, route):
    address = urlsplit(url)
    token = parse_qs(address.fragment)["session"][0]
    return Request(address._replace(path="/" + route, query="", fragment="").geturl(),
                   headers={"X-Localizer-Session": token})


def dashboard_json(url, route):
    with HTTP.open(endpoint(url, route), timeout=4) as response:
        return json.load(response)

class DevTools:
    def __init__(self, url):
        self.socket = websocket.create_connection(url, timeout=5, suppress_origin=True, http_no_proxy=["127.0.0.1"])
        self.serial = 0

    def call(self, method, params=None, session=None):
        self.serial += 1
        request = {"id": self.serial, "method": method, "params": params or {}}
        if session:
            request["sessionId"] = session
        self.socket.send(json.dumps(request))
        while True:
            reply = json.loads(self.socket.recv())
            if reply.get("id") == self.serial:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply["result"]

    def evaluate(self, expr, session, context=None):
        args = {"expression": expr, "returnByValue": True, "awaitPromise": True}
        if context:
            args["contextId"] = context
        result = self.call("Runtime.evaluate", args, session)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"].get("text", "JavaScript error"))
        return result["result"].get("value")


class Window:
    def __init__(self, desktop, desktop_name, exe, profile, settings=None):
        self.desktop = desktop
        self.exe = exe
        info = win32process.STARTUPINFO()
        info.lpDesktop = desktop_name
        settings = settings or profile / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "LOCALAPPDATA": str(settings), "WEBVIEW2_USER_DATA_FOLDER": str(profile),
               "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": "--remote-debugging-port=0 --disable-background-networking"}
        # Keep this test job alive throughout every process and port assertion.
        # Only dispose() closes it, to collect this profile's WebView2 helpers.
        self.job = win32job.CreateJobObject(None, "LocalizerQA-" + uuid.uuid4().hex)
        try:
            limits = win32job.QueryInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation, limits)
            self.process, thread, self.pid, _ = win32process.CreateProcess(
                str(exe), subprocess.list2cmdline([str(exe)]), None, None, False,
                win32con.CREATE_UNICODE_ENVIRONMENT | win32con.CREATE_SUSPENDED, env, str(exe.parent), info,
            )
            try:
                win32job.AssignProcessToJobObject(self.job, self.process)
                win32process.ResumeThread(thread)
            except BaseException:
                win32api.TerminateProcess(self.process, 42)
                win32event.WaitForSingleObject(self.process, 5000)
                self.process.Close()
                raise
            finally:
                thread.Close()
        except BaseException:
            self.job.Close()
            raise
        self.cdp = None
        try:
            def debugger():
                if self.exited():
                    raise AssertionError("Window exited at startup: " + str(win32process.GetExitCodeProcess(self.process)))
                # WebView2 can remove temporary profile folders between scandir
                # and descent. Re-probe this profile within the original deadline.
                try:
                    for file in profile.rglob("DevToolsActivePort"):
                        lines = file.read_text().splitlines()
                        if len(lines) == 2:
                            return DevTools(f"ws://127.0.0.1:{int(lines[0])}{lines[1]}")
                except FileNotFoundError:
                    return None
            self.cdp = eventually(debugger, "this WebView2 profile", 30)
            def target():
                items = self.cdp.call("Target.getTargets")["targetInfos"]
                return next((x for x in items if x["type"] == "page" and "tauri.localhost" in x["url"]), None)
            page = eventually(target, "local Tauri launcher")
            self.page = self.cdp.call("Target.attachToTarget", {"targetId": page["targetId"], "flatten": True})["sessionId"]
            eventually(lambda: self.js("document.querySelector('#choose')?.disabled === false"), "project picker")
        except BaseException:
            self.dispose()
            raise

    def js(self, expr):
        return self.cdp.evaluate(expr, self.page)

    def hwnd(self, dialog):
        try:
            windows = self.desktop.EnumDesktopWindows()
        except pywintypes.error:
            return None
        for hwnd in windows:
            try:
                if win32process.GetWindowThreadProcessId(hwnd)[1] != self.pid:
                    continue
                if dialog and win32gui.GetClassName(hwnd) == "#32770" and win32gui.IsWindowVisible(hwnd):
                    return hwnd
                if not dialog and win32gui.GetWindowText(hwnd) == "Game Localizer":
                    return hwnd
            except pywintypes.error as exc:
                # A transient window may close after EnumDesktopWindows.
                if exc.winerror != 1400:  # ERROR_INVALID_WINDOW_HANDLE
                    raise

    def choose(self, path, directory=False, *, button=None):
        button = button or ("#chooseDirectory" if directory else "#choose")
        eventually(lambda: self.js(f"!document.querySelector('{button}').disabled"), "enabled project picker")
        self.js(f"document.querySelector('{button}').click()")
        dialog = eventually(lambda: self.hwnd(True), "this window's native file chooser")
        if path is None:
            win32gui.PostMessage(dialog, win32con.WM_COMMAND, win32con.IDCANCEL, 0)
            eventually(lambda: self.js("!document.querySelector('#choose').disabled"), "cancelled selection")
            return
        def filename():
            # File name edit in the common item dialog, inside the File name combo (0x47c).
            edits = []
            def visit(hwnd, _):
                if win32gui.GetClassName(hwnd) == "Edit" and win32gui.IsWindowVisible(hwnd):
                    edits.append(hwnd)
            win32gui.EnumChildWindows(dialog, visit, None)
            for edit in edits:
                parent = win32gui.GetParent(edit)
                while parent and parent != dialog:
                    if win32gui.GetDlgCtrlID(parent) in (0x47c, 0x480):
                        return edit
                    parent = win32gui.GetParent(parent)
            return edits[0] if len(edits) == 1 else None
        edit = eventually(filename, "file name edit")
        win32gui.SendMessage(edit, win32con.WM_SETTEXT, 0, str(path))
        win32gui.PostMessage(dialog, win32con.WM_COMMAND, win32con.IDOK, 0)
        if directory:
            # In a folder picker the first OK may navigate to the typed location.
            # Confirm again only once its breadcrumb shows the requested directory.
            last_ok = time.monotonic()
            def folder_selected():
                nonlocal last_ok
                if not win32gui.IsWindow(dialog):
                    return True
                if time.monotonic() - last_ok < 0.4:
                    return False
                addresses = []
                def visit(hwnd, _):
                    if win32gui.GetClassName(hwnd) == "ToolbarWindow32" and win32gui.GetDlgCtrlID(hwnd) == 1001:
                        buf = ctypes.create_unicode_buffer(32768)
                        ctypes.windll.user32.SendMessageW(hwnd, win32con.WM_GETTEXT, len(buf), ctypes.byref(buf))
                        addresses.append(buf.value.casefold())
                win32gui.EnumChildWindows(dialog, visit, None)
                if any(address.endswith(str(path).casefold()) for address in addresses):
                    edit = filename()
                    if edit:
                        # Empty text confirms the currently displayed folder even
                        # when Windows remembered it as the dialog's initial path.
                        win32gui.SendMessage(edit, win32con.WM_SETTEXT, 0, "")
                        win32gui.PostMessage(dialog, win32con.WM_COMMAND, win32con.IDOK, 0)
                        last_ok = time.monotonic()
                return False
            eventually(folder_selected, "native folder selection")
        else:
            eventually(lambda: not win32gui.IsWindow(dialog), "file chooser to close")
        eventually(lambda: not self.js("window.__TAURI__.core.invoke('session_status')")["browsing"],
                   "native selection recorded")

    def select_game(self, key):
        name = json.dumps(str(key))
        eventually(lambda: self.js("!document.querySelector('#project').disabled"), "enabled game selector")
        self.js("(()=>{const s=document.querySelector('#project'); s.value=" + name +
                ";if(!s.value) throw Error('Missing project');s.dispatchEvent(new Event('change'));})()")
        eventually(lambda: self.js("window.__TAURI__.core.invoke('session_status')")["selected"] == str(key),
                   "native project selection")

    def ready(self, project_id=None, config_path=None):
        def state():
            view = self.js("({src:document.querySelector('#dashboard').getAttribute('src'),"
                           "error:document.querySelector('#status').dataset.error==='true' && document.querySelector('#status').textContent})")
            if view["error"]:
                raise AssertionError(view["error"])
            if view["src"] and project_id:
                try:
                    health = dashboard_json(view["src"], "api/health")
                    if health["project_id"] == project_id and (config_path is None or Path(health["config_path"]).samefile(config_path)):
                        return view["src"]
                    return None
                except OSError:
                    return None
            return view["src"]
        return eventually(state, "verified Dashboard URL")

    def dashboard_js(self, url, expr):
        url = url.split("#", 1)[0]
        infos = self.cdp.call("Target.getTargets")["targetInfos"]
        iframe = next((x for x in infos if x["type"] == "iframe" and x["url"].startswith(url)), None)
        if iframe:
            session = self.cdp.call("Target.attachToTarget", {"targetId": iframe["targetId"], "flatten": True})["sessionId"]
            try:
                return self.cdp.evaluate(expr, session)
            finally:
                self.cdp.call("Target.detachFromTarget", {"sessionId": session})
        tree = self.cdp.call("Page.getFrameTree", session=self.page)["frameTree"]
        for entry in tree.get("childFrames", []):
            frame = entry["frame"]
            if frame["url"].startswith(url):
                world = self.cdp.call("Page.createIsolatedWorld", {"frameId": frame["id"]}, self.page)
                return self.cdp.evaluate(expr, self.page, world["executionContextId"])

    def rendered_project(self, url, expected="Tauri QA"):
        expr = "document.querySelector('#projectChip')?.textContent || ''"
        return eventually(lambda: (text if expected in (text := self.dashboard_js(url, expr) or "") else None),
                          "the selected project's name inside the Dashboard")

    def error(self, expected):
        def state():
            data = self.js("({msg:document.querySelector('#status').textContent,failed:document.querySelector('#status').dataset.error,"
                           "src:document.querySelector('#dashboard').getAttribute('src'),retry:!document.querySelector('#choose').disabled})")
            if data["failed"] == "true" and expected in data["msg"]:
                assert data["src"] is None and data["retry"], data
                return data["msg"]
        return eventually(state, expected, 22)

    def screenshot(self, path):
        data = self.cdp.call("Page.captureScreenshot", {"format": "png"}, self.page)
        path.write_bytes(base64.b64decode(data["data"]))

    def exited(self):
        return win32event.WaitForSingleObject(self.process, 0) == win32con.WAIT_OBJECT_0

    def close(self, force):
        if force:
            win32api.TerminateProcess(self.process, 41)
        else:
            win32gui.PostMessage(eventually(lambda: self.hwnd(False), "main HWND"), win32con.WM_CLOSE, 0, 0)

    def dispose(self):
        if self.cdp:
            self.cdp.socket.close(timeout=0.3)
        if not self.exited():
            dialog = self.hwnd(True)
            if dialog:
                win32gui.PostMessage(dialog, win32con.WM_COMMAND, win32con.IDCANCEL, 0)
            hwnd = self.hwnd(False)
            if hwnd:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            if not hwnd or win32event.WaitForSingleObject(self.process, 3500) != win32con.WAIT_OBJECT_0:
                win32api.TerminateProcess(self.process, 42)
                win32event.WaitForSingleObject(self.process, 5000)
        self.process.Close()
        self.job.Close()


def released(port):
    with socket.socket() as sock:
        # A refused localhost connection can take a second on Windows. Binding
        # exclusively verifies that a new process can actually reclaim this port.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def await_child_exit(handle, port):
    return win32event.WaitForSingleObject(handle, 0) == win32con.WAIT_OBJECT_0 and released(port)


def timed_close(window, hello, force):
    handle = win32api.OpenProcess(win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION |
                                  win32con.PROCESS_VM_READ, False, hello["pid"])
    try:
        image = Path(win32process.GetModuleFileNameEx(handle, 0))
        assert image.samefile(window.exe.parent / "localizer-sidecar.exe"), image
        start = time.monotonic()
        window.close(force)
        eventually(lambda: window.exited() and await_child_exit(handle, hello["port"]), "process and port release", EXIT_LIMIT)
        return round((time.monotonic() - start) * 1000)
    finally:
        handle.Close()


def verify_library(opened, scratch, example, result_dir):
    root = scratch / "多个游戏"
    settings = scratch / "目录设置"
    first = Path("分组") / "中文游戏" / "project.yaml"
    second = Path("另一个") / "project.yaml"
    broken = Path("格式有误") / "project.yaml"
    for key, project_id, display_name, encoding in (
        (first, "library-first", "Tauri QA First", "utf-8-sig"),
        (second, "library-second", "Tauri QA Second", "utf-8"),
    ):
        folder = root / key.parent
        shutil.copytree(example, folder)
        file = root / key
        file.write_text(file.read_text("utf-8").replace("tauri-qa-game", project_id)
                        .replace("Tauri QA", display_name), encoding)
    (root / broken).parent.mkdir()
    (root / broken).write_text("project: [", "utf-8")
    (root / "ignore.yaml").write_text("project: {id: ignore}", "utf-8")

    def options(window):
        return window.js("Array.from(document.querySelector('#project').options,o=>o.value).filter(Boolean)")

    def choose_and_check(window, key, project_id):
        window.select_game(key)
        url = window.ready(project_id, root / key)
        hello = dashboard_json(url, "api/health")
        assert Path(hello["config_path"]).samefile(root / key)
        return url, hello

    with opened(settings=settings) as window:
        window.choose(root, directory=True)
        expected = {str(first), str(second), str(broken)}
        eventually(lambda: set(options(window)) == expected, "nested game choices")
        assert window.js("document.querySelector('#dashboard').getAttribute('src')") is None
        window.screenshot(result_dir / "library.png")
        url, hello = choose_and_check(window, first, "library-first")
        window.rendered_project(url, "Tauri QA First")
        handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, hello["pid"])
        try:
            window.select_game(second)
            eventually(lambda: await_child_exit(handle, hello["port"]), "previous game's service and port", EXIT_LIMIT)
        finally:
            handle.Close()
        url = window.ready("library-second")
        hello = dashboard_json(url, "api/health")
        try:
            window.rendered_project(url, "Tauri QA Second")
        except AssertionError:
            window.screenshot(result_dir / "library-second-timeout.png")
            raise
        window.screenshot(result_dir / "library-dashboard.png")
        copy = root / "副本" / "project.yaml"
        copy.parent.mkdir()
        shutil.copyfile(root / second, copy)
        window.js("document.querySelector('#refresh').click()")
        eventually(lambda: set(options(window)) == expected | {str(copy.relative_to(root))}, "refreshed list")
        assert dashboard_json(window.ready(), "api/health") == hello
        choose_and_check(window, copy.relative_to(root), "library-second")
        window.select_game(broken)
        window.error("YAML 格式无效")
        _, hello = choose_and_check(window, second, "library-second")
        timed_close(window, hello, False)
    with opened(settings=settings) as restored:
        url = restored.ready("library-second")
        assert Path(dashboard_json(url, "api/health")["config_path"]).samefile(root / second)
        assert set(options(restored)) == expected | {str(copy.relative_to(root))}
        (root / second).rename((root / second).with_suffix(".old"))
        restored.js("document.querySelector('#refresh').click()")
        eventually(lambda: str(second) not in options(restored), "removal reflected in project list")
        eventually(lambda: restored.js("document.querySelector('#dashboard').getAttribute('src')") is None,
                   "removed project's Dashboard closed")
        empty = scratch / "新的项目根目录"
        empty.mkdir()
        restored.choose(empty, directory=True)
        eventually(lambda: "没有找到 project.yaml" in restored.js("document.querySelector('#status').textContent"),
                   "empty directory feedback")
        shutil.copytree(example, empty, dirs_exist_ok=True)
        restored.js("document.querySelector('#refresh').click()")
        url = restored.ready("tauri-qa-game")
        config = empty / "project.yaml"
        assert Path(dashboard_json(url, "api/health")["config_path"]).samefile(config)
        config.write_text(config.read_text("utf-8").replace("tauri-qa-game", "edited-game"), "utf-8")
        restored.js("document.querySelector('#refresh').click()")
        restored.ready("edited-game")
    return {"nestedProjects": True, "bomProjectRendered": True, "previousServiceReleased": True,
            "refreshPreservedService": True, "badProjectRecoverable": True, "restoredLastProject": True,
            "removedProjectCleared": True, "duplicateProjectIdsSelectable": True, "emptyRoot": True,
            "singleRootConfigOpened": True, "changedConfigReloaded": True}


@contextmanager
def tokenizer_hub(scratch):
    """Exercise the packaged Hub client with real tokenizer files on loopback only."""
    sha = "ab12" * 10
    files = {
        "tokenizer.json": Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]")).to_str().encode(),
        "tokenizer_config.json": json.dumps({
            "tokenizer_class": "PreTrainedTokenizerFast", "unk_token": "[UNK]",
        }).encode(),
    }
    transfers = []

    class Hub(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if self.headers.get("Authorization"):
                self.send_error(403)
                return
            if path == "/api/models/harbor/local/revision/main":
                body = json.dumps({
                    "id": "harbor/local", "sha": sha, "private": False,
                    "siblings": [{"rfilename": n} for n in [*files, "model.safetensors", "weights.bin"]],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            else:
                prefix = "/harbor/local/resolve/" + sha + "/"
                name = path.removeprefix(prefix)
                transfers.append((self.command, name))
                if name not in files:
                    self.send_error(404)
                    return
                body = files[name]
                self.send_response(200)
                self.send_header("X-Repo-Commit", sha)
                self.send_header("ETag", '"' + hashlib.sha256(body).hexdigest() + '"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        do_HEAD = do_GET

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Hub) as hub:
        thread = threading.Thread(target=hub.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {
                "HF_ENDPOINT": f"http://127.0.0.1:{hub.server_port}", "NO_PROXY": "127.0.0.1,localhost",
                "HF_HOME": str(scratch / "hf-home"), "HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "0",
                "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
            }):
                yield sha, transfers
        finally:
            hub.shutdown()
            thread.join(5)


def verify_onboarding(opened, scratch, result_dir):
    root, source = scratch / "新项目根目录", scratch / "港湾资源"
    root.mkdir()
    source.mkdir()
    data = [{"id": 1, "en": "Exit", "zh": "退出"}, {"id": 2, "en": "Start", "zh": ""}]
    resource = source / "menu.json"
    resource.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    original = resource.read_bytes()
    with tokenizer_hub(scratch) as (sha, transfers), opened(settings=scratch / "新游戏设置") as window:
        window.choose(root, directory=True)
        eventually(lambda: window.js("!document.querySelector('#newGame').hidden && !document.querySelector('#newGame').disabled"),
                   "new game action after loading the root")
        window.js("document.querySelector('#newGame').click()")
        window.js("""(()=>{
          const set = (id,value) => {
            const node = document.getElementById(id);
            node.value = value;
            node.dispatchEvent(new Event('input'));
            node.dispatchEvent(new Event('change'));
          };
          set('gameId','harbor'); set('gameName','港湾'); set('gameFormat','paratranz_json');
          set('gameKey','id'); set('gameOriginal','en'); set('gameTranslation','zh');
        })()""")
        window.choose(source, directory=True, button="#browseSource")
        eventually(lambda: window.js("document.querySelector('#gameSource').value") == str(source),
                   "native source picker")
        window.screenshot(result_dir / "new-game.png")
        window.js("document.querySelector('#confirmCreate').click()")
        def created():
            status = window.js("""({
              open: document.querySelector('#newGameDialog').open,
              error: document.querySelector('#createStatus').dataset.error === 'true' &&
                     document.querySelector('#createStatus').textContent
            })""")
            if status["error"]:
                raise AssertionError(status["error"])
            return not status["open"]
        eventually(created, "game creation", 45)
        config = root / "harbor" / "project.yaml"
        url = window.ready("harbor", config)
        window.rendered_project(url, "港湾")
        def dashboard(expression):
            return window.dashboard_js(url, expression)
        assert dashboard("document.body.dataset.view") == "tm"
        dashboard("document.querySelector('#onboardInspect').click()")
        eventually(lambda: dashboard("!document.querySelector('#onboardResult').hidden"), "onboarding preview")
        assert dashboard("document.querySelector('#onboardApply').disabled")
        assert not (config.parent / ".localizer/tm.sqlite").exists()
        dashboard("document.querySelector('#onboardTemplate').click()")
        template = eventually(lambda: dashboard("document.querySelector('#onboardSeedText').value"), "Seed template")
        rows = json.loads(template)["entries"]
        assert [row["logical_key"] for row in rows] == ["1", "2"]
        assert all(not row["translation"] for row in rows)
        dashboard("""(()=>{
          const actor = document.querySelector('#onboardActor');
          actor.value = 'local-reviewer';
          actor.dispatchEvent(new Event('input'));
          document.querySelector('#onboardAttest').click();
          document.querySelector('#onboardApply').click();
        })()""")
        eventually(lambda: dashboard("document.querySelector('#onboardMessage').classList.contains('ok')"),
                   "confirmed seed insertion")
        tm = dashboard_json(url, "api/overview")["tm"]
        assert tm["formal"] == tm["total"] == 1 and not tm["authoritative"]
        assert dashboard("document.querySelector('#tmChip').textContent") == "项目 TM 已连接"
        assert dashboard("document.querySelector('#onboardReview').hidden")
        assert dashboard("document.querySelector('#onboardApply').disabled")
        assert dashboard("document.querySelector('#onboardBody').textContent.includes('coordinate_exact')")
        assert dashboard("Array.from(document.querySelectorAll('#onboardStats strong'), node => Number(node.textContent))") == [2, 1, 0, 1, 0]
        assert original == resource.read_bytes()
        dashboard("document.querySelector('#tmOnboarding').scrollIntoView()")
        window.screenshot(result_dir / "tm-onboarding.png")
        before = config.read_bytes()
        repo = config.parent / ".localizer/cache/tokenizers/models--harbor--local"
        snapshot = repo / "snapshots" / sha
        dashboard("document.querySelector('#configLink').click()")
        eventually(lambda: dashboard("!document.querySelector('#configFields').disabled"), "project settings")
        state = "document.querySelector('#configTokenizerStatus').dataset.status"
        assert dashboard(state) == "builtin"
        dashboard("""(()=>{
          const input = document.querySelector('#configTokenizer');
          input.value = 'harbor/local';
          input.dispatchEvent(new Event('input', {bubbles:true}));
        })()""")
        eventually(lambda: dashboard(state) == "missing", "offline tokenizer cache miss")
        assert not transfers and not snapshot.exists()
        dashboard("document.querySelector('#configTokenizerDownload').scrollIntoView({block:'center'})")
        window.screenshot(result_dir / "tokenizer-missing.png")
        dashboard("document.querySelector('#configTokenizerDownload').click()")
        def downloaded():
            status = dashboard(state)
            if status in ("download-error", "invalid", "unavailable"):
                raise AssertionError(dashboard("document.querySelector('#configTokenizerStatus').textContent"))
            return status == "ready"
        eventually(downloaded, "one-click tokenizer download and encoding", 45)
        assert sorted(name for method, name in transfers if method == "GET") == [
            "tokenizer.json", "tokenizer_config.json",
        ]
        assert all(name in {"tokenizer.json", "tokenizer_config.json"} for _, name in transfers)
        assert dashboard("document.querySelector('#configTokenizerDownload').hidden")
        assert dashboard("document.querySelector('#configTokenizerOptions option').value") == "harbor/local"
        assert before == config.read_bytes()
        window.screenshot(result_dir / "tokenizer-downloaded.png")
        dashboard("""(()=>{
          const fields = {
            'provider.base_url': 'https://translate.example/v1',
            'provider.model': 'harbor-test', 'provider.api_key_env': 'HARBOR_TEST_KEY',
            'project.game_version': '2.1.0', 'provider.tokenizer.model': 'harbor/local',
            'provider.tokenizer.local_files_only': 'true'
          };
          for (const input of document.querySelectorAll('[data-setting]')) {
            if (!(input.dataset.setting in fields)) continue;
            input.value = fields[input.dataset.setting];
            input.dispatchEvent(new Event('input', {bubbles:true}));
          }
        })()""")
        eventually(lambda: dashboard(state) == "ready", "offline tokenizer encoding", 45)
        assert Path(dashboard("document.querySelector('#configTokenizerSource').textContent")) == snapshot
        dashboard("document.querySelector('#configTokenizerGroup').scrollIntoView({block:'center'})")
        window.screenshot(result_dir / "tokenizer-cache.png")
        dashboard("document.querySelector('[data-config-tab=tm]').click()")
        assert dashboard("document.querySelector('#configReferenceCount').hidden")
        dashboard("""(() => {
          const settings = {'prompt.tm_references': 'reviewed', 'prompt.reference_limit': '2',
                            'prompt.reference_tokens': '256', 'tm.review_threshold': '90'};
          for (const field of document.querySelectorAll('[data-setting]')) {
            if (!(field.dataset.setting in settings)) continue;
            field.value = settings[field.dataset.setting];
            field.dispatchEvent(new Event('input', {bubbles:true}));
          }
          document.querySelector('#configReferenceHelp').scrollIntoView({block:'center'});
        })()""")
        assert dashboard("!document.querySelector('#configReferenceCount').hidden")
        window.screenshot(result_dir / "tm-reference-settings.png")
        dashboard("document.querySelector('#configCheck').click()")
        eventually(lambda: dashboard("!document.querySelector('#configPreview').hidden"), "config preview")
        assert dashboard("Array.from(document.querySelectorAll('#configMetrics b'), n => Number(n.textContent))") == [2, 1, 0, 1, 0]
        assert before == config.read_bytes()
        window.screenshot(result_dir / "config-preview.png")
        dashboard("document.querySelector('#configSave').click()")
        eventually(lambda: dashboard("document.querySelector('#configMessage').classList.contains('ok')"),
                   "config applied")
        backup = Path(dashboard("document.querySelector('#configBackup').textContent"))
        assert backup.parent == config.parent / ".localizer/config-backups" and backup.read_bytes() == before
        saved = yaml.safe_load(config.read_bytes())
        assert saved["provider"]["api_key_env"] == "HARBOR_TEST_KEY"
        assert saved["provider"]["tokenizer"]["model"] == "harbor/local"
        assert saved["provider"]["tokenizer"]["local_files_only"] is True
        assert saved["prompt"]["tm_references"] == "reviewed"
        assert saved["prompt"]["reference_limit"] == 2 and saved["prompt"]["reference_tokens"] == 256
        assert saved["tm"]["review_threshold"] == 90
        assert saved["project"]["game_version"] == "2.1.0"
        settings = dashboard_json(url, "api/config")
        assert settings["fields"]["provider.model"] == "harbor-test" and not settings["needs_setup"]
        assert dashboard_json(url, "api/overview")["tm"]["formal"] == 1
        assert original == resource.read_bytes()
        dashboard("window.scrollTo(0,0)")
        window.screenshot(result_dir / "config-saved.png")
        elapsed = timed_close(window, dashboard_json(url, "api/health"), False)
    return {"isolatedProject": True, "sourceUnchanged": True, "formal": 1,
            "configurationSaved": True, "configurationBackupVerified": True,
            "tmReferenceSettings": True,
            "tokenizerCheck": ["builtin", "missing", "ready"],
            "tokenizerDownloadedAndVerified": True, "tokenizerFiles": 2, "weightRequests": 0,
            "templateRows": len(rows), "tmHits": 1, "pending": 1,
            "repeatWriteDisabled": True, "closeMs": elapsed}


def verify_eval_boundaries(dashboard):
    """Exercise the shared offline consumer inside the packaged WebView2 dashboard."""
    dashboard(r"""(() => {
      const get = id => document.getElementById(id);
      const sample = JSON.parse(get('evalCases').value.split('\n')[0]);
      const text = 'Select:\n1) A\n2) B\n[5%] ready';
      const id = 'desktop.boundary.001';
      const test = {schema_version:1, id, source_locale:'en-US', target_locale:'zh-Hans',
        domain:'app-ui', source:'Page %2$*1$d', provenance:sample.provenance, assertions:[
          {name:'placeholder_integrity', severity:'hard', params:{syntax:'printf'}},
          {name:'protocol_complete', severity:'hard', params:{terminator:'---END---'}}]};
      get('evalClear').click();
      get('evalCases').value = JSON.stringify(test);
      get('evalCandidates').value = JSON.stringify({case_id:id, text:'第 %2$*1$d 页\n'+text,
        raw_response:'[1] 第 %2$*1$d 页\n'+text+'\n---END---', metrics:{cost:2}});
      get('evalRun').click();
    })()""")
    eventually(lambda: dashboard("!!document.getElementById('evalReport').value"), "boundary report")
    report = dashboard("JSON.parse(document.getElementById('evalReport').value)")
    assert report["gate_passed"] and report["metrics"]["cost"] == 2
    dashboard("""(() => {
      const baseline = document.getElementById('evalBaseline');
      const previous = JSON.parse(document.getElementById('evalReport').value);
      previous.metrics.cost = 2000;
      baseline.value = JSON.stringify(previous);
      baseline.dispatchEvent(new Event('input'));
      document.getElementById('evalRun').click();
    })()""")
    eventually(lambda: dashboard("document.getElementById('evalMessage').textContent.includes('基线指标')"),
               "inconsistent baseline refused")
    assert dashboard("!document.getElementById('evalReport').value && document.getElementById('evalResults').hidden")


def verify_yaml_onboarding(opened, scratch, result_dir):
    root, source = scratch / "新建配对项目", scratch / "配对资源"
    root.mkdir()
    original = source / "original/Strings/ru.yaml"
    target = source / "localized/Strings/ru.yaml"
    for path in (original, target):
        path.parent.mkdir(parents=True)
    original.write_bytes(b'"#garage:menu/start": "Start"\n"#garage:menu/exit": "Exit"\n')
    target.write_bytes('"#garage:menu/exit": "退出"\n"#garage:menu/start": "开始"\n'.encode())
    (source / "original/empty.yaml").write_bytes(b"version: 3\n")
    (source / "other.yml").write_bytes(b"unknown format\n")
    before = original.read_bytes(), target.read_bytes()
    with opened(settings=scratch / "配对设置") as window:
        window.choose(root, directory=True)
        eventually(lambda: window.js("!document.querySelector('#newGame').disabled"), "new game available")
        window.js("""(()=>{
          document.getElementById('newGame').click();
          for (const [id, value] of Object.entries({
             gameId:'paired', gameName:'配对游戏', gameFormat:'yaml', yamlLayout:'paired',
             yamlFrom:'original', yamlTo:'localized'
          })) {
            const field = document.getElementById(id);
            field.value = value;
            field.dispatchEvent(new Event('input'));
            field.dispatchEvent(new Event('change'));
          }
        })()""")
        assert window.js("!!document.querySelector('#yamlFrom').offsetWidth && !document.querySelector('#gameKey').offsetWidth")
        window.choose(source, directory=True, button="#browseSource")
        eventually(lambda: window.js("document.querySelector('#gameSource').value") == str(source), "source path")
        window.js("document.getElementById('yamlLayout').scrollIntoView({block:'center'})")
        window.screenshot(result_dir / "yaml-pair.png")
        window.js("document.querySelector('#confirmCreate').click()")
        config = root / "paired/project.yaml"
        eventually(lambda: config.exists(), "paired project created", 45)
        url = window.ready("paired", config)
        window.rendered_project(url, "配对游戏")
        def dashboard(expression):
            return window.dashboard_js(url, expression)
        dashboard("document.querySelector('#onboardInspect').click()")
        eventually(lambda: dashboard("!document.querySelector('#onboardResult').hidden"), "paired preview")
        coverage = dashboard("document.querySelector('#onboardCoverage').textContent")
        assert all(name in coverage for name in ("other.yml", "localized/Strings/ru.yaml", "original/empty.yaml"))
        stats = "Array.from(document.querySelectorAll('#onboardStats strong'), node => Number(node.textContent))"
        assert dashboard(stats) == [2, 0, 0, 2, 0]
        assert not (config.parent / ".localizer/tm.sqlite").exists()
        dashboard("""(()=>{
          document.querySelectorAll('#onboardCoverage details').forEach(d => d.open = true);
          document.querySelector('#onboardCoverage').scrollIntoView({block:'center'});
        })()""")
        window.screenshot(result_dir / "yaml-coverage.png")
        dashboard("""(()=>{
          const actor = document.querySelector('#onboardActor');
          actor.value = 'local-reviewer';
          actor.dispatchEvent(new Event('input'));
          document.querySelector('#onboardAttest').click();
          document.querySelector('#onboardApply').click();
        })()""")
        eventually(lambda: dashboard(stats) == [2, 2, 0, 0, 0], "both paired translations admitted")
        assert dashboard_json(url, "api/overview")["tm"]["formal"] == 2
        assert before == (original.read_bytes(), target.read_bytes())
        window.screenshot(result_dir / "yaml-reviewed.png")
        verify_tm_audit(window, dashboard, result_dir)
        assert dashboard_json(url, "api/overview")["tm"]["formal"] == 2
        assert before == (original.read_bytes(), target.read_bytes())
        dashboard("""(() => {
          document.getElementById("qualityEval").open = true;
          document.getElementById("evalDemo").click();
          document.getElementById("evalValidate").click();
        })()""")
        eventually(lambda: dashboard("!!document.querySelector('#evalMessage .ok')"), "offline case validation")
        assert dashboard("!document.getElementById('evalReport').value")
        dashboard("document.getElementById('evalMessage').scrollIntoView({block:'center'})")
        window.screenshot(result_dir / "quality-validation.png")
        dashboard("document.getElementById('evalBlind').click()")
        eventually(lambda: dashboard("!document.getElementById('evalCompare').hidden"), "offline blind comparison")
        for _ in range(3):
            dashboard("document.querySelectorAll('#evalCompare button')[2].click()")
        eventually(lambda: dashboard("!document.getElementById('evalResults').hidden"), "quality report")
        evaluation = dashboard("JSON.parse(document.getElementById('evalReport').value)")
        assert evaluation["gate_passed"] and evaluation["blind_review"]["tie"] == 3
        semantic = evaluation["semantic_review"]
        assert semantic["covered_cases"] == 2 and semantic["unchecked_cases"] == 1
        assert semantic["threshold"] == 80 and semantic["review_cases"] == 0
        assert len(semantic["comparison"]["cleared_flags"]) == 1 and not semantic["flagged_cases"]
        assert dashboard("document.querySelector('#evalSummary').textContent.includes('语义复核')")
        assert len(evaluation["comparison"]["fixes"]) == 2 and evaluation["metrics"]["cost"] is None
        assert evaluation["comparison"]["delta"]["passed_cases"] == 2
        assert evaluation["comparison"]["delta"]["reference_matches"] == 1
        assert all(r["provenance"]["kind"] == "synthetic" for r in evaluation["case_results"])
        assert dashboard("!!document.querySelector('#evalSummary .eval-delta')")
        assert dashboard_json(url, "api/overview")["tm"]["formal"] == 2
        assert dashboard("document.querySelector('#onboardCoverage').textContent.includes('按语境复用')")
        dashboard("document.getElementById('evalSummary').scrollIntoView({block:'center'})")
        window.screenshot(result_dir / "quality-evaluation.png")
        verify_eval_boundaries(dashboard)
        assert dashboard_json(url, "api/overview")["tm"]["formal"] == 2
        assert before == (original.read_bytes(), target.read_bytes())
        dashboard("document.getElementById('evalMessage').scrollIntoView({block:'center'})")
        window.screenshot(result_dir / "quality-baseline-refused.png")
        elapsed = timed_close(window, dashboard_json(url, "api/health"), False)
    return {"formal": 2, "tmHits": 2, "pendingBefore": 2, "pendingAfter": 0,
            "tmAudit": {"formal": 2, "partialCoverage": True, "copySelected": True,
                        "sameRevision": True, "tmOnly": True},
            "qualityEvaluation": {"passed": evaluation["passed_cases"], "fixes": 2, "blindComparisons": 3,
                                  "tmUnchanged": True, "policyComparison": True, "semanticCases": 2,
                                  "validation": True, "provenance": True, "referenceDelta": 1,
                                  "boundariesPassed": True, "inconsistentBaselineRefused": True},
            "sourceUnchanged": True, "unrecognized": 1, "empty": 1, "paired": 1, "closeMs": elapsed}


def verify_prompt_workbench(opened, scratch, example, result_dir):
    """Exercise the bundled iframe, including copy export and a blocked decision."""
    project = scratch / "提示词验收"
    shutil.copytree(example, project)
    config = project / "project.yaml"
    prompt = project / "prompt.md"
    original = prompt.read_bytes()
    case = dict(schema_version=1, id="menu.start", domain="ui", source="Start %s",
                source_locale="en-US", target_locale="zh-Hans", references=["开始 %s"],
                assertions=[dict(name="placeholder_integrity", severity="hard")],
                provenance=dict(kind="synthetic", license="CC0"))
    good = dict(case_id=case["id"], text="开始 %s", metrics=dict(input_tokens=8, latency_ms=50))
    bad = dict(case_id=case["id"], text="开始", metrics=dict(input_tokens=12, latency_ms=80))
    with opened(settings=scratch / "提示词设置") as window:
        window.choose(config)
        url = window.ready("tauri-qa-game", config)
        window.rendered_project(url)

        def evaluate(expression):
            return window.dashboard_js(url, expression)

        def click(button):
            evaluate(f"document.getElementById('prompt{button}').click()")

        def fill(field, value):
            literal = json.dumps(value if isinstance(value, str) else json.dumps(value))
            evaluate(f"""(() => {{
              const input = document.getElementById('prompt{field}');
              input.value = {literal};
              input.dispatchEvent(new Event('input', {{bubbles:true}}));
            }})()""")

        def ready(section):
            eventually(lambda: evaluate(f"""document.getElementById('promptPanel').getAttribute('aria-busy') === 'false'
                      && !!document.getElementById('prompt{section}').offsetWidth"""), "prompt " + section)

        def export(button):
            click(button)
            return evaluate("""(() => {
              const field = document.getElementById('promptJSON');
              if (field.selectionStart === 0 && field.selectionEnd === field.value.length) return JSON.parse(field.value);
            })()""")

        eventually(lambda: evaluate("!document.getElementById('promptLink').hidden"), "workbench navigation")
        click("Link")
        ready("Controls")
        assert evaluate("document.querySelectorAll('#promptMaterials h3').length") == 4
        window.screenshot(result_dir / "prompt-inventory.png")
        evaluate("document.getElementById('promptScaffold').open = true")
        fill("Style", "Prefer brief action verbs.")
        fill("Samples", "1")
        click("Generate")
        ready("Patch")
        proposal = export("Export")
        assert list(proposal["patches"]) == ["prompt"] and original == prompt.read_bytes()
        fill("Cases", case)
        fill("Before", good)
        fill("After", bad)
        click("Compare")
        ready("Outcome")
        fill("Reviewer", "desktop-reviewer")
        click("Confirm")
        assert evaluate("document.getElementById('promptAccept').disabled")
        blocked = export("Report")
        assert not blocked["gate_passed"] and blocked["comparison"]["regressions"]
        fill("Before", bad)
        fill("After", good)
        assert evaluate("!document.getElementById('promptConfirm').checked")
        click("Compare")
        ready("Outcome")
        result = export("Report")
        assert result["gate_passed"] and result["comparison"]["delta"]["input_tokens"] == -4
        assert result["proposal_id"] == proposal["proposal_id"] and original == prompt.read_bytes()
        click("Confirm")
        assert evaluate("!document.getElementById('promptAccept').disabled")
        evaluate("document.getElementById('promptGate').scrollIntoView({block:'start'})")
        window.screenshot(result_dir / "prompt-comparison.png")
        click("Accept")
        ready("Create")
        manifest = evaluate("JSON.parse(document.getElementById('promptManifest').textContent)")
        assert manifest["baseline"]["status"] == "locked"
        assert manifest["baseline"]["review_id"] == result["review_id"]
        assert manifest["bundle"] == proposal["proposed"] and b"Prefer brief action verbs." in prompt.read_bytes()
        assert original == next((project / ".localizer/prompt-workbench").glob("*/backup-*/prompt")).read_bytes()
        window.screenshot(result_dir / "prompt-accepted.png")
        locked = prompt.read_bytes()
        click("Edit")
        ready("Editor")
        fill("Text", "Another draft.")
        click("Propose")
        ready("Decision")
        fill("Reviewer", "desktop-reviewer")
        click("Confirm")
        click("Reject")
        ready("Create")
        assert locked == prompt.read_bytes()
        assert list((project / ".localizer/prompt-workbench").glob("*/rejected-*.json"))
        elapsed = timed_close(window, dashboard_json(url, "api/health"), False)
    return {"materials": 4, "copySelected": True, "regressionBlocked": True, "verifiedBackup": True,
            "baselineLocked": True, "rejectionPreservedBaseline": True, "closeMs": elapsed}


def verify_tm_audit(window, dashboard, result_dir):
    def inspect():
        dashboard("document.getElementById('tmAuditRun').click()")
        eventually(lambda: dashboard("!document.getElementById('tmAuditResult').hidden"), "TM audit")
        return dashboard("JSON.parse(document.getElementById('tmAuditReport').value)")

    active = inspect()
    assert active["subject"]["scope"] == "active" and active["subject"]["tm_revision"]
    assert active["storage"]["backup"] == "ok" and active["summary"]["formal"] == 2
    assert active["correlation"]["status"] == "partial" and active["summary"]["unreachable"] is None
    assert active["summary"]["findings_by_code"] == {"snapshot_incomplete": 1}
    dashboard("document.getElementById('tmAudit').scrollIntoView({block:'center'})")
    window.screenshot(result_dir / "tm-health.png")
    dashboard("document.getElementById('tmAuditExport').click()")
    assert dashboard("""(() => {
      const field = document.getElementById('tmAuditReport');
      return field.selectionStart === 0 && field.selectionEnd === field.value.length;
    })()""")
    dashboard("""(() => {
      const scope = document.getElementById('tmAuditScope');
      scope.value = 'tm';
      scope.dispatchEvent(new Event('change'));
    })()""")
    assert dashboard("document.getElementById('tmAuditResult').hidden")
    only = inspect()
    assert only["correlation"]["status"] == "disabled" and not only["findings"]
    assert only["subject"]["tm_revision"] == active["subject"]["tm_revision"]


def verify_tasks(opened, scratch, example, result_dir):
    project = scratch / "正式构建验证"
    shutil.copytree(example, project)
    config = project / "project.yaml"
    settings = yaml.safe_load(config.read_text("utf-8"))
    (project / "source/messages.po").write_text('msgid "Start Game"\nmsgstr ""\n', "utf-8")
    tokenizer = project / "tokenizer"
    tokenizer.mkdir()
    Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]")).save(str(tokenizer / "tokenizer.json"))
    (tokenizer / "tokenizer_config.json").write_text(
        json.dumps({"tokenizer_class": "PreTrainedTokenizerFast", "unk_token": "[UNK]"}), "utf-8"
    )
    dotenv = project / "fixture.env"
    dotenv.write_text(
        "DESKTOP_QA_API_KEY=qa-local-only\n"
        "DESKTOP_QA_ZIP_PASSWORD=qa-zip-only\n"
        "DESKTOP_QA_R2_ACCESS=fixture-r2-id\n"
        "DESKTOP_QA_R2_SECRET=fixture-r2-secret\n"
        "DESKTOP_QA_OSS_STS=fixture-sts-token\n"
        "NO_PROXY=127.0.0.1,localhost\n",
        "utf-8",
    )
    settings["environment"].update(auto_discover=False, dotenv_files=[str(dotenv)], override_existing=True)
    settings["paths"].update(workspace="./work", output="./output")
    settings["paths"].pop("source")
    settings["paths"].update(sources={"live": "./source", "pts": "./source"}, default_variant="live")
    settings["tm"]["database"] = "./work/tm.sqlite"
    settings["cache"]["root"] = "./cache"
    settings["build"].update(encryption="aes256", password_env="DESKTOP_QA_ZIP_PASSWORD")
    pending = threading.Event()
    complete = threading.Event()
    storage_ready = threading.Event()
    uploads = []
    objects = {}

    class FixtureProvider(BaseHTTPRequestHandler):
        def reply(self, status, content=b"", headers=None):
            self.send_response(status)
            self.send_header("Content-Length", str(len(content)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(content)

        def object_request(self):
            key = unquote(urlsplit(self.path).path).lstrip("/")
            authorization = self.headers.get("Authorization", "")
            if key.startswith("r2-fixture/"):
                authorized = authorization.startswith("AWS4-HMAC-SHA256 Credential=fixture-r2-id/")
                metadata_header = "x-amz-meta-sha256"
            elif key.startswith("oss-fixture/"):
                authorized = (authorization.startswith("OSS fixture-oss-id:") and
                              self.headers.get("x-oss-security-token") == "fixture-oss-token")
                metadata_header = "x-oss-meta-sha256"
            else:
                self.reply(404)
                return
            if not authorized or not storage_ready.is_set():
                self.reply(403)
                return
            if self.command == "PUT":
                content = self.rfile.read(int(self.headers["Content-Length"]))
                digest = self.headers.get(metadata_header)
                if hashlib.sha256(content).hexdigest() != digest:
                    self.reply(400)
                    return
                uploads.append(key)
                objects[key] = (content, digest)
                self.reply(200, headers={"ETag": '"fixture"'})
                return
            if key not in objects:
                self.reply(404)
                return
            content, digest = objects[key]
            self.reply(200, content, {metadata_header: digest, "ETag": '"fixture"'})

        do_HEAD = do_PUT = object_request

        def do_GET(self):
            if self.path != "/fixture-sts":
                self.object_request()
                return
            if self.headers.get("token") != "fixture-sts-token":
                self.reply(403)
                return
            response = json.dumps({"Credentials": {
                "AccessKeyId": "fixture-oss-id", "AccessKeySecret": "fixture-oss-secret",
                "SecurityToken": "fixture-oss-token",
            }}).encode()
            self.reply(200, response, {"Content-Type": "application/json"})

        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert self.headers["Authorization"] == "Bearer qa-local-only"
            self.rfile.read(int(self.headers["Content-Length"]))
            pending.set()
            if not complete.wait(20):
                self.send_error(503)
                return
            data = json.dumps({
                "choices": [{"message": {"content": "[1] 开始游戏\n---END---"}, "finish_reason": "stop"}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureProvider) as provider:
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        try:
            address = f"http://127.0.0.1:{provider.server_port}"
            settings["provider"].update(
                base_url=address + "/v1",
                api_key_env="DESKTOP_QA_API_KEY",
                tokenizer={"type": "huggingface", "model": str(tokenizer), "local_files_only": True},
            )
            settings["publish"]["targets"] = [
                {"type": "local", "destination": "./published"},
                {"type": "cloudflare_r2", "endpoint_url": address, "bucket": "r2-fixture",
                 "access_key_env": "DESKTOP_QA_R2_ACCESS", "secret_key_env": "DESKTOP_QA_R2_SECRET"},
                {"type": "alibaba_oss", "endpoint": address, "bucket": "oss-fixture",
                 "sts_token_url": address + "/fixture-sts", "sts_token_env": "DESKTOP_QA_OSS_STS"},
            ]
            config.write_text(yaml.safe_dump(settings, allow_unicode=True), "utf-8-sig")
            with opened() as window:
                window.choose(config)
                url = window.ready()
                hello = dashboard_json(url, "api/health")
                window.rendered_project(url)
                assert window.dashboard_js(url, "document.querySelector('#taskVariant').value") == "live"
                denied = 0
                for headers in ({}, {"X-Localizer-Session": "bad-token"},
                                {**endpoint(url, "api/task-profiles").headers, "Host": "invalid.test"}):
                    address = endpoint(url, "api/task-profiles").full_url
                    request = Request(address, data=b"{}", headers={"Content-Type": "application/json",
                                          "X-Localizer-Action": "1", **headers})
                    try:
                        HTTP.open(request, timeout=4).close()
                    except HTTPError as exc:
                        assert exc.code == 403
                        exc.close()
                        denied += 1
                assert denied == 3 and not (project / "work").exists()
                window.dashboard_js(url, """
                    (() => {
                        const mode = document.querySelector('#taskMode');
                        mode.value = 'release';
                        mode.dispatchEvent(new Event('change'));
                        document.querySelector('#profileName').value = 'Desk Release';
                        document.querySelector('#taskRunId').value = 'desktop-release';
                        document.querySelector('#saveProfile').click();
                    })()
                """)
                def saved():
                    return any(item["name"] == "Desk Release" and item["mode"] == "release"
                               for item in dashboard_json(url, "api/task-profiles")["profiles"])
                eventually(saved, "desktop task preset saved")
                assert (project / "work/web/task-profiles.json").is_file()
                window.dashboard_js(url, "document.querySelector('#preflightTask').click()")
                def preflight():
                    state = window.dashboard_js(url, """({
                        ready: !document.querySelector('#launchTask').disabled,
                        failed: document.querySelector('#taskMessage').classList.contains('err'),
                        message: document.querySelector('#taskMessage').textContent
                    })""")
                    if state and state["failed"]:
                        raise AssertionError(state["message"])
                    return state and state["ready"]
                eventually(preflight, "desktop release preflight", 35)
                eventually(lambda: window.dashboard_js(
                    url, "document.querySelector('#configTokenizerStatus').dataset.status === 'ready'"
                ), "startup cache check alongside preflight")
                assert not pending.is_set()
                window.dashboard_js(url, "document.querySelector('#launchTask').click()")
                assert pending.wait(15), "packaged translator did not reach the private provider"
                window.close(False)
                eventually(lambda: "排队任务" in window.js("document.querySelector('#status').textContent"),
                           "busy close explained")
                window.choose(example / "project.yaml")
                assert dashboard_json(window.ready(), "api/health") == hello
                complete.set()

                def finished():
                    for task in dashboard_json(url, "api/tasks")["tasks"]:
                        if task["status"] in {"failed", "waiting_confirmation"}:
                            raise AssertionError(task["error"])
                        if task["status"] == "completed":
                            return task
                task = eventually(finished, "desktop release build completed", 35)
                assert task["variant"] == "live" and task["mode"] == "release" and task["result"]["quality_gate"]["passed"], task
                assert Path(task["result"]["manifest"]).is_file()
                with zipfile.ZipFile(task["result"]["artifact"]) as artifact:
                    assert artifact.namelist() and all(entry.flag_bits & 1 for entry in artifact.infolist())
                window.screenshot(result_dir / "release-dashboard.png")
                elapsed = timed_close(window, hello, False)
            # Open the release again in a fresh instance and reuse its existing files.
            with opened() as window:
                window.choose(config)
                url = window.ready()
                window.rendered_project(url)
                cloud = verify_publish(window, url, project, task, storage_ready, uploads, objects, result_dir)
                return {"savedProfile": True, "preflightEnabledLaunch": True, "releaseCompleted": True,
                        "releaseVariant": task["variant"], "qualityGatePassed": True, "aesArtifact": True,
                        "publishing": cloud, "unauthorizedRequestsDenied": denied,
                        "busyCloseAndSwitchPrevented": True, "releaseCloseMs": elapsed}
        finally:
            complete.set()
            provider.shutdown()


def verify_publish(window, url, project, release, storage_ready, uploads, objects, result_dir):
    run_id = release["run_id"]
    run_path = project / "work/live/runs" / run_id
    artifact = Path(release["result"]["artifact"])
    manifest = Path(release["result"]["manifest"])
    payloads = {artifact.name: artifact.read_bytes(), manifest.name: manifest.read_bytes()}
    eventually(lambda: window.dashboard_js(url, f"!!document.querySelector('[data-run={run_id}]')"),
               "persisted release in the Dashboard")
    window.dashboard_js(url, f"document.querySelector('[data-run={run_id}]').click()")
    eventually(lambda: window.dashboard_js(url, "!!document.querySelector('[data-tab=artifact]')"),
               "artifact tab")
    window.dashboard_js(url, "document.querySelector('[data-tab=artifact]').click()")

    def publish():
        previous = {t["task_id"] for t in dashboard_json(url, "api/tasks")["tasks"]}
        eventually(lambda: window.dashboard_js(url, """
            (() => {
                const button = document.querySelector('#publishRelease');
                return !!button && !button.disabled && button.dataset.uxBusy !== 'true';
            })()
        """), "enabled publish button")
        window.dashboard_js(url, "document.querySelector('#publishRelease').click()")

        def finished():
            for task in dashboard_json(url, "api/tasks")["tasks"]:
                if task.get("kind") != "publish" or task["task_id"] in previous:
                    continue
                if task["status"] == "failed":
                    raise AssertionError(task["error"])
                if task["status"] == "completed":
                    return task
        task = eventually(finished, "publish receipt", 45)
        receipt = json.loads((run_path / "publish-result.json").read_text("utf-8"))
        assert receipt["task_id"] == task["task_id"] and receipt["result"] == task["result"]
        return {target["target"]: target for target in receipt["result"]["targets"]}

    first = publish()
    assert first["local"]["status"] == "succeeded", first
    for name in ("cloudflare_r2", "alibaba_oss"):
        assert first[name]["status"] == "failed" and "403" in first[name]["error_message"], first
    assert not uploads

    storage_ready.set()
    second = publish()
    assert all(item["status"] == "succeeded" for item in second.values()), second
    assert all(item["skipped"] for item in second["local"]["objects"])
    for bucket in ("r2-fixture", "oss-fixture"):
        for name, content in payloads.items():
            assert objects[f"{bucket}/{name}"] == (content, hashlib.sha256(content).hexdigest())
    assert len(uploads) == 4

    third = publish()
    assert all(target["status"] == "succeeded" and all(item["skipped"] for item in target["objects"])
               for target in third.values()), third
    assert len(uploads) == 4
    assert artifact.read_bytes() == payloads[artifact.name] and manifest.read_bytes() == payloads[manifest.name]
    eventually(lambda: window.dashboard_js(url, "document.querySelector('#publishReceiptPanel')?.textContent.includes('发布完成')"),
               "successful publishing shown in the Dashboard")
    window.screenshot(result_dir / "cloud-publish.png")
    return {"existingReleaseReopened": True, "localSucceededDuringCloudFailure": True,
            "cloudTargets": ["cloudflare_r2", "alibaba_oss"], "uploads": len(uploads),
            "allRemoteObjectsVerified": True, "retrySkippedExistingObjects": True}


@contextmanager
def scratch_directory():
    temp = tempfile.TemporaryDirectory(prefix="Localizer Tauri 验收 ")
    try:
        yield Path(temp.name)
    finally:
        # WebView2 releases its private Crashpad/profile files asynchronously.
        deadline = time.monotonic() + 12
        while True:
            try:
                temp.cleanup()
                break
            except OSError as exc:
                if exc.winerror not in {5, 32, 33, 145, 267} or time.monotonic() >= deadline:
                    raise
                time.sleep(0.15)


def main(archive, result_dir):
    result_dir.mkdir(parents=True, exist_ok=True)
    report = {"zipSha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "exitLimitMs": EXIT_LIMIT * 1000,
              "windowsVersion": str(sys.getwindowsversion().build),
              "failuresShown": {}}
    desktop_name = "LocalizerQA" + uuid.uuid4().hex
    desktop = win32service.CreateDesktop(desktop_name, 0, win32con.MAXIMUM_ALLOWED, None)
    try:
        with scratch_directory() as scratch:
            kit = scratch / "应用"
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(kit)
            exe = kit / "game-localizer-desktop.exe"

            @contextmanager
            def opened(binary=exe, settings=None):
                window = Window(desktop, desktop_name, binary, scratch / uuid.uuid4().hex, settings)
                try:
                    yield window
                finally:
                    window.dispose()

            config = kit / "projects/example/project.yaml"
            config.write_text(config.read_text("utf-8").replace("example-game", "tauri-qa-game")
                              .replace("Example Game", "Tauri QA"), "utf-8")
            def files():
                return {str(p.relative_to(kit)): hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in (kit / "projects").rglob("*") if p.is_file()}
            before = files()
            bad = scratch / "invalid.yaml"
            bad.write_text("project: {id: qa-game}\n", "utf-8")
            with opened() as first:
                report["webview2"] = first.cdp.call("Browser.getVersion")["product"]
                first.choose(None)
                first.choose(bad)
                report["failuresShown"]["pythonValidation"] = first.error("Python 重新校验")
                missing = scratch / "missing-adapter.yaml"
                missing.write_text(config.read_text("utf-8").replace("type: gettext", "type: missing_qa_adapter"), "utf-8")
                first.choose(missing)
                report["failuresShown"]["missingAdapter"] = first.error("资源适配器")
                first.choose(config)
                url = first.ready()
                hello = dashboard_json(url, "api/health")
                assert hello["project_id"] == "tauri-qa-game" and Path(hello["config_path"]).samefile(config)
                profiles = dashboard_json(url, "api/task-profiles")
                assert hello["mode"] == "read_write" and hello["protocol_version"] == 2 and profiles["enabled"]
                report["tasksEnabled"] = True
                report["renderedProject"] = first.rendered_project(url)
                first.screenshot(result_dir / "dashboard.png")
                # Hold another real window open to catch accidental global cleanup.
                with opened() as second:
                    second.choose(config)
                    url2 = second.ready()
                    hello2 = dashboard_json(url2, "api/health")
                    assert hello["pid"] != hello2["pid"] and hello["port"] != hello2["port"]
                    report["normalCloseMs"] = timed_close(first, hello, False)
                    report["otherWindowSurvived"] = dashboard_json(url2, "api/health") == hello2
                    assert report["otherWindowSurvived"]
                    report["forcedCloseMs"] = timed_close(second, hello2, True)
            assert before == files()
            report["projectFilesUnchanged"] = True
            report["promptWorkbench"] = verify_prompt_workbench(opened, scratch, config.parent, result_dir)
            report["library"] = verify_library(opened, scratch, config.parent, result_dir)
            report["onboarding"] = verify_onboarding(opened, scratch, result_dir)
            report["yamlOnboarding"] = verify_yaml_onboarding(opened, scratch, result_dir)
            report["taskWorkflow"] = verify_tasks(opened, scratch, config.parent, result_dir)

            incomplete = scratch / "不完整解压"
            incomplete.mkdir()
            shutil.copy2(exe, incomplete / exe.name)
            with opened(incomplete / exe.name) as window:
                window.choose(config)
                report["failuresShown"]["missingSidecar"] = window.error("请先将 ZIP 全部解压")
                shutil.copy2(kit / "localizer-sidecar.exe", incomplete)
                window.choose(config)
                report["failuresShown"]["missingRuntime"] = window.error("python310.dll")

            fake = scratch / "模拟服务"
            fake.mkdir()
            shutil.copy2(exe, fake / exe.name)
            (fake / "_internal").mkdir()
            (fake / "_internal/python310.dll").touch()
            compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
            subprocess.run([str(compiler), "/nologo", "/reference:System.Web.Extensions.dll",
                            "/out:" + str(fake / "localizer-sidecar.exe"), str(Path(__file__).with_name("FakeSidecar.cs"))], check=True)
            with opened(fake / exe.name) as window:
                for name, expected in (("timeout", "启动握手超时"), ("version", "协议版本不符"), ("pid", "进程不符"),
                                       ("project", "项目 ID"), ("health", "健康响应的项目"), ("health-version", "健康响应协议版本不符"),
                                       ("health-port", "端口与启动消息不一致"), ("health-timeout", "健康"),
                                       ("read-only", "未确认任务执行模式"), ("early", "退出码 23"),
                                       ("exit-after-hello", "退出码 25"), ("late-exit", "退出码 24")):
                    path = fake / (name + ".yaml")
                    path.write_text("project: {id: qa-game}\n", "utf-8")
                    window.choose(path)
                    message = window.error(expected)
                    report["failuresShown"][name] = message
                    receipt = json.loads(Path(str(path) + ".receipt").read_text("utf-8-sig"))
                    eventually(lambda: released(receipt["port"]), "failed launch port release", EXIT_LIMIT)
                    assert Path(str(path) + ".loaded").exists() == (name == "late-exit"), name
                    if name == "version":
                        window.screenshot(result_dir / "protocol-error.png")
                hang = fake / "ignore-shutdown.yaml"
                hang.write_text("project: {id: qa-game}\n", "utf-8")
                window.choose(hang)
                window.ready()
                receipt = json.loads(Path(str(hang) + ".receipt").read_text("utf-8-sig"))
                report["unresponsiveNormalCloseMs"] = timed_close(window, receipt, False)
            with opened(fake / exe.name) as pending:
                path = fake / "close-during-startup.yaml"
                path.write_text("project: {id: qa-game}\n", "utf-8")
                pending.choose(path)
                receipt_file = Path(str(path) + ".receipt")
                eventually(lambda: receipt_file.is_file() and receipt_file.stat().st_size, "pending child")
                assert pending.js("document.querySelector('#dashboard').getAttribute('src')") is None
                receipt = json.loads(receipt_file.read_text("utf-8-sig"))
                report["forcedDuringStartupMs"] = timed_close(pending, receipt, True)
            report["privateDesktop"] = True
            report["handshakeFailuresBlockedNavigation"] = True
    finally:
        desktop.CloseDesktop()
    (result_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
