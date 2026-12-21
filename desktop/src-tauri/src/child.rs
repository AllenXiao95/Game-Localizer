use crate::protocol::MAX_MESSAGE;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::mem::{size_of, zeroed};
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::process::{Child, Command, ExitStatus};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};

pub struct Service {
    pub process: Child,
    _job: OwnedHandle,
}

pub struct Startup {
    pub line: Receiver<Result<Vec<u8>, String>>,
    pub diagnostic: Receiver<String>,
}

fn lifetime_job() -> io::Result<OwnedHandle> {
    // No name or inheritable handle. Only this host can keep this job alive.
    unsafe {
        let raw = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if raw.is_null() {
            return Err(io::Error::last_os_error());
        }
        let job = OwnedHandle::from_raw_handle(raw);
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            raw,
            JobObjectExtendedLimitInformation,
            (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        ) == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(job)
    }
}

impl Service {
    pub fn spawn(mut command: Command) -> Result<(Self, Startup), String> {
        let job = lifetime_job().map_err(|err| format!("无法建立子进程退出保护：{err}"))?;
        let mut process = command
            .spawn()
            .map_err(|err| format!("无法启动随包的 Python 服务：{err}"))?;
        // Assign the actual Child handle, never an independently looked-up PID.
        if unsafe { AssignProcessToJobObject(job.as_raw_handle(), process.as_raw_handle()) } == 0 {
            let error = io::Error::last_os_error();
            drop(process.stdin.take());
            let _ = process.kill();
            return Err(format!("无法托管本次子进程：{error}"));
        }
        let mut service = Self { process, _job: job };
        let stdout = service.process.stdout.take().ok_or("缺少启动消息管道。")?;
        let stderr = service.process.stderr.take().ok_or("缺少诊断管道。")?;
        let (sender, line) = mpsc::channel();
        thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut bytes = Vec::new();
            let result = (&mut reader)
                .take((MAX_MESSAGE + 1) as u64)
                .read_until(b'\n', &mut bytes);
            let line = match result {
                Ok(0) => Err("子进程在发送启动消息前关闭了输出。".into()),
                Ok(_) if bytes.len() > MAX_MESSAGE || !bytes.ends_with(b"\n") => {
                    Err("启动消息过长或缺少换行。".into())
                }
                Ok(_) => Ok(bytes),
                Err(_) => Err("无法读取子进程启动消息。".into()),
            };
            let _ = sender.send(line);
            let _ = io::copy(&mut reader, &mut io::sink());
        });
        let (sender, diagnostic) = mpsc::channel();
        thread::spawn(move || {
            let mut reader = BufReader::new(stderr);
            let mut bytes = Vec::new();
            let _ = (&mut reader).take(1024).read_until(b'\n', &mut bytes);
            let _ = sender.send(String::from_utf8_lossy(&bytes).into_owned());
            let _ = io::copy(&mut reader, &mut io::sink());
        });
        service
            .process
            .stdin
            .as_mut()
            .ok_or("缺少子进程控制管道。")?
            .write_all(b"start\n")
            .map_err(|_| "子进程在托管启动前退出。")?;
        Ok((service, Startup { line, diagnostic }))
    }

    pub fn shutdown(mut self) {
        if let Some(mut stdin) = self.process.stdin.take() {
            let _ = stdin.write_all(b"shutdown\n");
        }
        let deadline = Instant::now() + Duration::from_secs(2);
        while matches!(self.process.try_wait(), Ok(None)) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(25));
        }
        // Dropping the job also reclaims an unresponsive child or its descendants.
    }
}

pub fn exit_reason(status: ExitStatus, diagnostic: &Receiver<String>) -> String {
    let line = diagnostic
        .recv_timeout(Duration::from_millis(120))
        .unwrap_or_default();
    // These are public sidecar diagnostics. Raw parser errors may contain project data.
    let reason = match line.trim() {
        "Cannot read or validate the selected project YAML." => "Python 重新校验项目 YAML 失败。",
        "Invalid or unavailable resource adapter type." => {
            "项目配置中的资源适配器类型无效，或当前桌面包未包含该适配器。"
        }
        "The selected project YAML does not exist or cannot be accessed." => {
            "所选文件已移除或无法访问。"
        }
        "Select a regular .yaml or .yml project file." => "所选路径不是 YAML 项目文件。",
        "The selected project is no longer in the selected directory." => {
            "所选项目已移出根目录或根目录无法访问，请刷新项目列表。"
        }
        "Select a resource variant with --variant or paths.default_variant." => {
            "多环境项目需要在 paths.default_variant 指定默认环境。"
        }
        "Cannot load the packaged Dashboard assets." => "随包的 Dashboard 资源无法加载。",
        "Cannot start or communicate with the local Dashboard." => "本机 Dashboard 启动失败。",
        _ => "",
    };
    format!(
        "Python 子进程提前退出（退出码 {}）。{reason}",
        status
            .code()
            .map(|n| n.to_string())
            .unwrap_or_else(|| "未知".into())
    )
}
