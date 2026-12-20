use serde::Deserialize;
use std::fs;
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

pub const STARTUP_TIMEOUT: Duration = Duration::from_secs(12);
pub const MAX_MESSAGE: usize = 16 * 1024;
const PROTOCOL: u32 = 2;
const SESSION_HEADER: &str = "X-Localizer-Session";

pub struct Project {
    pub path: PathBuf,
    pub id: String,
    pub name: String,
    pub revision: u64,
}

impl Project {
    pub fn selected(path: &Path, root: Option<&Path>) -> Result<Self, String> {
        let path = dunce::canonicalize(path).map_err(|_| "所选项目文件不存在或无法访问。")?;
        if root.is_some_and(|root| !path.starts_with(root)) {
            return Err("所选项目已移出当前根目录，请刷新项目列表。".into());
        }
        let ext = path.extension().and_then(|v| v.to_str()).unwrap_or("");
        if !path.is_file() || !(ext.eq_ignore_ascii_case("yaml") || ext.eq_ignore_ascii_case("yml"))
        {
            return Err("请选择 .yaml 或 .yml 项目文件。".into());
        }
        // Only read the identity here. Python owns validation of the full project schema.
        let text = fs::read_to_string(&path).map_err(|_| "无法以 UTF-8 读取所选项目文件。")?;
        // PyYAML accepts the UTF-8 signature written by Windows editors. The
        // Rust reader needs it stripped before parsing the same document.
        let mut yaml: serde_yaml_ng::Value = serde_yaml_ng::from_str(
            text.strip_prefix('\u{feff}').unwrap_or(&text),
        )
        .map_err(|error| match error.location() {
            Some(mark) => format!(
                "所选文件的 YAML 格式无效（第 {} 行，第 {} 列）。",
                mark.line(),
                mark.column()
            ),
            None => "所选文件的 YAML 格式无效。".to_owned(),
        })?;
        yaml.apply_merge()
            .map_err(|_| "项目 YAML 的合并字段无效。")?;
        let id = yaml["project"]["id"]
            .as_str()
            .filter(|id| !id.trim().is_empty())
            .ok_or("所选文件缺少有效的 project.id。")?;
        let mut revision = DefaultHasher::new();
        text.hash(&mut revision);
        Ok(Self {
            path,
            id: id.to_owned(),
            name: yaml["project"]["name"]
                .as_str()
                .filter(|name| !name.trim().is_empty())
                .unwrap_or(id)
                .to_owned(),
            revision: revision.finish(),
        })
    }
}

#[derive(Debug, Deserialize)]
pub struct Handshake {
    pid: u32,
    project_id: String,
    pub port: u16,
    mode: String,
    config_path: PathBuf,
    #[serde(default)]
    pub session_token: String,
}

pub fn verify(bytes: &[u8], stage: &str, pid: u32, project: &Project) -> Result<Handshake, String> {
    // Report an incompatible protocol even if its other fields use a different schema.
    #[derive(Deserialize)]
    struct Version {
        protocol_version: u32,
    }
    let version: Version =
        serde_json::from_slice(bytes).map_err(|_| format!("{stage}缺少有效的 JSON 协议版本。"))?;
    if version.protocol_version != PROTOCOL {
        return Err(format!(
            "{stage}协议版本不符（服务为 {}，窗口要求 {PROTOCOL}）。",
            version.protocol_version
        ));
    }
    let hello: Handshake =
        serde_json::from_slice(bytes).map_err(|_| format!("{stage}字段缺失或类型无效。"))?;
    if hello.pid != pid {
        return Err(format!(
            "{stage}进程不符（服务报告 {}，本次子进程为 {pid}）。",
            hello.pid
        ));
    }
    if hello.project_id != project.id {
        return Err(format!("{stage}的项目 ID 与所选文件不一致。"));
    }
    if dunce::simplified(&hello.config_path) != dunce::simplified(&project.path) {
        return Err(format!("{stage}的配置路径与所选文件不一致。"));
    }
    if hello.port == 0 {
        return Err(format!("{stage}返回了无效端口 0。"));
    }
    if hello.mode != "read_write" {
        return Err(format!("{stage}未确认任务执行模式。"));
    }
    Ok(hello)
}

pub fn check_health(
    hello: &Handshake,
    pid: u32,
    project: &Project,
    deadline: Instant,
) -> Result<(), String> {
    if hello.session_token.len() != 64
        || !hello
            .session_token
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit())
    {
        return Err("启动消息缺少有效的桌面会话凭证。".into());
    }
    let remaining = deadline
        .checked_duration_since(Instant::now())
        .ok_or("启动握手超时（12 秒）。")?;
    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(remaining.min(Duration::from_secs(3)))
        .build()
        .map_err(|_| "无法初始化本机健康检查。")?;
    let response = client
        .get(format!("http://127.0.0.1:{}/api/health", hello.port))
        .header(SESSION_HEADER, &hello.session_token)
        .send()
        .map_err(|err| {
            if err.is_timeout() {
                "健康检查超时。"
            } else {
                "无法连接本次服务的健康端点。"
            }
        })?;
    if response.status() != reqwest::StatusCode::OK {
        return Err(format!(
            "健康检查返回 HTTP {}。",
            response.status().as_u16()
        ));
    }
    let mut bytes = Vec::new();
    response
        .take((MAX_MESSAGE + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(|_| "健康响应超时或传输中断。")?;
    if bytes.len() > MAX_MESSAGE {
        return Err("健康响应超过大小限制。".into());
    }
    let health = verify(&bytes, "健康响应", pid, project)?;
    if health.port != hello.port {
        return Err("健康响应端口与启动消息不一致。".into());
    }
    Ok(())
}

pub fn prepare_close(port: u16, token: &str) -> Result<(), String> {
    let response = reqwest::blocking::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_millis(900))
        .build()
        .and_then(|client| {
            client
                .post(format!("http://127.0.0.1:{port}/_desktop/prepare-close"))
                .header(SESSION_HEADER, token)
                .send()
        })
        .map_err(|_| "无法确认任务状态，请稍后重试。")?;
    match response.status() {
        reqwest::StatusCode::OK => Ok(()),
        reqwest::StatusCode::CONFLICT => {
            Err("项目有正在处理的操作或排队任务，完成后可切换项目或关闭窗口。".into())
        }
        _ => Err("无法确认任务状态，请稍后重试。".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn both_messages_must_identify_this_process_and_selected_config() {
        let project = Project {
            path: PathBuf::from(r"C:\项目 A\game.yaml"),
            id: "game-a".into(),
            name: "Game A".into(),
            revision: 0,
        };
        let valid = json!({"protocol_version":2, "pid":55, "port":1234, "mode":"read_write",
            "project_id":project.id, "config_path":project.path});
        for stage in ["启动消息", "健康响应"] {
            assert!(verify(&serde_json::to_vec(&valid).unwrap(), stage, 55, &project).is_ok());
            for (key, value, reason) in [
                ("protocol_version", json!(9), "协议版本不符"),
                ("pid", json!(56), "进程不符"),
                ("port", json!(0), "端口"),
                ("mode", json!("read_only"), "任务执行模式"),
                ("project_id", json!("other"), "项目 ID"),
                ("config_path", json!(r"C:\项目 B\game.yaml"), "配置路径"),
            ] {
                let mut wrong = valid.clone();
                wrong[key] = value;
                let message =
                    verify(&serde_json::to_vec(&wrong).unwrap(), stage, 55, &project).unwrap_err();
                assert!(
                    message.contains(stage) && message.contains(reason),
                    "{message}"
                );
            }
            assert!(verify(br#"{"protocol_version":8}"#, stage, 55, &project)
                .unwrap_err()
                .contains("协议版本不符"));
        }
    }
}
