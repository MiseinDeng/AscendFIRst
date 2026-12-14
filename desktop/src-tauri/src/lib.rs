use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::ffi::{OsStr, OsString};
use std::fs;
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Component, Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::webview::NewWindowResponse;
use tauri::{
    AppHandle, DragDropEvent, Emitter, Manager, RunEvent, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder, WindowEvent,
};
use url::Url;

mod desktop_events;
mod window_state;
#[cfg(target_os = "windows")]
mod windows_native;

use desktop_events::{DesktopAction, DesktopEvent, DesktopEvents};

#[cfg(target_os = "windows")]
use std::os::windows::{ffi::OsStrExt, process::CommandExt};

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(15);
const ENGINE_LOG_NAME: &str = "workspace-engine.log";
const ENGINE_LOG_ROTATION_BYTES: u64 = 2 * 1024 * 1024;
const ENGINE_LOG_TAIL_BYTES: usize = 16 * 1024;
const ENGINE_LOG_TAIL_LINES: usize = 80;

// Use Tauri's authenticated postMessage transport directly so the strict
// connect-src policy does not need a separate IPC origin.
const INVOKE_SCRIPT: &str = r#"
(() => {
    const invokeKey = __INVOKE_KEY__;
    Object.defineProperty(window.__TAURI_INTERNALS__, 'postMessage', {
        value(message) {
            const data = JSON.stringify({
                ...message,
                options: {...message.options, customProtocolIpcBlocked: true},
                __TAURI_INVOKE_KEY__: invokeKey
            }, (_, value) => {
                if (value instanceof Map) return Object.fromEntries(value);
                if (value instanceof ArrayBuffer) return Array.from(new Uint8Array(value));
                if (value instanceof Uint8Array) return Array.from(value);
                if (value && typeof value === 'object' && value.__TAURI_TO_IPC_KEY__) {
                    return value.__TAURI_TO_IPC_KEY__();
                }
                return value;
            });
            window.ipc.postMessage(data);
        }
    });
})();
"#;

#[derive(Default)]
struct BackendState {
    state_dir: Option<PathBuf>,
    project_root: Option<PathBuf>,
    python_executable: Option<PathBuf>,
    log_path: Option<PathBuf>,
    reused_existing: bool,
    last_error: Option<String>,
    connection: Option<BackendConnection>,
    owned_child: Option<Child>,
}

#[derive(Default)]
struct DesktopRuntime {
    backend: Mutex<BackendState>,
    events: Mutex<DesktopEvents>,
    quitting: AtomicBool,
}

#[derive(Deserialize)]
struct Session {
    service: String,
    state_dir: PathBuf,
    workspace_id: String,
    token: String,
    pid: Option<u32>,
    parent_pid: Option<u32>,
}

struct BackendConnection {
    port: u16,
    session: Session,
}

impl BackendConnection {
    fn owns_child(&self, child: &mut Child) -> bool {
        // A Windows virtualenv Python may start the actual interpreter in
        // a child of its executable redirector.
        let pid = Some(child.id());
        (self.session.pid == pid || self.session.parent_pid == pid)
            && matches!(child.try_wait(), Ok(None))
    }
}

#[derive(Serialize)]
struct BootstrapStatus {
    ready: bool,
    url: Option<String>,
    token: Option<String>,
    workspace_id: Option<String>,
    reused: bool,
    error: Option<String>,
}

#[derive(Serialize)]
struct EngineDiagnostics {
    connected: bool,
    reused: bool,
    owned: bool,
    pid: Option<u32>,
    port: Option<u16>,
    url: Option<String>,
    workspace_id: Option<String>,
    python_executable: Option<PathBuf>,
    project_root: Option<PathBuf>,
    state_dir: Option<PathBuf>,
    log_path: Option<PathBuf>,
    log_tail: String,
    active_count: Option<u64>,
    active_tasks: Vec<Value>,
    last_error: Option<String>,
}

impl BootstrapStatus {
    fn failed(error: String) -> Self {
        Self {
            ready: false,
            url: None,
            token: None,
            workspace_id: None,
            reused: false,
            error: Some(error),
        }
    }
}

#[derive(Deserialize, Default, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum QuitMode {
    #[default]
    DetachIfActive,
    StopAll,
}

fn find_project_root() -> Option<PathBuf> {
    if let Some(explicit) = std::env::var_os("ASCENDFIRST_ROOT") {
        let path = PathBuf::from(explicit);
        if path.join("workspace.py").is_file() {
            return Some(path);
        }
    }
    let executable = std::env::current_exe().ok();
    let current_dir = std::env::current_dir().ok();
    executable
        .as_deref()
        .and_then(Path::parent)
        .into_iter()
        .flat_map(|dir| dir.ancestors().take(7))
        .chain(
            current_dir
                .as_deref()
                .into_iter()
                .flat_map(|dir| dir.ancestors().take(4)),
        )
        .find(|dir| dir.join("workspace.py").is_file() && dir.join("web/index.html").is_file())
        .map(Path::to_path_buf)
}

fn user_state_dir(os: &str, env: impl Fn(&str) -> Option<OsString>) -> Option<PathBuf> {
    let absolute_path = |name| {
        env(name)
            .map(PathBuf::from)
            .filter(|path| path.is_absolute())
    };
    match os {
        "windows" => absolute_path("LOCALAPPDATA").map(|dir| dir.join("AscendFIRst/state")),
        "linux" => absolute_path("XDG_STATE_HOME")
            .or_else(|| absolute_path("HOME").map(|dir| dir.join(".local/state")))
            .map(|dir| dir.join("ascendfirst")),
        "macos" => absolute_path("HOME")
            .map(|dir| dir.join("Library/Application Support/AscendFIRst/state")),
        _ => None,
    }
}

fn directory_accepts_writes(dir: &Path) -> bool {
    static NEXT_PROBE: AtomicU64 = AtomicU64::new(0);
    let timestamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let probe = dir.join(format!(
        ".ascendfirst-write-probe-{}-{timestamp}-{}",
        std::process::id(),
        NEXT_PROBE.fetch_add(1, Ordering::Relaxed),
    ));
    let Ok(mut file) = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&probe)
    else {
        return false;
    };
    let wrote = file.write_all(b"1").is_ok();
    drop(file);
    fs::remove_file(probe).is_ok() && wrote
}

fn select_state_dir(
    project_root: &Path,
    explicit: Option<OsString>,
    per_user: Option<PathBuf>,
) -> Result<PathBuf, String> {
    if let Some(explicit) = explicit.filter(|value| !value.is_empty()) {
        return Ok(project_root.join(explicit));
    }

    let portable = project_root.join(".state");
    let probe_dir = match fs::symlink_metadata(&portable) {
        Err(err) if err.kind() == io::ErrorKind::NotFound => project_root,
        _ => &portable,
    };
    if directory_accepts_writes(probe_dir) {
        return Ok(portable);
    }
    per_user.ok_or_else(|| {
        format!(
            "无法写入工作台数据目录 {}，也无法定位用户状态目录。请设置 ASCENDFIRST_STATE_DIR。",
            portable.display(),
        )
    })
}

fn resolve_state_dir(project_root: &Path) -> Result<PathBuf, String> {
    select_state_dir(
        project_root,
        std::env::var_os("ASCENDFIRST_STATE_DIR"),
        user_state_dir(std::env::consts::OS, |name| std::env::var_os(name)),
    )
}

fn matches_state_dir(reported: &Path, expected: &Path) -> bool {
    let Ok(expected) = fs::canonicalize(expected) else {
        return false;
    };
    #[cfg(target_os = "windows")]
    {
        fn windows_path_key(path: &Path) -> String {
            let path = path.to_string_lossy();
            if let Some(unc) = path.strip_prefix(r"\\?\UNC\") {
                format!(r"\\{unc}")
            } else {
                path.strip_prefix(r"\\?\").unwrap_or(&path).to_string()
            }
        }
        return windows_path_key(reported).eq_ignore_ascii_case(&windows_path_key(&expected));
    }
    #[cfg(not(target_os = "windows"))]
    return reported == expected;
}

fn valid_token(token: &str) -> bool {
    !token.is_empty()
        && token
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
}

fn request_json(
    port: u16,
    path: &str,
    token: Option<&str>,
    body: Option<&str>,
) -> Result<(u16, Value), String> {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&address, Duration::from_millis(450))
        .map_err(|err| format!("连接本地工作台失败：{err}"))?;
    let timeout = Some(if body.is_some() {
        Duration::from_secs(12)
    } else {
        Duration::from_secs(2)
    });
    stream
        .set_read_timeout(timeout)
        .map_err(|err| err.to_string())?;
    stream
        .set_write_timeout(timeout)
        .map_err(|err| err.to_string())?;
    let method = if body.is_some() { "POST" } else { "GET" };
    let mut headers = format!(
        "{method} {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nConnection: close\r\n"
    );
    if let Some(token) = token {
        if !valid_token(token) {
            return Err("工作台会话令牌无效。".into());
        }
        headers.push_str(&format!("X-Workspace-Token: {token}\r\n"));
    }
    if let Some(body) = body {
        headers.push_str(&format!(
            "Content-Type: application/json\r\nContent-Length: {}\r\n",
            body.len()
        ));
    }
    headers.push_str("\r\n");
    stream
        .write_all(headers.as_bytes())
        .and_then(|_| stream.write_all(body.unwrap_or("").as_bytes()))
        .map_err(|err| format!("发送工作台请求失败：{err}"))?;

    let mut response = String::new();
    stream
        .take(1024 * 1024)
        .read_to_string(&mut response)
        .map_err(|err| format!("读取工作台响应失败：{err}"))?;
    let (headers, body) = response
        .split_once("\r\n\r\n")
        .ok_or("工作台响应格式无效。")?;
    let status = headers
        .lines()
        .next()
        .and_then(|line| line.strip_prefix("HTTP/1."))
        .and_then(|line| line.split_ascii_whitespace().nth(1))
        .and_then(|status| status.parse().ok())
        .ok_or("工作台响应状态无效。")?;
    let payload = serde_json::from_str(body).map_err(|_| "工作台响应内容无效。")?;
    Ok((status, payload))
}

fn probe_session(port: u16, expected_state_dir: &Path) -> Option<Session> {
    let (200, payload) = request_json(port, "/api/session", None, None).ok()? else {
        return None;
    };
    let session: Session = serde_json::from_value(payload).ok()?;
    let workspace_id = fs::read_to_string(expected_state_dir.join("workspace-id")).ok()?;
    (session.service == "AscendFIRst"
        && !session.workspace_id.is_empty()
        && session.workspace_id == workspace_id.trim()
        && valid_token(&session.token)
        && matches_state_dir(&session.state_dir, expected_state_dir))
    .then_some(session)
}

fn active_connection(state_dir: &Path) -> Option<BackendConnection> {
    let raw = fs::read_to_string(state_dir.join("workspace-port")).ok()?;
    let port = raw.trim().parse().ok()?;
    if port == 0 {
        return None;
    }
    let session = probe_session(port, state_dir)?;
    Some(BackendConnection { port, session })
}

fn resolve_python_executable(program: &OsStr, prefix_args: &[&str]) -> Option<PathBuf> {
    let mut cmd = Command::new(program);
    cmd.args(prefix_args)
        .args([
            "-X",
            "utf8",
            "-c",
            "import sys; print(sys.executable) if sys.version_info >= (3, 10) else sys.exit(1)",
        ])
        .stdin(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let output = cmd.output().ok()?;
    if !output.status.success() {
        return None;
    }
    let path = PathBuf::from(String::from_utf8(output.stdout).ok()?.trim());
    path.is_file().then_some(path)
}

fn select_python(
    executable_dir: Option<&Path>,
    project_root: Option<&Path>,
    explicit: Option<OsString>,
    mut probe: impl FnMut(&OsStr, &[&str]) -> Option<PathBuf>,
) -> Option<PathBuf> {
    #[cfg(target_os = "windows")]
    const PRIVATE_PYTHON_PATHS: &[&str] = &["runtime/python/python.exe"];
    #[cfg(not(target_os = "windows"))]
    const PRIVATE_PYTHON_PATHS: &[&str] =
        &["runtime/python/bin/python3", "runtime/python/bin/python"];

    if let Some(python) = explicit.as_deref().and_then(|program| probe(program, &[])) {
        return Some(python);
    }
    #[cfg(target_os = "windows")]
    let preferred = probe("py".as_ref(), &["-3.14"]);
    #[cfg(not(target_os = "windows"))]
    let preferred = probe("python3.14".as_ref(), &[]);
    if preferred.is_some() {
        return preferred;
    }
    let private = executable_dir
        .into_iter()
        .chain(project_root)
        .flat_map(|dir| PRIVATE_PYTHON_PATHS.iter().map(move |path| dir.join(path)))
        .filter(|path| path.is_file());
    if let Some(python) = private
        .map(PathBuf::into_os_string)
        .find_map(|program| probe(&program, &[]))
    {
        return Some(python);
    }
    #[cfg(target_os = "windows")]
    for version in ["-3.12", "-3.13", "-3.11", "-3.10"] {
        if let Some(resolved) = probe("py".as_ref(), &[version]) {
            return Some(resolved);
        }
    }
    ["python", "python3"]
        .into_iter()
        .find_map(|program| probe(program.as_ref(), &[]))
}

fn detect_python_executable(project_root: Option<&Path>) -> Option<PathBuf> {
    let executable = std::env::current_exe().ok();
    select_python(
        executable.as_deref().and_then(Path::parent),
        project_root,
        std::env::var_os("ASCENDFIRST_PYTHON"),
        resolve_python_executable,
    )
}

fn engine_log_path(state_dir: &Path) -> PathBuf {
    state_dir.join("logs").join(ENGINE_LOG_NAME)
}

fn open_engine_log(path: &Path) -> io::Result<fs::File> {
    fs::create_dir_all(path.parent().expect("engine log directory"))?;
    match fs::symlink_metadata(path) {
        Ok(meta) if !meta.is_file() => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "日志不是常规文件",
            ));
        }
        Ok(meta) if meta.len() > ENGINE_LOG_ROTATION_BYTES => {
            fs::rename(path, path.with_extension("log.1"))?;
        }
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }
    fs::OpenOptions::new().create(true).append(true).open(path)
}

fn read_engine_log_tail(path: &Path) -> io::Result<String> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() => {}
        Ok(_) => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "日志不是常规文件",
            ))
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(String::new()),
        Err(error) => return Err(error),
    }
    let mut file = fs::File::open(path)?;
    let start = file
        .metadata()?
        .len()
        .saturating_sub(ENGINE_LOG_TAIL_BYTES as u64);
    file.seek(SeekFrom::Start(start))?;
    let mut bytes = Vec::new();
    file.take(ENGINE_LOG_TAIL_BYTES as u64)
        .read_to_end(&mut bytes)?;
    let lines = bytes.strip_suffix(b"\n").unwrap_or(&bytes);
    let mut offset = lines
        .iter()
        .enumerate()
        .rev()
        .filter(|(_, byte)| **byte == b'\n')
        .nth(ENGINE_LOG_TAIL_LINES - 1)
        .map_or(0, |(index, _)| index + 1);
    if start > 0 && offset == 0 {
        // Drop the partial first line when another line is available.
        offset = lines
            .iter()
            .position(|&byte| byte == b'\n')
            .map_or(0, |index| index + 1);
    }
    let tail = String::from_utf8_lossy(&bytes[offset..]);
    let mut offset = tail.len().saturating_sub(ENGINE_LOG_TAIL_BYTES);
    while !tail.is_char_boundary(offset) {
        offset += 1;
    }
    Ok(tail[offset..].to_owned())
}

fn spawn_backend(
    python: &Path,
    project_root: &Path,
    state_dir: &Path,
    log_path: &Path,
) -> Result<Child, String> {
    let mut log = open_engine_log(log_path).map_err(|err| format!("无法打开引擎日志：{err}"))?;
    let timestamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    writeln!(
        log,
        "\n--- AscendFIRst 引擎启动（Unix UTC {}.{:03}） ---\nPython: {}\n项目目录: {}\n数据目录: {}",
        timestamp.as_secs(),
        timestamp.subsec_millis(),
        python.display(),
        project_root.display(),
        state_dir.display(),
    )
    .map_err(|err| format!("无法写入引擎日志：{err}"))?;
    let stderr = log
        .try_clone()
        .map_err(|err| format!("无法复制引擎日志句柄：{err}"))?;
    let mut command = Command::new(python);
    command
        .args(["-X", "utf8", "-B", "-u", "workspace.py", "--state-dir"])
        .arg(state_dir)
        .args(["--port", "0", "--no-browser"])
        .current_dir(project_root)
        .env("ASCENDFIRST_PYTHON", python)
        .env("ASCENDFIRST_ROOT", project_root)
        .env("ASCENDFIRST_STATE_DIR", state_dir)
        .env("PYTHONIOENCODING", "utf-8")
        .env("PYTHONUTF8", "1")
        .stdin(Stdio::null())
        .stdout(log)
        .stderr(stderr);
    #[cfg(target_os = "windows")]
    command.creation_flags(CREATE_NO_WINDOW);
    command
        .spawn()
        .map_err(|err| format!("启动本地工作台进程失败：{err}"))
}

fn attach(backend: &mut BackendState, connection: BackendConnection) -> BootstrapStatus {
    let owned = backend
        .owned_child
        .as_mut()
        .is_some_and(|child| connection.owns_child(child));
    backend.reused_existing = !owned;
    let status = BootstrapStatus {
        ready: true,
        url: Some(format!("http://127.0.0.1:{}", connection.port)),
        token: Some(connection.session.token.clone()),
        workspace_id: Some(connection.session.workspace_id.clone()),
        reused: backend.reused_existing,
        error: None,
    };
    backend.connection = Some(connection);
    status
}

fn ensure_backend_running(runtime: &DesktopRuntime) -> Result<BootstrapStatus, String> {
    let mut backend = runtime.backend.lock().map_err(|err| err.to_string())?;
    ensure_backend_running_locked(runtime, &mut backend)
}

fn ensure_backend_running_locked(
    runtime: &DesktopRuntime,
    backend: &mut BackendState,
) -> Result<BootstrapStatus, String> {
    let result = connect_or_spawn_backend(runtime, backend);
    backend.last_error = result.as_ref().err().cloned();
    result
}

fn connect_or_spawn_backend(
    runtime: &DesktopRuntime,
    backend: &mut BackendState,
) -> Result<BootstrapStatus, String> {
    if runtime.quitting.load(Ordering::SeqCst) {
        return Err("桌面应用正在退出。".into());
    }
    let root = find_project_root().ok_or(
        "未找到 AscendFIRst 工作台目录。可设置 ASCENDFIRST_ROOT 指定包含 workspace.py 的路径。",
    )?;
    let root = fs::canonicalize(&root).map_err(|err| format!("无法定位工作台目录：{err}"))?;
    let state_dir = match &backend.state_dir {
        Some(state_dir) => state_dir.clone(),
        None => resolve_state_dir(&root)?,
    };
    let state_dir = if state_dir.is_absolute() {
        state_dir
    } else {
        std::env::current_dir()
            .map_err(|err| err.to_string())?
            .join(state_dir)
    };
    let log_path = engine_log_path(&state_dir);
    backend.project_root = Some(root.clone());
    backend.state_dir = Some(state_dir.clone());
    backend.log_path = Some(log_path.clone());
    fs::create_dir_all(&state_dir).map_err(|err| format!("无法创建工作台数据目录：{err}"))?;

    if let Some(connection) = active_connection(&state_dir) {
        return Ok(attach(backend, connection));
    }
    backend.connection = None;
    if let Some(child) = backend.owned_child.as_mut() {
        if child.try_wait().map_err(|err| err.to_string())?.is_some() {
            backend.owned_child = None;
        }
    }
    if backend.owned_child.is_none() {
        backend.reused_existing = false;
        backend.python_executable = detect_python_executable(Some(&root));
        let python = backend
            .python_executable
            .as_deref()
            .ok_or("未检测到可用的 Python 3.10+。请先安装 Python，或设置 ASCENDFIRST_PYTHON。")?;
        backend.owned_child = Some(spawn_backend(python, &root, &state_dir, &log_path)?);
    }

    let deadline = Instant::now() + Duration::from_secs(15);
    let mut last_exit = None;
    while Instant::now() < deadline {
        if let Some(connection) = active_connection(&state_dir) {
            return Ok(attach(backend, connection));
        }
        if runtime.quitting.load(Ordering::SeqCst) {
            return Err("桌面应用正在退出。".into());
        }
        if let Some(child) = backend.owned_child.as_mut() {
            if let Some(status) = child.try_wait().map_err(|err| err.to_string())? {
                backend.owned_child = None;
                last_exit = Some((status, Instant::now()));
            }
        }
        if let Some((status, since)) = last_exit {
            // A competing launcher may have won the workspace lock but can
            // still be publishing its port as our child exits.
            if since.elapsed() >= Duration::from_secs(2) {
                return Err(format!(
                    "本地工作台进程已退出（{status}）。请查看引擎日志。"
                ));
            }
        }
        thread::sleep(Duration::from_millis(125));
    }
    Err("等待本地 AscendFIRst 工作台服务就绪超时（15 秒）。".into())
}

fn backend_runtime(connection: &BackendConnection) -> Result<Value, String> {
    let (status, data) = request_json(
        connection.port,
        "/api/desktop/runtime",
        Some(&connection.session.token),
        None,
    )?;
    if status != 200
        || data.get("active_count").and_then(Value::as_u64).is_none()
        || data.get("active_tasks").and_then(Value::as_array).is_none()
    {
        return Err("无法确认后台任务状态。".into());
    }
    Ok(data)
}

fn request_shutdown(connection: &BackendConnection, mode: &str) -> Result<bool, String> {
    let (status, data) = request_json(
        connection.port,
        "/api/desktop/shutdown",
        Some(&connection.session.token),
        Some(&json!({"mode": mode}).to_string()),
    )?;
    if status == 200 && data.get("shutting_down").and_then(Value::as_bool) == Some(true) {
        return Ok(true);
    }
    if status == 409 && mode == "graceful" {
        return Ok(false);
    }
    Err(data
        .get("error")
        .and_then(Value::as_str)
        .unwrap_or("后台未接受退出请求。")
        .to_string())
}

fn wait_for_shutdown(
    connection: &BackendConnection,
    child: Option<&mut Child>,
    timeout: Duration,
) -> Result<bool, String> {
    let deadline = Instant::now() + timeout;
    if let Some(child) = child {
        while Instant::now() < deadline {
            if child.try_wait().map_err(|err| err.to_string())?.is_some() {
                return Ok(true);
            }
            thread::sleep(Duration::from_millis(125));
        }
        return Ok(false);
    }

    // For an externally started engine there is no child handle. The service
    // closes its listener after the shutdown route has drained cancellation.
    let address = SocketAddr::from(([127, 0, 0, 1], connection.port));
    while Instant::now() < deadline {
        match TcpStream::connect_timeout(&address, Duration::from_millis(450)) {
            Err(err) if err.kind() == std::io::ErrorKind::ConnectionRefused => return Ok(true),
            _ => thread::sleep(Duration::from_millis(125)),
        }
    }
    Ok(false)
}

fn engine_diagnostics(runtime: &DesktopRuntime) -> Result<EngineDiagnostics, String> {
    let mut backend = runtime.backend.lock().map_err(|err| err.to_string())?;
    discover_if_unattached(&mut backend);
    let BackendState {
        connection,
        owned_child,
        ..
    } = &mut *backend;
    let owned = match (connection.as_ref(), owned_child.as_mut()) {
        (Some(connection), Some(child)) => connection.owns_child(child),
        _ => false,
    };
    let connection = connection.as_ref();
    let (status, runtime_error) = match connection.map(backend_runtime).transpose() {
        Ok(status) => (status, None),
        Err(error) => (None, Some(error)),
    };
    let status = status.as_ref();
    let engine_path = |key| {
        status
            .and_then(|data| data.get(key)?.as_str())
            .map(PathBuf::from)
    };
    let state_dir = configured_state_dir(&backend);
    let log_path = backend
        .log_path
        .clone()
        .or_else(|| state_dir.as_deref().map(engine_log_path));
    let (log_tail, log_error) = match log_path.as_deref().map(read_engine_log_tail).transpose() {
        Ok(log) => (log.unwrap_or_default(), None),
        Err(error) => (String::new(), Some(format!("无法读取引擎日志：{error}"))),
    };
    let connection = backend.connection.as_ref();
    Ok(EngineDiagnostics {
        connected: status.is_some(),
        reused: status.is_some() && backend.reused_existing,
        owned: status.is_some() && owned,
        pid: connection.and_then(|value| value.session.pid),
        port: connection.map(|value| value.port),
        url: connection.map(|value| format!("http://127.0.0.1:{}", value.port)),
        workspace_id: connection.map(|value| value.session.workspace_id.clone()),
        python_executable: engine_path("python_executable").or_else(|| {
            (!backend.reused_existing)
                .then(|| backend.python_executable.clone())
                .flatten()
        }),
        project_root: engine_path("project_root")
            .or_else(|| backend.project_root.clone())
            .or_else(find_project_root),
        state_dir,
        log_path,
        log_tail,
        active_count: status.and_then(|data| data["active_count"].as_u64()),
        active_tasks: status
            .and_then(|data| data["active_tasks"].as_array())
            .cloned()
            .unwrap_or_default(),
        last_error: backend.last_error.clone().or(runtime_error).or(log_error),
    })
}

fn active_restart_error(count: u64) -> String {
    format!("仍有 {count} 项活跃研究任务正在运行，请确认是否强制停止并重启本地引擎。")
}

fn stop_engine_for_restart(backend: &mut BackendState, force: bool) -> Result<(), String> {
    // Refresh the session identity before issuing a mutating request. A stale
    // port can be reused by another process after a crash.
    let current = configured_state_dir(backend)
        .as_deref()
        .and_then(active_connection);
    let BackendState {
        connection,
        owned_child,
        ..
    } = backend;
    if let Some(current) = current {
        *connection = Some(current);
    } else {
        if let Some(child) = owned_child.as_mut() {
            if child.try_wait().map_err(|err| err.to_string())?.is_none() {
                return Err("引擎进程仍在运行，暂时无法确认任务状态，请稍后重试。".into());
            }
        }
        if let Some(previous) = connection.as_ref() {
            #[cfg(target_os = "windows")]
            let process = previous
                .session
                .pid
                .map(windows_native::open_engine_process)
                .transpose()
                .map_err(|err| format!("无法确认旧引擎进程状态：{err}"))?
                .flatten();
            #[cfg(target_os = "windows")]
            if let Some(process) = process {
                if !process
                    .wait(Duration::ZERO)
                    .map_err(|err| err.to_string())?
                {
                    return Err("旧引擎仍在运行，暂时无法确认任务状态，请稍后重试。".into());
                }
            }
            #[cfg(not(target_os = "windows"))]
            if !wait_for_shutdown(previous, None, Duration::from_millis(550))? {
                return Err("旧引擎仍在运行，暂时无法确认任务状态，请稍后重试。".into());
            }
        }
        return Ok(());
    }
    let connection = connection.as_ref().expect("current engine connection");
    let status = backend_runtime(connection)?;
    let count = status["active_count"].as_u64().unwrap_or_default();
    if count > 0 && !force {
        return Err(active_restart_error(count));
    }
    let owned = owned_child
        .as_mut()
        .and_then(|child| connection.owns_child(child).then_some(child));
    #[cfg(target_os = "windows")]
    let external = if owned.is_none() {
        connection
            .session
            .pid
            .map(windows_native::open_engine_process)
            .transpose()
            .map_err(|err| format!("无法等待旧引擎进程退出：{err}"))?
            .flatten()
    } else {
        None
    };
    if !request_shutdown(connection, if force { "stop_all" } else { "graceful" })? {
        let count = backend_runtime(connection)?["active_count"]
            .as_u64()
            .unwrap_or_default();
        return Err(if count > 0 {
            active_restart_error(count)
        } else {
            "引擎正在处理其他请求，请稍后重试。".into()
        });
    }
    #[cfg(target_os = "windows")]
    if let Some(process) = external {
        return if process
            .wait(SHUTDOWN_TIMEOUT)
            .map_err(|err| err.to_string())?
        {
            Ok(())
        } else {
            Err("引擎仍在安全停止，请稍后重试。".into())
        };
    }
    if wait_for_shutdown(connection, owned, SHUTDOWN_TIMEOUT)? {
        Ok(())
    } else {
        Err("引擎仍在安全停止，请稍后重试。".into())
    }
}

fn restart_engine(runtime: &DesktopRuntime, force: bool) -> Result<BootstrapStatus, String> {
    let mut backend = runtime.backend.lock().map_err(|err| err.to_string())?;
    if runtime.quitting.load(Ordering::SeqCst) {
        return Err("桌面应用正在退出。".into());
    }
    if let Err(error) = stop_engine_for_restart(&mut backend, force) {
        backend.last_error = Some(error.clone());
        return Err(error);
    }
    backend.connection = None;
    // A competing launcher may have left us a separate child which has yet
    // to exit. Keep its handle so bootstrap can reap it or attach to it.
    ensure_backend_running_locked(runtime, &mut backend)
}

fn quit_backend(runtime: &DesktopRuntime, mode: QuitMode) -> Result<Option<u64>, String> {
    let mut backend = runtime.backend.lock().map_err(|err| err.to_string())?;
    discover_if_unattached(&mut backend);
    let BackendState {
        connection,
        owned_child,
        ..
    } = &mut *backend;
    let Some(connection) = connection else {
        let child_may_be_running = owned_child
            .as_mut()
            .is_some_and(|child| !matches!(child.try_wait(), Ok(Some(_))));
        return if mode == QuitMode::StopAll && child_may_be_running {
            Err("后台尚未就绪，暂时无法确认所有任务已停止。".into())
        } else {
            Ok(None)
        };
    };
    let owned = owned_child
        .as_mut()
        .and_then(|child| connection.owns_child(child).then_some(child));
    if mode == QuitMode::DetachIfActive {
        // Recheck at the shutdown endpoint too, where the engine can reject a
        // graceful request if new work started after this read.
        let active_count = || {
            backend_runtime(connection)
                .ok()
                .and_then(|status| status["active_count"].as_u64())
        };
        let count = active_count();
        if owned.is_some() && count == Some(0) {
            if request_shutdown(connection, "graceful").unwrap_or(false) {
                let _ = wait_for_shutdown(connection, owned, SHUTDOWN_TIMEOUT);
                return Ok(None);
            }
            return Ok(active_count());
        }
        return Ok(count);
    }

    // If it already disappeared, an earlier stop request may have succeeded.
    // Require a positive closed-port result to distinguish that from an
    // unresponsive service.
    if let Err(error) = request_shutdown(connection, "stop_all") {
        if wait_for_shutdown(connection, owned, Duration::from_millis(550))? {
            return Ok(None);
        }
        return Err(error);
    }
    if wait_for_shutdown(connection, owned, SHUTDOWN_TIMEOUT)? {
        return Ok(None);
    }
    Err("后台仍在等待任务安全停止。工作台已保留，可稍后再次尝试彻底退出。".into())
}

#[cfg(target_os = "windows")]
fn local_absolute_path(path: &Path) -> Result<PathBuf, String> {
    use std::path::Prefix;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetDriveTypeW(root_path_name: *const u16) -> u32;
    }

    let mut components = path.components();
    let drive = match components.next() {
        Some(Component::Prefix(prefix)) => match prefix.kind() {
            Prefix::Disk(drive) | Prefix::VerbatimDisk(drive) => drive,
            _ => return Err("只能在资源管理器中定位本地磁盘路径。".into()),
        },
        _ => return Err("请选择本地绝对路径。".into()),
    };
    if components.next() != Some(Component::RootDir) {
        return Err("请选择本地绝对路径。".into());
    }
    let mut ordinary_path = PathBuf::from(format!("{}:\\", char::from(drive)));
    let root: Vec<u16> = ordinary_path
        .as_os_str()
        .encode_wide()
        .chain(Some(0))
        .collect();
    // GetDriveTypeW reads a NUL-terminated drive root during the call.
    let drive_type = unsafe { GetDriveTypeW(root.as_ptr()) };
    if !matches!(drive_type, 2 | 3 | 5 | 6) {
        return Err("只能在资源管理器中定位本地磁盘路径。".into());
    }
    for component in components {
        if matches!(component, Component::Normal(name) if name.to_string_lossy().contains(':')) {
            return Err("请选择常规的本地文件或文件夹。".into());
        }
        ordinary_path.push(component);
    }
    Ok(ordinary_path)
}

#[cfg(not(target_os = "windows"))]
fn local_absolute_path(path: &Path) -> Result<PathBuf, String> {
    if !path.is_absolute() {
        return Err("请选择本地绝对路径。".into());
    }
    Ok(path.to_path_buf())
}

fn canonical_local_path(path: &Path) -> Result<PathBuf, String> {
    let path = local_absolute_path(path)?;
    let resolved = fs::canonicalize(path).map_err(|err| format!("无法定位本地路径：{err}"))?;
    local_absolute_path(&resolved)
}

fn file_extension(path: &Path) -> &str {
    path.extension()
        .and_then(|value| value.to_str())
        .unwrap_or("")
}

fn blocked_extension(extension: &str) -> bool {
    [
        "app",
        "appref-ms",
        "bat",
        "bin",
        "cmd",
        "com",
        "cpl",
        "dll",
        "exe",
        "hta",
        "inf",
        "jar",
        "jse",
        "lnk",
        "msc",
        "msi",
        "msp",
        "msix",
        "pif",
        "ps1",
        "psm1",
        "reg",
        "scf",
        "scr",
        "url",
        "vb",
        "vbe",
        "vbs",
        "ws",
        "wsc",
        "wsf",
        "wsh",
    ]
    .iter()
    .any(|blocked| extension.eq_ignore_ascii_case(blocked))
}

#[derive(Debug, PartialEq, Eq)]
enum ExplorerTarget<'a> {
    Directory(&'a Path),
    SelectFile(&'a Path),
}

fn explorer_target<'a>(
    original: &Path,
    resolved: &'a Path,
    metadata: &fs::Metadata,
) -> Result<ExplorerTarget<'a>, String> {
    if metadata.is_dir() {
        return Ok(ExplorerTarget::Directory(resolved));
    }
    if !metadata.is_file() {
        return Err("请选择本地文件或文件夹。".into());
    }
    let extensions = [file_extension(original), file_extension(resolved)];
    let rejected = "请选择数据文件或文件夹。可执行文件和 Windows 脚本无法通过此命令定位。";
    if extensions
        .iter()
        .any(|extension| blocked_extension(extension))
    {
        return Err(rejected.into());
    }
    let scripts = ["py", "pyw", "js", "sh", "pl", "rb"];
    if extensions.iter().any(|extension| {
        scripts
            .iter()
            .any(|script| extension.eq_ignore_ascii_case(script))
    }) {
        return resolved
            .parent()
            .map(ExplorerTarget::Directory)
            .ok_or_else(|| "无法找到文件所在目录。".into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o111 != 0 {
            return Err(rejected.into());
        }
    }
    Ok(ExplorerTarget::SelectFile(resolved))
}

fn open_local_path(path: &Path) -> Result<(), String> {
    let resolved = canonical_local_path(path)?;
    let metadata = fs::metadata(&resolved).map_err(|err| format!("无法读取本地路径：{err}"))?;
    let target = explorer_target(path, &resolved, &metadata)?;
    #[cfg(target_os = "windows")]
    let mut command = {
        let windows = std::env::var_os("WINDIR").ok_or("无法找到 Windows 资源管理器。")?;
        let mut command = Command::new(PathBuf::from(windows).join("explorer.exe"));
        match target {
            ExplorerTarget::SelectFile(file) => {
                let mut select = std::ffi::OsString::from("/select,\"");
                select.push(file);
                select.push("\"");
                command.raw_arg(select);
            }
            ExplorerTarget::Directory(directory) => {
                command.arg(directory);
            }
        }
        command
    };
    #[cfg(not(target_os = "windows"))]
    let mut command = {
        let mut command = Command::new(if cfg!(target_os = "macos") {
            "open"
        } else {
            "xdg-open"
        });
        let target = match target {
            ExplorerTarget::SelectFile(file) => file.parent().ok_or("无法找到文件所在目录。")?,
            ExplorerTarget::Directory(directory) => directory,
        };
        command.arg(target);
        command
    };
    command
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|err| format!("无法打开文件管理器：{err}"))?;
    Ok(())
}

fn valid_ticket_id(ticket_id: &str) -> bool {
    ticket_id.len() == 32
        && ticket_id
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn task_data_path(
    state_dir: &Path,
    task_id: &str,
    relative: Option<&Path>,
) -> Result<PathBuf, String> {
    if !valid_ticket_id(task_id) {
        return Err("任务编号无效。".into());
    }
    let state = canonical_local_path(state_dir).map_err(|_| "工作区数据目录无效。")?;
    let expected_root = state.join("tickets");
    let root = canonical_local_path(&expected_root).map_err(|_| "任务数据目录尚未创建。")?;
    if root != expected_root || !root.is_dir() {
        return Err("任务数据目录无效。".into());
    }
    let expected_task = root.join(task_id);
    let task = canonical_local_path(&expected_task).map_err(|_| "该任务的目录尚未创建。")?;
    if task != expected_task || !task.is_dir() {
        return Err("任务目录无效。".into());
    }
    let Some(relative) = relative else {
        return Ok(task);
    };
    if relative.as_os_str().is_empty()
        || relative
            .components()
            .any(|part| !matches!(part, Component::Normal(_)))
    {
        return Err("请选择任务目录内的相对路径。".into());
    }
    let target = canonical_local_path(&task.join(relative))?;
    if !target.starts_with(&task) {
        return Err("文件不在当前任务目录内。".into());
    }
    Ok(target)
}

#[cfg(target_os = "windows")]
fn apply_window_backdrop(window: &WebviewWindow, material: &str, dark: bool) -> &'static str {
    let _ = window_vibrancy::clear_mica(window);
    let _ = window_vibrancy::clear_acrylic(window);
    match material {
        "solid" => "solid",
        "acrylic" => {
            let tint = if dark {
                Some((10, 14, 19, 128))
            } else {
                Some((236, 241, 246, 175))
            };
            if window_vibrancy::apply_acrylic(window, tint).is_ok() {
                "acrylic"
            } else {
                "solid"
            }
        }
        _ => {
            if window_vibrancy::apply_mica(window, Some(dark)).is_ok() {
                "mica"
            } else {
                let tint = if dark {
                    Some((10, 14, 19, 140))
                } else {
                    Some((236, 241, 246, 180))
                };
                if window_vibrancy::apply_acrylic(window, tint).is_ok() {
                    "acrylic"
                } else {
                    "solid"
                }
            }
        }
    }
}

#[cfg(not(target_os = "windows"))]
fn apply_window_backdrop(_window: &WebviewWindow, _material: &str, _dark: bool) -> &'static str {
    "solid"
}

fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

#[derive(Deserialize)]
struct FileFilterSpec {
    #[cfg_attr(not(target_os = "windows"), allow(dead_code))]
    name: String,
    #[cfg_attr(not(target_os = "windows"), allow(dead_code))]
    extensions: Vec<String>,
}

async fn pick_local_path(
    window: WebviewWindow,
    folder: bool,
    title: Option<String>,
    filters: Vec<FileFilterSpec>,
    default_path: Option<String>,
) -> Result<Option<String>, String> {
    #[cfg(target_os = "windows")]
    return windows_native::pick(window, folder, title, filters, default_path).await;
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (window, folder, title, filters, default_path);
        Err("此平台没有可用的原生文件选择器。".into())
    }
}

#[tauri::command]
async fn desktop_pick_folder(
    window: WebviewWindow,
    title: Option<String>,
    default_path: Option<String>,
) -> Result<Option<String>, String> {
    pick_local_path(window, true, title, Vec::new(), default_path).await
}

#[tauri::command]
async fn desktop_pick_file(
    window: WebviewWindow,
    title: Option<String>,
    filters: Option<Vec<FileFilterSpec>>,
    default_path: Option<String>,
) -> Result<Option<String>, String> {
    pick_local_path(
        window,
        false,
        title,
        filters.unwrap_or_default(),
        default_path,
    )
    .await
}

#[tauri::command]
async fn desktop_notify(
    app: AppHandle,
    title: String,
    body: String,
    task_id: Option<String>,
    tone: Option<String>,
    tab: Option<String>,
    anchor: Option<String>,
) -> Result<(), String> {
    #[cfg(target_os = "windows")]
    return tauri::async_runtime::spawn_blocking(move || {
        let target = windows_native::ToastTarget::new(task_id, tab, anchor);
        windows_native::notify(&app, &title, &body, target, tone.as_deref())
    })
    .await
    .map_err(|err| err.to_string())?;
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (app, title, body, task_id, tone, tab, anchor);
        Err("当前平台不支持原生桌面通知。".into())
    }
}

fn is_allowed_navigation(url: &Url) -> bool {
    if !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
        || !matches!(url.path(), "/" | "/index.html")
    {
        return false;
    }
    if cfg!(any(target_os = "windows", target_os = "android")) {
        url.scheme() == "http" && url.host_str() == Some("tauri.localhost")
    } else {
        url.scheme() == "tauri" && url.host_str() == Some("localhost")
    }
}

fn publish_desktop_event(app: &AppHandle, action: DesktopAction) -> Result<(), String> {
    // Enqueue before emitting so an in-flight navigation can recover the event.
    let event = app
        .state::<DesktopRuntime>()
        .events
        .lock()
        .map_err(|err| err.to_string())?
        .push(action, Instant::now());
    app.emit_to("main", event.event, &event)
        .map_err(|err| err.to_string())
}

#[tauri::command]
fn desktop_events_ready(app: AppHandle) -> Result<Vec<DesktopEvent>, String> {
    Ok(app
        .state::<DesktopRuntime>()
        .events
        .lock()
        .map_err(|err| err.to_string())?
        .snapshot(Instant::now()))
}

#[tauri::command]
fn desktop_ack_event(app: AppHandle, id: String) -> Result<(), String> {
    app.state::<DesktopRuntime>()
        .events
        .lock()
        .map_err(|err| err.to_string())?
        .acknowledge(&id, Instant::now());
    Ok(())
}

#[tauri::command]
async fn desktop_bootstrap(app: AppHandle) -> BootstrapStatus {
    match tauri::async_runtime::spawn_blocking(move || {
        ensure_backend_running(&app.state::<DesktopRuntime>())
    })
    .await
    {
        Ok(Ok(status)) => status,
        Ok(Err(error)) => BootstrapStatus::failed(error),
        Err(err) => BootstrapStatus::failed(format!("工作台引导线程异常：{err}")),
    }
}

#[tauri::command]
async fn desktop_engine_diagnostics(app: AppHandle) -> Result<EngineDiagnostics, String> {
    tauri::async_runtime::spawn_blocking(move || engine_diagnostics(&app.state::<DesktopRuntime>()))
        .await
        .map_err(|err| err.to_string())?
}

#[tauri::command]
async fn desktop_restart_engine(
    app: AppHandle,
    force: Option<bool>,
) -> Result<BootstrapStatus, String> {
    tauri::async_runtime::spawn_blocking(move || {
        restart_engine(&app.state::<DesktopRuntime>(), force.unwrap_or(false))
    })
    .await
    .map_err(|err| err.to_string())?
}

#[tauri::command]
fn desktop_set_backdrop(window: WebviewWindow, material: String, dark: bool) -> String {
    apply_window_backdrop(&window, &material, dark).to_string()
}

fn data_directory(app: &AppHandle) -> Result<PathBuf, String> {
    let runtime = app.state::<DesktopRuntime>();
    let backend = runtime.backend.lock().map_err(|err| err.to_string())?;
    configured_state_dir(&backend).ok_or_else(|| "未找到工作台数据目录。".into())
}

fn configured_state_dir(backend: &BackendState) -> Option<PathBuf> {
    backend
        .state_dir
        .clone()
        .or_else(|| find_project_root().and_then(|root| resolve_state_dir(&root).ok()))
}

fn discover_if_unattached(backend: &mut BackendState) {
    if backend.connection.is_none() {
        if let Some(connection) = configured_state_dir(backend)
            .as_deref()
            .and_then(active_connection)
        {
            attach(backend, connection);
        }
    }
}

#[tauri::command]
async fn desktop_open_path(
    app: AppHandle,
    path: Option<PathBuf>,
    task_id: Option<String>,
) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || match (path, task_id) {
        (Some(path), None) => open_local_path(&path),
        (path, Some(task_id)) => {
            let target = task_data_path(&data_directory(&app)?, &task_id, path.as_deref())?;
            open_local_path(&target)
        }
        _ => Err("请选择一个文件、文件夹或任务。".into()),
    })
    .await
    .map_err(|err| err.to_string())?
}

fn quit_app(app: &AppHandle, mode: QuitMode) -> Result<(), String> {
    let runtime = app.state::<DesktopRuntime>();
    if runtime.quitting.swap(true, Ordering::SeqCst) {
        return Err("正在处理退出请求。".into());
    }
    match quit_backend(&runtime, mode) {
        Ok(count) => {
            #[cfg(target_os = "windows")]
            if let Some(count) = count.filter(|count| *count > 0) {
                let _ = windows_native::notify(
                    app,
                    "AscendFIRst 后台继续运行",
                    &format!("仍有 {count} 项研究任务在后台运行，重新打开桌面端可自动接管。"),
                    None,
                    None,
                );
            }
            #[cfg(not(target_os = "windows"))]
            let _ = count;
            app.exit(0);
            Ok(())
        }
        Err(error) => {
            runtime.quitting.store(false, Ordering::SeqCst);
            Err(error)
        }
    }
}

#[tauri::command]
async fn desktop_quit_app(app: AppHandle, mode: Option<QuitMode>) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || quit_app(&app, mode.unwrap_or_default()))
        .await
        .map_err(|err| err.to_string())?
}

fn request_stop_all_confirmation(app: &AppHandle) -> Result<(), String> {
    let runtime = app.state::<DesktopRuntime>();
    let mut backend = runtime.backend.lock().map_err(|err| err.to_string())?;
    discover_if_unattached(&mut backend);
    let BackendState {
        connection,
        owned_child,
        ..
    } = &mut *backend;
    let Some(connection) = connection else {
        return if owned_child
            .as_mut()
            .is_some_and(|child| !matches!(child.try_wait(), Ok(Some(_))))
        {
            Err("后台尚未就绪。".into())
        } else {
            app.exit(0);
            Ok(())
        };
    };
    let mut status = backend_runtime(connection)?;
    if status["active_count"].as_u64() == Some(0) {
        // The graceful endpoint checks for new tasks atomically before accepting.
        if request_shutdown(connection, "graceful")? {
            let owned = owned_child
                .as_mut()
                .and_then(|child| connection.owns_child(child).then_some(child));
            if wait_for_shutdown(connection, owned, SHUTDOWN_TIMEOUT)? {
                app.exit(0);
                return Ok(());
            }
            return Err("后台仍在有序退出，请稍后重试。".into());
        }
        status = backend_runtime(connection)?;
        if status["active_count"].as_u64() == Some(0) {
            return Err("后台正在处理请求，请稍后重试。".into());
        }
    }
    publish_desktop_event(app, DesktopAction::ConfirmStopAllQuit(status))
}

#[cfg(test)]
mod tests {
    use super::*;
    use window_state::{WindowState, WorkArea};

    struct EngineTestDir(PathBuf);

    impl EngineTestDir {
        fn new(name: &str) -> Self {
            let path = std::env::temp_dir().join(format!(
                "ascendfirst-{name}-{}-{}",
                std::process::id(),
                SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap()
                    .as_nanos(),
            ));
            fs::create_dir(&path).unwrap();
            Self(path)
        }
    }

    impl Drop for EngineTestDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn explicit_state_directory_takes_precedence_without_probing() {
        let root = EngineTestDir::new("state-explicit");
        let explicit = root.0.join("chosen");
        let fallback = Some(root.0.join("user-state"));
        assert_eq!(
            select_state_dir(&root.0, Some("chosen".into()), fallback.clone()).unwrap(),
            explicit
        );
        assert_eq!(
            select_state_dir(&root.0, Some(explicit.clone().into_os_string()), fallback).unwrap(),
            explicit
        );
        assert_eq!(fs::read_dir(&root.0).unwrap().count(), 0);
    }

    #[test]
    fn state_directory_probes_portable_writes_and_cleans_up() {
        let root = EngineTestDir::new("state-portable");
        let portable = root.0.join(".state");
        let fallback = Some(root.0.join("user-state"));
        assert_eq!(
            select_state_dir(&root.0, Some(OsString::new()), fallback.clone()).unwrap(),
            portable
        );
        assert_eq!(fs::read_dir(&root.0).unwrap().count(), 0);

        fs::create_dir(&portable).unwrap();
        assert_eq!(select_state_dir(&root.0, None, fallback).unwrap(), portable);
        assert_eq!(fs::read_dir(&portable).unwrap().count(), 0);
    }

    #[test]
    fn state_directory_uses_user_state_when_the_portable_location_is_unwritable() {
        let root = EngineTestDir::new("state-unwritable");
        let blocked = root.0.join(".state");
        fs::write(&blocked, "existing file").unwrap();
        let fallback = root.0.join("user-state");
        for unusable in [&root.0, &blocked] {
            assert_eq!(
                select_state_dir(unusable, None, Some(fallback.clone())).unwrap(),
                fallback
            );
        }
        assert_eq!(fs::read_to_string(blocked).unwrap(), "existing file");
        assert!(select_state_dir(&root.0, None, None).is_err());
    }

    #[test]
    fn per_user_state_directories_follow_platform_conventions() {
        let root = std::env::temp_dir();
        let home = root.join("home");
        let local_app_data = root.join("local-app-data");
        let xdg_state_home = root.join("xdg-state-home");
        let env = |name: &str| match name {
            "HOME" => Some(home.clone().into_os_string()),
            "LOCALAPPDATA" => Some(local_app_data.clone().into_os_string()),
            "XDG_STATE_HOME" => Some(xdg_state_home.clone().into_os_string()),
            _ => None,
        };
        assert_eq!(
            user_state_dir("windows", env),
            Some(local_app_data.join("AscendFIRst/state"))
        );
        assert_eq!(
            user_state_dir("macos", env),
            Some(home.join("Library/Application Support/AscendFIRst/state"))
        );
        assert_eq!(
            user_state_dir("linux", env),
            Some(xdg_state_home.join("ascendfirst"))
        );
        for invalid_xdg in ["", "relative"] {
            assert_eq!(
                user_state_dir("linux", |name| match name {
                    "XDG_STATE_HOME" => Some(invalid_xdg.into()),
                    _ => env(name),
                }),
                Some(home.join(".local/state/ascendfirst"))
            );
        }
    }

    #[test]
    fn explicit_then_python_314_precede_fallback_interpreters() {
        let dir = EngineTestDir::new("python");
        let app = dir.0.join("app");
        let project = dir.0.join("project");
        #[cfg(target_os = "windows")]
        let private = vec![
            app.join("runtime/python/python.exe"),
            project.join("runtime/python/python.exe"),
        ];
        #[cfg(not(target_os = "windows"))]
        let private = vec![
            app.join("runtime/python/bin/python3"),
            app.join("runtime/python/bin/python"),
            project.join("runtime/python/bin/python3"),
            project.join("runtime/python/bin/python"),
        ];
        for path in &private {
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, "").unwrap();
        }
        let explicit = PathBuf::from("explicit-python");
        let mut expected = vec![(explicit.clone(), String::new())];
        #[cfg(target_os = "windows")]
        expected.push((PathBuf::from("py"), "-3.14".into()));
        #[cfg(not(target_os = "windows"))]
        expected.push((PathBuf::from("python3.14"), String::new()));
        expected.extend(private.into_iter().map(|path| (path, String::new())));
        #[cfg(target_os = "windows")]
        expected.extend(
            ["-3.12", "-3.13", "-3.11", "-3.10"]
                .map(|version| (PathBuf::from("py"), version.into())),
        );
        expected.extend(["python", "python3"].map(|name| (PathBuf::from(name), String::new())));
        for (index, winner) in expected.iter().enumerate() {
            let mut attempted = Vec::new();
            let resolved = select_python(
                Some(&app),
                Some(&project),
                Some(explicit.clone().into_os_string()),
                |program, args| {
                    let candidate = (PathBuf::from(program), args.join(" "));
                    let resolve = &candidate == winner;
                    attempted.push(candidate);
                    resolve.then(|| winner.0.clone())
                },
            );
            assert_eq!(resolved.as_ref(), Some(&winner.0));
            assert_eq!(attempted, expected[..=index]);
        }
    }

    #[test]
    fn engine_log_rotates_only_above_limit_and_replaces_backup() {
        let dir = EngineTestDir::new("log-rotation");
        let path = engine_log_path(&dir.0);
        let backup = path.with_extension("log.1");
        assert_eq!(read_engine_log_tail(&path).unwrap(), "");
        drop(open_engine_log(&path).unwrap());
        fs::OpenOptions::new()
            .write(true)
            .open(&path)
            .unwrap()
            .set_len(ENGINE_LOG_ROTATION_BYTES)
            .unwrap();
        assert_eq!(
            open_engine_log(&path).unwrap().metadata().unwrap().len(),
            ENGINE_LOG_ROTATION_BYTES
        );
        assert!(!backup.exists());
        open_engine_log(&path).unwrap().write_all(b"x").unwrap();
        fs::write(&backup, "previous").unwrap();
        open_engine_log(&path)
            .unwrap()
            .write_all("新启动\n".as_bytes())
            .unwrap();
        assert_eq!(
            fs::metadata(backup).unwrap().len(),
            ENGINE_LOG_ROTATION_BYTES + 1
        );
        assert_eq!(read_engine_log_tail(&path).unwrap(), "新启动\n");
    }

    #[test]
    fn engine_log_tail_bounds_lines_bytes_and_damaged_utf8() {
        let dir = EngineTestDir::new("log-tail");
        let path = dir.0.join(ENGINE_LOG_NAME);
        let lines = (0..100)
            .map(|n| format!("引擎日志 {n}\r\n"))
            .collect::<String>();
        fs::write(&path, lines).unwrap();
        let tail = read_engine_log_tail(&path).unwrap();
        assert_eq!(tail.lines().count(), ENGINE_LOG_TAIL_LINES);
        assert!(tail.starts_with("引擎日志 20\r\n"));
        assert!(tail.ends_with("引擎日志 99\r\n"));

        let mut bytes = "中文界".repeat(ENGINE_LOG_TAIL_BYTES / 3).into_bytes();
        bytes.extend_from_slice(b"\xff end");
        fs::write(&path, &bytes).unwrap();
        let tail = read_engine_log_tail(&path).unwrap();
        assert!(tail.len() <= ENGINE_LOG_TAIL_BYTES);
        assert!(tail.ends_with("\u{fffd} end"));
    }

    #[test]
    fn navigation_is_limited_to_the_vue_entry_point() {
        let origin = if cfg!(any(target_os = "windows", target_os = "android")) {
            "http://tauri.localhost"
        } else {
            "tauri://localhost"
        };
        for path in [
            "/",
            "/index.html",
            "/index.html#task=0123456789abcdef0123456789abcdef",
        ] {
            assert!(is_allowed_navigation(
                &Url::parse(&format!("{origin}{path}")).unwrap()
            ));
        }
        for path in [
            "/eve",
            "/eve/",
            "/eve/index.html",
            "/eve/index.html#task=0123456789abcdef0123456789abcdef",
            "/eve/index.html/",
            "/app.js",
            "/other/index.html",
            "/eve/%69ndex.html",
        ] {
            assert!(!is_allowed_navigation(
                &Url::parse(&format!("{origin}{path}")).unwrap()
            ));
        }
        for rejected in [
            "http://127.0.0.1:8765/eve/",
            "http://tauri.localhost:8765/index.html",
            "http://tauri.localhost.example.test/index.html",
            "http://username@tauri.localhost/index.html",
            "https://tauri.localhost/index.html",
            "tauri://elsewhere/eve/index.html",
            "file:///C:/Windows/index.html",
        ] {
            assert!(!is_allowed_navigation(&Url::parse(rejected).unwrap()));
        }
    }

    #[test]
    fn task_data_is_confined_to_the_ticket_uuid_directory() {
        let dir = EngineTestDir::new("ticket-data");
        let id = "0123456789abcdef0123456789abcdef";
        let sibling_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        fs::create_dir_all(dir.0.join("tasks").join(id)).unwrap();
        assert!(task_data_path(&dir.0, id, None).is_err());
        let root = dir.0.join("tickets");
        let ticket = root.join(id);
        fs::create_dir_all(ticket.join("runs")).unwrap();
        let artifact = ticket.join("runs").join("evidence.json");
        fs::write(&artifact, "{}").unwrap();
        assert_eq!(task_data_path(&dir.0, id, None).unwrap(), canonical_local_path(&ticket).unwrap());
        assert_eq!(
            task_data_path(&dir.0, id, Some(Path::new("runs/evidence.json"))).unwrap(),
            canonical_local_path(&artifact).unwrap()
        );
        for invalid in ["", "T-0123456789abcdef", "0123456789ABCDEF0123456789abcdef", ".."] {
            assert!(task_data_path(&dir.0, invalid, None).is_err());
        }
        assert!(task_data_path(&dir.0, id, Some(&artifact)).is_err());
        assert!(task_data_path(&dir.0, id, Some(Path::new("../other"))).is_err());

        let alias = root.join(sibling_id);
        let escape = ticket.join("escape");
        let external = dir.0.join("other");
        fs::create_dir(&external).unwrap();
        let links = [(&alias, &ticket), (&escape, &external)];
        #[cfg(unix)]
        for (link, target) in links {
            std::os::unix::fs::symlink(target, link).unwrap();
        }
        #[cfg(target_os = "windows")]
        for (link, target) in links {
            let output = Command::new("cmd")
                .args(["/d", "/c", "mklink", "/J"])
                .arg(link)
                .arg(target)
                .output()
                .unwrap();
            assert!(output.status.success(), "{:?}", output);
        }
        #[cfg(any(unix, target_os = "windows"))]
        {
            assert!(task_data_path(&dir.0, sibling_id, None).is_err());
            assert!(task_data_path(&dir.0, id, Some(Path::new("escape"))).is_err());
        }
        #[cfg(target_os = "windows")]
        for (link, _) in links {
            fs::remove_dir(link).unwrap();
        }
    }

    #[test]
    fn workspace_token_cannot_inject_headers() {
        assert!(valid_token("ABC-234_xyz"));
        for rejected in ["", "with space", "token\r\nHost: different", "令牌"] {
            assert!(!valid_token(rejected));
        }
    }

    fn sample_geometry() -> WindowState {
        WindowState {
            x: -700,
            y: 800,
            width: 1440,
            height: 900,
            maximized: true,
        }
    }

    #[test]
    fn window_state_json_checks_bounds_and_replaces_existing_state() {
        let state = sample_geometry();
        assert!(state.valid());
        assert!(!WindowState {
            width: 959,
            ..state
        }
        .valid());
        assert!(!WindowState {
            height: 619,
            ..state
        }
        .valid());
        assert!(!WindowState {
            width: 16_385,
            ..state
        }
        .valid());
        assert!(!WindowState {
            height: u32::MAX,
            ..state
        }
        .valid());

        let dir =
            std::env::temp_dir().join(format!("ascendfirst-window-state-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let path = dir.join("window-state.json");
        let outcomes = (|| -> std::io::Result<_> {
            fs::write(&path, b"{ damaged JSON")?;
            let damaged = WindowState::read(&path);
            window_state::save(&path, state)?;
            let first = WindowState::read(&path);
            window_state::save(
                &path,
                WindowState {
                    width: 1000,
                    ..state
                },
            )?;
            let replacement = WindowState::read(&path);
            window_state::save(
                &path,
                WindowState {
                    height: 619,
                    ..state
                },
            )?;
            Ok((
                damaged,
                first,
                replacement,
                WindowState::read(&path),
                fs::read_dir(&dir)?.count(),
            ))
        })();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(
            outcomes.unwrap(),
            (
                None,
                Some(state),
                Some(WindowState {
                    width: 1000,
                    ..state
                }),
                None,
                1
            )
        );
    }

    #[test]
    fn window_geometry_clips_to_work_area_and_centers_after_unplug() {
        let state = sample_geometry();
        let external = WorkArea {
            x: -1920,
            y: 80,
            width: 1920,
            height: 1000,
            scale: 1.0,
        };
        let primary = WorkArea {
            x: 0,
            y: 40,
            width: 1280,
            height: 720,
            scale: 1.25,
        };
        assert_eq!(
            state.fit(&[external, primary], primary),
            WindowState {
                x: -1440,
                y: 180,
                ..state
            }
        );
        assert_eq!(
            state.fit(&[primary], primary),
            WindowState {
                x: 0,
                y: 40,
                width: 1280,
                height: 720,
                ..state
            }
        );
        let smaller = WindowState {
            width: 960,
            height: 620,
            ..state
        };
        let normal = WorkArea {
            scale: 1.0,
            ..primary
        };
        assert_eq!(
            smaller.fit(&[normal], normal),
            WindowState {
                x: 160,
                y: 90,
                ..smaller
            }
        );
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn toast_xml_escapes_markup_and_replaces_invalid_xml_characters() {
        let xml = windows_native::toast_xml(
            r#"</text><action arguments="'&'"/>"#,
            "控制\u{0}\t🚀",
            Some(r#""/><inject/>"#),
        );
        assert!(
            xml.contains("&lt;/text&gt;&lt;action arguments=&quot;&apos;&amp;&apos;&quot;/&gt;")
        );
        assert!(xml.contains("控制\u{FFFD}\t🚀"));
        assert!(!xml.contains("<action"));
        assert!(!xml.contains("<inject"));
    }

    #[test]
    fn explorer_selects_data_files_and_only_opens_script_parent() {
        let metadata = fs::metadata(file!()).unwrap();
        let normal = Path::new("operator/kernel.asc");
        assert_eq!(
            explorer_target(normal, normal, &metadata),
            Ok(ExplorerTarget::SelectFile(normal))
        );
        for script in ["helper.py", "render.JS", "run.sh", "helper.rb"] {
            let file = Path::new("operator").join(script);
            assert_eq!(
                explorer_target(&file, &file, &metadata),
                Ok(ExplorerTarget::Directory(Path::new("operator")))
            );
        }
        for rejected in [
            "tool.EXE",
            "run.bat",
            "run.cmd",
            "install.msi",
            "shortcut.lnk",
            "run.vbs",
            "run.ps1",
        ] {
            let file = Path::new(rejected);
            assert!(explorer_target(&file, &file, &metadata).is_err());
            assert!(explorer_target(normal, &file, &metadata).is_err());
        }
    }
}

fn tray_action(app: &AppHandle, action: fn(&AppHandle) -> Result<(), String>) {
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if let Err(error) = action(&app) {
            show_main_window(&app);
            let _ = app.emit_to("main", "desktop://error", error);
        }
    });
}

fn setup_tray(app: &AppHandle) -> tauri::Result<()> {
    let show = MenuItem::with_id(app, "show", "显示工作台", true, None::<&str>)?;
    let new_task = MenuItem::with_id(app, "new-task", "新建任务", true, None::<&str>)?;
    let open_data = MenuItem::with_id(app, "open-data", "打开数据目录", true, None::<&str>)?;
    let diagnostics = MenuItem::with_id(
        app,
        "engine-diagnostics",
        "引擎状态与日志…",
        true,
        None::<&str>,
    )?;
    let separator = PredefinedMenuItem::separator(app)?;
    let quit = MenuItem::with_id(
        app,
        "quit",
        "退出界面（后台任务继续运行）",
        true,
        None::<&str>,
    )?;
    let stop_all = MenuItem::with_id(
        app,
        "stop-all",
        "停止所有任务并彻底退出",
        true,
        None::<&str>,
    )?;
    let menu = Menu::with_items(
        app,
        &[
            &show,
            &new_task,
            &open_data,
            &diagnostics,
            &separator,
            &quit,
            &stop_all,
        ],
    )?;

    let mut builder = TrayIconBuilder::with_id("ascendfirst-tray")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .tooltip("AscendFIRst 任务工作台")
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => show_main_window(app),
            "new-task" => {
                show_main_window(app);
                let _ = publish_desktop_event(app, DesktopAction::OpenNewTask);
            }
            "open-data" => tray_action(app, |app| open_local_path(&data_directory(app)?)),
            "engine-diagnostics" => {
                show_main_window(app);
                let _ = publish_desktop_event(app, DesktopAction::OpenEngineDiagnostics);
            }
            "quit" => tray_action(app, |app| quit_app(app, QuitMode::DetachIfActive)),
            "stop-all" => {
                show_main_window(app);
                tray_action(app, request_stop_all_confirmation);
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

fn emit_drag_event(app: &AppHandle, event: &DragDropEvent) {
    let is_directory = |paths: &[PathBuf]| match paths {
        [path] => local_absolute_path(path).is_ok_and(|local| local.is_dir()),
        _ => false,
    };
    let hide_overlay = || {
        let _ = app.emit_to(
            "main",
            "desktop://drag-hover",
            json!({"active": false, "paths": []}),
        );
    };
    match event {
        DragDropEvent::Enter { paths, .. } => {
            let _ = app.emit_to(
                "main",
                "desktop://drag-hover",
                json!({"active": true, "paths": paths, "is_directory": is_directory(paths)}),
            );
        }
        DragDropEvent::Leave => hide_overlay(),
        DragDropEvent::Drop { paths, .. } => {
            hide_overlay();
            let _ = app.emit_to(
                "main",
                "desktop://drag-drop",
                json!({"paths": paths, "is_directory": is_directory(paths)}),
            );
        }
        _ => {}
    }
}

pub fn run() {
    let state_dir = find_project_root()
        .and_then(|root| fs::canonicalize(root).ok())
        .and_then(|root| resolve_state_dir(&root).ok());
    #[cfg(target_os = "windows")]
    let mut single_instance = {
        let scope = state_dir.as_deref().unwrap_or_else(|| Path::new(""));
        let Some(instance) = windows_native::acquire_single_instance(scope)
            .expect("failed to acquire desktop instance lock")
        else {
            return;
        };
        windows_native::register_toast_app();
        instance
    };
    let app = tauri::Builder::default()
        .invoke_system(INVOKE_SCRIPT)
        .manage(DesktopRuntime {
            backend: Mutex::new(BackendState {
                state_dir: state_dir.clone(),
                ..Default::default()
            }),
            ..Default::default()
        })
        .invoke_handler(tauri::generate_handler![
            desktop_bootstrap,
            desktop_engine_diagnostics,
            desktop_restart_engine,
            desktop_open_path,
            desktop_quit_app,
            desktop_set_backdrop,
            desktop_pick_folder,
            desktop_pick_file,
            desktop_notify,
            desktop_events_ready,
            desktop_ack_event,
        ])
        .setup(move |app| {
            #[cfg(target_os = "windows")]
            {
                if let Ok(service) = windows_native::ToastService::start() {
                    app.manage(service);
                }
            }
            setup_tray(app.handle())?;
            let path = state_dir.as_deref().map(window_state::state_path);
            let geometry = window_state::initial_geometry(
                path.as_deref().and_then(window_state::WindowState::read),
                &app.available_monitors().unwrap_or_default(),
                app.primary_monitor().ok().flatten().as_ref(),
            );
            let window =
                WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                    .title("AscendFIRst 任务工作台")
                    .inner_size(1440.0, 900.0)
                    .min_inner_size(
                        f64::from(window_state::MIN_WIDTH),
                        f64::from(window_state::MIN_HEIGHT),
                    )
                    .center()
                    .decorations(false)
                    .transparent(true)
                    .shadow(true)
                    .visible(false)
                    .use_https_scheme(false)
                    .on_navigation(is_allowed_navigation)
                    .on_new_window(|_, _| NewWindowResponse::Deny)
                    .build()?;
            if let Some(state) = geometry {
                state.apply(&window);
                if state.maximized {
                    let _ = window.maximize();
                }
            }
            if let Some(memory) =
                path.and_then(|path| window_state::WindowMemory::new(path, geometry).ok())
            {
                app.manage(memory);
            }
            apply_window_backdrop(&window, "mica", true);
            let _ = window.show();
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() != "main" {
                return;
            }
            match event {
                WindowEvent::CloseRequested { api, .. } => {
                    api.prevent_close();
                    let _ = window.hide();
                }
                WindowEvent::Moved(_) | WindowEvent::Resized(_) => {
                    if let Some(memory) = window.try_state::<window_state::WindowMemory>() {
                        let _ = memory.record(window);
                    }
                }
                WindowEvent::DragDrop(event) => emit_drag_event(window.app_handle(), event),
                _ => {}
            }
        })
        .build(tauri::generate_context!())
        .expect("failed to create AscendFIRst desktop application");
    #[cfg(target_os = "windows")]
    single_instance
        .start_listener(app.handle().clone())
        .expect("failed to start desktop instance listener");
    #[cfg(target_os = "windows")]
    let mut single_instance = Some(single_instance);
    app.run(move |app, event| {
        if matches!(event, RunEvent::Exit) {
            if let Some(memory) = app.try_state::<window_state::WindowMemory>() {
                memory.flush();
            }
            #[cfg(target_os = "windows")]
            drop(single_instance.take());
        }
    });
}
