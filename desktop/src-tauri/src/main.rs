#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod child;
mod library;
mod protocol;

use child::{exit_reason, Service};
use library::{Library, Remembered};
use protocol::{Project, STARTUP_TIMEOUT};
use serde::Serialize;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{ExitStatus, Stdio};
use std::sync::mpsc::RecvTimeoutError;
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};
use tauri::{Emitter, Manager, WebviewWindow, WindowEvent};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_shell::ShellExt;

#[derive(Clone, Default, Serialize)]
#[serde(tag = "state", rename_all = "lowercase")]
enum View {
    #[default]
    Idle,
    Starting,
    Ready {
        port: u16,
        session_token: String,
        generation: u64,
    },
    Error {
        message: String,
    },
}

#[derive(Clone, Default, Serialize)]
struct Snapshot {
    #[serde(flatten)]
    view: View,
    library: Option<Library>,
    selected: Option<PathBuf>,
    browsing: bool,
    notice: String,
}

#[derive(Default)]
struct Session {
    ui: Snapshot,
    child: Option<Service>,
    active: Option<PathBuf>,
    active_revision: Option<u64>,
    generation: u64,
    settings: Option<PathBuf>,
    closing: bool,
    initializing: bool,
}

struct Change {
    generation: u64,
    old: Option<Service>,
    file: Option<PathBuf>,
    root: Option<PathBuf>,
}

impl Session {
    fn available(&self) -> Result<(), String> {
        if self.closing || self.ui.browsing || matches!(self.ui.view, View::Starting) {
            return Err("项目正在打开或读取中。".into());
        }
        Ok(())
    }

    fn prepare_close(&mut self) -> Result<(), String> {
        if self.initializing {
            return Err("正在验证新项目，请稍后再关闭窗口。".into());
        }
        if let (
            View::Ready {
                port,
                session_token,
                ..
            },
            Some(service),
        ) = (&self.ui.view, &mut self.child)
        {
            if !matches!(service.process.try_wait(), Ok(Some(_))) {
                protocol::prepare_close(*port, session_token)?;
            }
        }
        Ok(())
    }

    fn replace(
        &mut self,
        file: Option<PathBuf>,
        reuse_unchanged: bool,
    ) -> Result<Option<Change>, String> {
        self.ui.browsing = false;
        let entry = self
            .ui
            .library
            .as_ref()
            .and_then(|lib| {
                let key = file.as_ref()?.strip_prefix(&lib.root).ok()?;
                lib.projects.iter().find(|entry| entry.key == key)
            })
            .cloned();
        if reuse_unchanged
            && self.active == file
            && matches!(self.ui.view, View::Ready { .. })
            && entry
                .as_ref()
                .is_some_and(|entry| entry.revision == self.active_revision)
        {
            self.ui.selected = entry.map(|entry| entry.key);
            return Ok(None);
        }
        self.prepare_close()?;
        self.ui.selected = entry.map(|entry| entry.key);
        self.generation += 1;
        self.active = file.clone();
        self.active_revision = None;
        let old = self.child.take();
        if file.is_none() && old.is_none() {
            self.ui.view = View::Idle;
            return Ok(None);
        }
        self.ui.view = View::Starting;
        Ok(Some(Change {
            generation: self.generation,
            old,
            file,
            root: self
                .ui
                .selected
                .as_ref()
                .and_then(|_| self.ui.library.as_ref())
                .map(|lib| lib.root.clone()),
        }))
    }

    fn remember(&mut self, selected: Option<PathBuf>) {
        if let (Some(library), Some(path)) = (&self.ui.library, &self.settings) {
            if (Remembered {
                root: library.root.clone(),
                selected,
            })
            .save(path)
            .is_err()
            {
                self.ui.notice = "本次选择可用，但无法保存到桌面应用设置。".into();
            }
        }
    }
}

type Desktop = Mutex<Session>;

fn notify(window: &WebviewWindow) {
    let _ = window.emit_to("main", "session-updated", ());
}

#[tauri::command]
fn session_status(session: tauri::State<'_, Desktop>) -> Snapshot {
    session.lock().unwrap().ui.clone()
}

fn finish(window: &WebviewWindow, generation: u64, view: View) {
    let state = window.state::<Desktop>();
    let mut session = state.lock().unwrap();
    if session.closing || session.generation != generation {
        return;
    }
    drop(session.child.take()); // Close this job before allowing a retry.
    session.ui.view = view;
    drop(session);
    notify(window);
}

fn perform(window: WebviewWindow, change: Option<Change>) {
    notify(&window);
    let Some(change) = change else { return };
    thread::spawn(move || {
        if let Some(service) = change.old {
            service.shutdown();
        }
        let Some(file) = change.file else {
            finish(&window, change.generation, View::Idle);
            return;
        };
        if let Err(message) = supervise(&window, &file, change.root.as_deref(), change.generation) {
            finish(&window, change.generation, View::Error { message });
        }
    });
}

fn begin_browsing(window: &WebviewWindow) -> Result<(), String> {
    {
        let state = window.state::<Desktop>();
        let mut session = state.lock().unwrap();
        session.available()?;
        session.ui.browsing = true;
        session.ui.notice.clear();
    }
    notify(window);
    Ok(())
}

fn end_browsing(window: &WebviewWindow, message: String) {
    {
        let state = window.state::<Desktop>();
        let mut session = state.lock().unwrap();
        session.ui.browsing = false;
        session.ui.notice = message;
    }
    notify(window);
}

#[tauri::command]
fn choose_project(window: WebviewWindow) -> Result<(), String> {
    begin_browsing(&window)?;
    window
        .dialog()
        .file()
        .set_parent(&window)
        .set_title("选择项目配置文件")
        .add_filter("项目 YAML", &["yaml", "yml"])
        .pick_file(
            move |selected| match selected.map(|file| file.into_path()) {
                Some(Ok(path)) => {
                    let state = window.state::<Desktop>();
                    let mut session = state.lock().unwrap();
                    if session.closing {
                        return;
                    }
                    let change = match session.replace(Some(path), false) {
                        Ok(change) => change,
                        Err(message) => {
                            session.ui.notice = message;
                            drop(session);
                            notify(&window);
                            return;
                        }
                    };
                    drop(session);
                    perform(window, change);
                }
                Some(Err(_)) => end_browsing(&window, "请选择本地项目文件。".into()),
                None => end_browsing(&window, String::new()),
            },
        );
    Ok(())
}

fn scan_library(window: WebviewWindow, root: PathBuf, saved: Option<PathBuf>) {
    thread::spawn(move || {
        let library = match Library::scan(&root) {
            Ok(library) => library,
            Err(message) => {
                end_browsing(&window, message);
                return;
            }
        };
        let state = window.state::<Desktop>();
        let mut session = state.lock().unwrap();
        if session.closing {
            return;
        }
        let same_root = session
            .ui
            .library
            .as_ref()
            .is_some_and(|previous| previous.root == library.root);
        let previous = saved.or_else(|| {
            session
                .active
                .as_deref()
                .and_then(|p| p.strip_prefix(&library.root).ok())
                .map(Path::to_owned)
        });
        let last = previous
            .as_ref()
            .filter(|key| library.contains(key))
            .cloned();
        let selected = match (&previous, &last, library.projects.as_slice()) {
            (None, None, [only]) => Some(only.key.clone()),
            _ => last.clone(),
        };
        let file = selected.map(|key| library.root.join(key));
        let removed = previous.is_some() && last.is_none();
        session.ui.notice = if removed {
            "上次选择的项目已移出目录，请重新选择。".into()
        } else {
            String::new()
        };
        let old_library = session.ui.library.replace(library);
        let change = match session.replace(file, true) {
            Ok(change) => change,
            Err(message) => {
                session.ui.library = old_library;
                session.ui.notice = message;
                drop(session);
                notify(&window);
                return;
            }
        };
        if !same_root || removed {
            session.remember(last);
        }
        drop(session);
        perform(window, change);
    });
}

#[tauri::command]
fn choose_directory(window: WebviewWindow) -> Result<(), String> {
    begin_browsing(&window)?;
    window
        .dialog()
        .file()
        .set_parent(&window)
        .set_title("选择项目根目录")
        .pick_folder(
            move |selected| match selected.map(|folder| folder.into_path()) {
                Some(Ok(root)) => scan_library(window, root, None),
                Some(Err(_)) => end_browsing(&window, "请选择本地项目目录。".into()),
                None => end_browsing(&window, String::new()),
            },
        );
    Ok(())
}

#[tauri::command]
fn refresh_projects(window: WebviewWindow) -> Result<(), String> {
    let root = window
        .state::<Desktop>()
        .lock()
        .unwrap()
        .ui
        .library
        .as_ref()
        .ok_or("请先选择项目根目录。")?
        .root
        .clone();
    begin_browsing(&window)?;
    scan_library(window, root, None);
    Ok(())
}

#[tauri::command]
fn open_project(window: WebviewWindow, key: PathBuf) -> Result<(), String> {
    let change = {
        let state = window.state::<Desktop>();
        let mut session = state.lock().unwrap();
        session.available()?;
        let lib = session.ui.library.as_ref().ok_or("请先选择项目根目录。")?;
        if !lib.contains(&key) {
            return Err("该项目不在当前列表中，请刷新项目列表。".into());
        }
        let file = lib.root.join(key);
        session.ui.notice.clear();
        session.replace(Some(file), false)?
    };
    perform(window, change);
    Ok(())
}

fn packaged_command(window: &WebviewWindow) -> Result<std::process::Command, String> {
    let sidecar = window
        .shell()
        .sidecar("localizer-sidecar")
        .map_err(|err| format!("找不到随包服务：{err}"))?;
    let mut command: std::process::Command = sidecar.into();
    let executable = Path::new(command.get_program());
    if !executable.is_file() {
        return Err(
            "找不到同目录的 localizer-sidecar.exe。请先将 ZIP 全部解压，再从解压目录打开桌面程序。"
                .into(),
        );
    }
    if !executable
        .with_file_name("_internal")
        .join("python310.dll")
        .is_file()
    {
        return Err("缺少随包的 _internal\\python310.dll。请将整个 ZIP 解压到同一目录。".into());
    }
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    Ok(command)
}

#[tauri::command]
async fn choose_source(window: WebviewWindow) -> Result<Option<PathBuf>, String> {
    window
        .dialog()
        .file()
        .set_parent(&window)
        .set_title("选择游戏资源目录")
        .blocking_pick_folder()
        .map(|folder| folder.into_path().map_err(|_| "请选择本地资源目录。".to_owned()))
        .transpose()
}

fn initialize(
    window: &WebviewWindow,
    root: &Path,
    spec: serde_json::Value,
) -> Result<PathBuf, String> {
    let id = spec["project_id"].as_str().ok_or("缺少游戏 ID。")?;
    if id.is_empty()
        || id.len() > 64
        || !id.as_bytes()[0].is_ascii_alphanumeric()
        || !id.bytes().all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
        || id.ends_with('.')
    {
        return Err("请使用有效的游戏 ID。".into());
    }
    let mut request = serde_json::to_vec(&spec).map_err(|_| "无法读取项目设置。")?;
    request.push(b'\n');
    if request.len() > 65536 {
        return Err("项目设置过长。".into());
    }
    let mut command = packaged_command(window)?;
    command.args(["desktop-init", "--managed", "--project-root"]).arg(root);
    let (mut service, startup) = Service::spawn(command)?;
    service.process.stdin.take().ok_or("无法连接创建服务。")?
        .write_all(&request).map_err(|_| "无法发送项目设置。")?;
    let result = startup.line.recv_timeout(Duration::from_secs(300))
        .map_err(|_| "验证未完成，请刷新项目列表后检查。")??;
    let status = service.process.wait().map_err(|_| "无法读取创建结果。")?;
    match result.as_slice() {
        b"created\n" | b"created\r\n" if status.success() => Ok(Path::new(id).join("project.yaml")),
        b"exists\n" | b"exists\r\n" => Err("项目目录已存在，请选择其他游戏 ID。".into()),
        b"invalid-source\n" | b"invalid-source\r\n" => Err("请选择有效的游戏资源目录。".into()),
        b"overlap\n" | b"overlap\r\n" => Err("请将新项目建在游戏资源目录之外。".into()),
        b"permission\n" | b"permission\r\n" => Err("无法读取资源或写入项目目录。".into()),
        _ => Err("无法建立翻译计划，请核对资源格式、字段映射、语言和重复键。".into()),
    }
}

#[tauri::command]
async fn create_project(window: WebviewWindow, spec: serde_json::Value) -> Result<(), String> {
    let root = {
        let state = window.state::<Desktop>();
        let mut session = state.lock().unwrap();
        session.available()?;
        let root = session.ui.library.as_ref().ok_or("请先选择项目根目录。")?.root.clone();
        session.initializing = true;
        session.ui.browsing = true;
        session.ui.notice.clear();
        root
    };
    notify(&window);
    let worker = window.clone();
    let folder = root.clone();
    let result = tauri::async_runtime::spawn_blocking(move || initialize(&worker, &folder, spec))
        .await
        .map_err(|_| "新项目验证中断，请刷新项目列表。".to_owned())
        .and_then(|r| r);
    window.state::<Desktop>().lock().unwrap().initializing = false;
    match result {
        Ok(key) => {
            scan_library(window, root, Some(key));
            Ok(())
        }
        Err(message) => {
            end_browsing(&window, String::new());
            Err(message)
        }
    }
}

fn supervise(
    window: &WebviewWindow,
    path: &Path,
    root: Option<&Path>,
    generation: u64,
) -> Result<(), String> {
    let state = window.state::<Desktop>();
    let project = Project::selected(path, root)?;
    let mut command = packaged_command(window)?;
    command
        .args(["desktop-server", "--managed", "--enable-tasks", "--config"])
        .arg(&project.path);
    if let Some(root) = root {
        command.arg("--project-root").arg(root);
    }
    let deadline = Instant::now() + STARTUP_TIMEOUT;
    let (pid, startup) = {
        let mut session = state.lock().unwrap();
        if session.closing || session.generation != generation {
            return Ok(());
        }
        let (service, startup) = Service::spawn(command)?;
        let pid = service.process.id();
        session.child = Some(service);
        (pid, startup)
    };
    let child_status = || -> Result<Option<ExitStatus>, String> {
        let mut session = state.lock().unwrap();
        if session.generation != generation || session.closing {
            return Err("项目已切换。".into());
        }
        session
            .child
            .as_mut()
            .ok_or("窗口已关闭。")?
            .process
            .try_wait()
            .map_err(|err| format!("无法检查子进程状态：{err}"))
    };
    // A closed pipe or connection can precede the Windows process exit signal.
    let diagnose_disconnect = |fallback: String| {
        let until = deadline.min(Instant::now() + Duration::from_millis(150));
        loop {
            match child_status() {
                Ok(Some(status)) => return exit_reason(status, &startup.diagnostic),
                Err(message) => return message,
                Ok(None) if Instant::now() >= until => return fallback,
                Ok(None) => thread::sleep(Duration::from_millis(15)),
            }
        }
    };
    let bytes = loop {
        if let Some(status) = child_status()? {
            return Err(exit_reason(status, &startup.diagnostic));
        }
        let remaining = deadline
            .checked_duration_since(Instant::now())
            .ok_or("启动握手超时（12 秒）。")?;
        match startup
            .line
            .recv_timeout(remaining.min(Duration::from_millis(50)))
        {
            Ok(Ok(bytes)) => break bytes,
            Ok(Err(reason)) => return Err(diagnose_disconnect(reason)),
            Err(RecvTimeoutError::Timeout) => continue,
            Err(RecvTimeoutError::Disconnected) => return Err("启动消息管道已中断。".into()),
        }
    };
    let hello = protocol::verify(&bytes, "启动消息", pid, &project)?;
    protocol::check_health(&hello, pid, &project, deadline).map_err(diagnose_disconnect)?;
    {
        let mut session = state.lock().unwrap();
        if session.generation != generation || session.closing {
            return Ok(());
        }
        let Some(child) = session.child.as_mut() else {
            return Ok(());
        };
        if let Some(status) = child.process.try_wait().map_err(|_| "无法检查服务状态。")? {
            return Err(exit_reason(status, &startup.diagnostic));
        }
        if Instant::now() >= deadline {
            return Err("启动握手超时（12 秒）。".into());
        }
        session.active_revision = Some(project.revision);
        session.ui.view = View::Ready {
            port: hello.port,
            session_token: hello.session_token,
            generation,
        };
        if let Some(key) = session.ui.selected.clone() {
            session.remember(Some(key));
        }
    }
    notify(window);
    loop {
        thread::sleep(Duration::from_millis(100));
        if let Some(status) = child_status()? {
            return Err(exit_reason(status, &startup.diagnostic));
        }
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_shell::init())
        .manage(Desktop::default())
        .setup(|app| {
            let directory = match std::env::var_os("LOCALAPPDATA") {
                Some(base) => PathBuf::from(base).join(&app.config().identifier),
                None => app.path().app_local_data_dir()?,
            };
            let path = directory.join("project-library.json");
            let saved = Remembered::read(&path);
            let state = app.state::<Desktop>();
            let mut session = state.lock().unwrap();
            session.settings = Some(path);
            match saved {
                Ok(Some(saved)) => {
                    session.ui.browsing = true;
                    drop(session);
                    if let Some(window) = app.get_webview_window("main") {
                        scan_library(window, saved.root, saved.selected);
                    }
                }
                Err(_) => {
                    session.ui.notice = "无法读取上次的目录设置，请重新选择项目根目录。".into()
                }
                Ok(None) => {}
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            choose_project,
            choose_directory,
            choose_source,
            create_project,
            refresh_projects,
            open_project,
            session_status
        ])
        .on_window_event(|window, event| {
            if matches!(
                event,
                WindowEvent::CloseRequested { .. } | WindowEvent::Destroyed
            ) {
                let state = window.state::<Desktop>();
                let child = {
                    let mut session = state.lock().unwrap();
                    if let WindowEvent::CloseRequested { api, .. } = event {
                        if let Err(message) = session.prepare_close() {
                            api.prevent_close();
                            session.ui.notice = message;
                            drop(session);
                            let _ = window.emit_to("main", "session-updated", ());
                            return;
                        }
                    }
                    session.closing = true;
                    session.child.take()
                };
                if let Some(service) = child {
                    service.shutdown();
                }
            }
        })
        .run(tauri::generate_context!())
        .expect("unable to run the Game Localizer window");
}
