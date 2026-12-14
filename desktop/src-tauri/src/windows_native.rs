use std::collections::VecDeque;
use std::ffi::{OsStr, OsString};
use std::io;
use std::os::windows::ffi::{OsStrExt, OsStringExt};
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::thread;
use std::time::Duration;
use tauri::{AppHandle, Manager, WebviewWindow};
use windows::core::{w, HSTRING, PCWSTR};
use windows::Data::Xml::Dom::XmlDocument;
use windows::Foundation::TypedEventHandler;
use windows::Win32::Foundation::{
    GetLastError, SetLastError, ERROR_ALREADY_EXISTS, ERROR_CANCELLED, ERROR_INVALID_PARAMETER,
    ERROR_SUCCESS, HANDLE, HWND, WAIT_OBJECT_0, WAIT_TIMEOUT,
};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_INPROC_SERVER,
    COINIT_APARTMENTTHREADED, COINIT_DISABLE_OLE1DDE,
};
use windows::Win32::System::Registry::{RegSetKeyValueW, HKEY_CURRENT_USER, REG_SZ};
use windows::Win32::System::Threading::{
    CreateEventW, CreateMutexW, OpenEventW, OpenProcess, SetEvent, WaitForMultipleObjects,
    WaitForSingleObject, EVENT_MODIFY_STATE, INFINITE, PROCESS_SYNCHRONIZE,
};
use windows::Win32::System::WinRT::{RoInitialize, RoUninitialize, RO_INIT_MULTITHREADED};
use windows::Win32::UI::Shell::Common::COMDLG_FILTERSPEC;
use windows::Win32::UI::Shell::{
    FileOpenDialog, IFileOpenDialog, IShellItem, SHCreateItemFromParsingName,
    SetCurrentProcessExplicitAppUserModelID, FOS_FILEMUSTEXIST, FOS_FORCEFILESYSTEM,
    FOS_NOCHANGEDIR, FOS_PATHMUSTEXIST, FOS_PICKFOLDERS, SIGDN_FILESYSPATH,
};
use windows::UI::Notifications::{ToastNotification, ToastNotificationManager};

use super::{canonical_local_path, show_main_window, valid_ticket_id, valid_token, FileFilterSpec};

const APP_ID: &str = "org.ascendfirst.workbench";

fn wide(text: &OsStr) -> Vec<u16> {
    text.encode_wide().chain(Some(0)).collect()
}

fn scope_hash(scope: &Path) -> io::Result<u64> {
    let key = if scope.as_os_str().is_empty() {
        "AscendFIRst.Desktop".into()
    } else {
        normalized_scope(scope)?
    };
    Ok(key.bytes().fold(0xcbf29ce484222325, |hash, byte| {
        (hash ^ u64::from(byte)).wrapping_mul(0x100000001b3)
    }))
}

fn normalized_scope(scope: &Path) -> io::Result<String> {
    let absolute = std::path::absolute(scope)?;
    // The state directory may be created after the first desktop has acquired the mutex.
    // Resolve existing parents so a junction or other alias also works before creation.
    let resolved = absolute
        .ancestors()
        .find_map(|ancestor| {
            let canonical = ancestor.canonicalize().ok()?;
            Some(canonical.join(absolute.strip_prefix(ancestor).ok()?))
        })
        .unwrap_or(absolute);
    let path = resolved.to_string_lossy().replace('/', "\\").to_lowercase();
    let ordinary = if let Some(unc) = path.strip_prefix(r"\\?\unc\") {
        format!(r"\\{unc}")
    } else {
        path.strip_prefix(r"\\?\").unwrap_or(&path).to_owned()
    };
    Ok(ordinary.trim_end_matches('\\').to_owned())
}

fn create_event(name: PCWSTR, manual_reset: bool) -> io::Result<OwnedHandle> {
    // SAFETY: CreateEventW returns a newly owned, valid handle on success.
    unsafe {
        let handle = CreateEventW(None, manual_reset, false, name)?;
        Ok(OwnedHandle::from_raw_handle(handle.0))
    }
}

pub(super) struct SingleInstance {
    // Keep the named mutex alive for the lifetime of the primary desktop.
    _mutex: OwnedHandle,
    wake: OwnedHandle,
    stop: OwnedHandle,
    listener: Option<thread::JoinHandle<()>>,
}

pub(super) fn acquire_single_instance(scope: &Path) -> io::Result<Option<SingleInstance>> {
    let hash = scope_hash(scope)?;
    let mutex_name = wide(OsStr::new(&format!(
        r"Local\AscendFIRst.Desktop.Mutex.{hash:016x}"
    )));
    let wake_name_buffer = wide(OsStr::new(&format!(
        r"Local\AscendFIRst.Desktop.Wake.{hash:016x}"
    )));
    let wake_name = PCWSTR(wake_name_buffer.as_ptr());
    // Publish Wake before the mutex so a second launcher can signal during primary startup.
    let wake = create_event(wake_name, false)?;
    let (mutex, already_exists) = unsafe {
        SetLastError(ERROR_SUCCESS);
        let handle = CreateMutexW(None, false, PCWSTR(mutex_name.as_ptr()))?;
        let already_exists = GetLastError() == ERROR_ALREADY_EXISTS;
        (OwnedHandle::from_raw_handle(handle.0), already_exists)
    };
    if already_exists {
        unsafe {
            let handle = OpenEventW(EVENT_MODIFY_STATE, false, wake_name)?;
            let event = OwnedHandle::from_raw_handle(handle.0);
            SetEvent(HANDLE(event.as_raw_handle()))?;
        }
        return Ok(None);
    }
    Ok(Some(SingleInstance {
        _mutex: mutex,
        wake,
        stop: create_event(PCWSTR::null(), true)?,
        listener: None,
    }))
}

impl SingleInstance {
    pub(super) fn start_listener(&mut self, app: AppHandle) -> io::Result<()> {
        if self.listener.is_some() {
            return Ok(());
        }
        let stop = self.stop.try_clone()?;
        let wake = self.wake.try_clone()?;
        self.listener = Some(
            thread::Builder::new()
                .name("desktop-instance-wake".into())
                .spawn(move || {
                    // Win32 chooses the first signalled handle, so shutdown takes priority.
                    let handles = [HANDLE(stop.as_raw_handle()), HANDLE(wake.as_raw_handle())];
                    while unsafe { WaitForMultipleObjects(&handles, false, INFINITE) }.0
                        == WAIT_OBJECT_0.0 + 1
                    {
                        let activation_app = app.clone();
                        if app
                            .run_on_main_thread(move || show_main_window(&activation_app))
                            .is_err()
                        {
                            break;
                        }
                    }
                })?,
        );
        Ok(())
    }
}

impl Drop for SingleInstance {
    fn drop(&mut self) {
        if let Some(listener) = self.listener.take() {
            let _ = unsafe { SetEvent(HANDLE(self.stop.as_raw_handle())) };
            let _ = listener.join();
        }
    }
}

pub(super) struct EngineProcess(OwnedHandle);

pub(super) fn open_engine_process(pid: u32) -> io::Result<Option<EngineProcess>> {
    match unsafe { OpenProcess(PROCESS_SYNCHRONIZE, false, pid) } {
        Ok(handle) => Ok(Some(EngineProcess(unsafe {
            OwnedHandle::from_raw_handle(handle.0)
        }))),
        Err(err) if err.code() == ERROR_INVALID_PARAMETER.to_hresult() => Ok(None),
        Err(err) => Err(err.into()),
    }
}

impl EngineProcess {
    pub(super) fn wait(&self, timeout: Duration) -> io::Result<bool> {
        let milliseconds = timeout
            .as_nanos()
            .div_ceil(1_000_000)
            .min(u128::from(INFINITE - 1));
        match unsafe { WaitForSingleObject(HANDLE(self.0.as_raw_handle()), milliseconds as u32) } {
            WAIT_OBJECT_0 => Ok(true),
            WAIT_TIMEOUT => Ok(false),
            _ => Err(io::Error::last_os_error()),
        }
    }
}

fn filter_pattern(extension: &str) -> Result<String, String> {
    if extension == "*" || extension == "*.*" {
        return Ok("*.*".into());
    }
    let extension = extension
        .strip_prefix("*.")
        .or_else(|| extension.strip_prefix('.'))
        .unwrap_or(extension);
    if extension.is_empty()
        || !extension
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
    {
        return Err("文件筛选扩展名无效。".into());
    }
    Ok(format!("*.{extension}"))
}

struct FileDialogApartment;

impl Drop for FileDialogApartment {
    fn drop(&mut self) {
        unsafe { CoUninitialize() };
    }
}

fn file_dialog(
    owner: usize,
    folder: bool,
    title: Option<String>,
    filters: Vec<FileFilterSpec>,
    default_path: Option<String>,
) -> Result<Option<String>, String> {
    // The owner is the main window, which stays alive when hidden to the tray.
    // All dialog COM objects are created and dropped on this dedicated STA.
    unsafe {
        CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)
            .ok()
            .map_err(|err| err.to_string())?;
    }
    let _apartment = FileDialogApartment;

    let filter_strings = filters
        .iter()
        .map(|filter| {
            let patterns = filter
                .extensions
                .iter()
                .map(|ext| filter_pattern(ext))
                .collect::<Result<Vec<_>, _>>()?;
            if patterns.is_empty() || filter.name.contains('\0') {
                return Err("文件筛选器无效。".into());
            }
            Ok((
                wide(filter.name.as_ref()),
                wide(OsStr::new(&patterns.join(";"))),
            ))
        })
        .collect::<Result<Vec<_>, String>>()?;
    let filter_specs: Vec<_> = filter_strings
        .iter()
        .map(|(name, pattern)| COMDLG_FILTERSPEC {
            pszName: PCWSTR(name.as_ptr()),
            pszSpec: PCWSTR(pattern.as_ptr()),
        })
        .collect();

    let result = unsafe {
        (|| -> windows::core::Result<Option<OsString>> {
            let dialog: IFileOpenDialog =
                CoCreateInstance(&FileOpenDialog, None, CLSCTX_INPROC_SERVER)?;
            let options =
                dialog.GetOptions()? | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_NOCHANGEDIR;
            dialog.SetOptions(
                options
                    | if folder {
                        FOS_PICKFOLDERS
                    } else {
                        FOS_FILEMUSTEXIST
                    },
            )?;
            if !filter_specs.is_empty() {
                dialog.SetFileTypes(&filter_specs)?;
            }
            if let Some(title) = title {
                dialog.SetTitle(PCWSTR(wide(title.as_ref()).as_ptr()))?;
            }
            if let Some(path) =
                default_path.and_then(|path| canonical_local_path(Path::new(&path)).ok())
            {
                let directory = if path.is_dir() {
                    Some(path.as_path())
                } else {
                    path.parent()
                };
                if let Some(directory) = directory {
                    if let Ok(item) = SHCreateItemFromParsingName::<_, _, IShellItem>(
                        PCWSTR(wide(directory.as_os_str()).as_ptr()),
                        None,
                    ) {
                        let _ = dialog.SetFolder(&item);
                        if !folder && path.is_file() {
                            if let Some(name) = path.file_name() {
                                let _ = dialog.SetFileName(PCWSTR(wide(name).as_ptr()));
                            }
                        }
                    }
                }
            }
            if let Err(error) = dialog.Show(Some(HWND(owner as *mut _))) {
                return if error.code() == ERROR_CANCELLED.to_hresult() {
                    Ok(None)
                } else {
                    Err(error)
                };
            }
            let path = dialog.GetResult()?.GetDisplayName(SIGDN_FILESYSPATH)?;
            let result = OsString::from_wide(path.as_wide());
            CoTaskMemFree(Some(path.as_ptr().cast()));
            Ok(Some(result))
        })()
    }
    .map_err(|err| format!("无法打开文件选择器：{err}"))?;
    result
        .map(|path| {
            canonical_local_path(Path::new(&path))?
                .into_os_string()
                .into_string()
                .map_err(|_| "所选路径含有无法读取的字符。".into())
        })
        .transpose()
}

pub(super) async fn pick(
    window: WebviewWindow,
    folder: bool,
    title: Option<String>,
    filters: Vec<FileFilterSpec>,
    default_path: Option<String>,
) -> Result<Option<String>, String> {
    static OPEN: AtomicBool = AtomicBool::new(false);
    struct ResetOnDrop;
    impl Drop for ResetOnDrop {
        fn drop(&mut self) {
            OPEN.store(false, Ordering::Release);
        }
    }
    let owner = window.hwnd().map_err(|err| err.to_string())?.0 as usize;
    if OPEN.swap(true, Ordering::AcqRel) {
        return Err("请先完成已有的文件选择。".into());
    }
    let reset = ResetOnDrop;
    tauri::async_runtime::spawn_blocking(move || {
        let _reset = reset;
        thread::Builder::new()
            .name("file-dialog-sta".into())
            .spawn(move || file_dialog(owner, folder, title, filters, default_path))
            .map_err(|err| format!("无法启动文件选择线程：{err}"))?
            .join()
            .map_err(|_| "文件选择线程异常退出。".to_string())?
    })
    .await
    .map_err(|err| err.to_string())?
}

pub(super) fn register_toast_app() {
    let app_id = wide(OsStr::new(APP_ID));
    let display_name = w!("AscendFIRst 任务工作台");
    unsafe {
        let _ = SetCurrentProcessExplicitAppUserModelID(PCWSTR(app_id.as_ptr()));
        let _ = RegSetKeyValueW(
            HKEY_CURRENT_USER,
            w!(r"Software\Classes\AppUserModelId\org.ascendfirst.workbench"),
            w!("DisplayName"),
            REG_SZ.0,
            Some(display_name.as_ptr().cast()),
            ((display_name.len() + 1) * size_of::<u16>()) as u32,
        );
    }
}

fn xml_escape(text: &str) -> String {
    let mut escaped = String::new();
    for ch in text.chars() {
        match ch {
            '&' => escaped.push_str("&amp;"),
            '<' => escaped.push_str("&lt;"),
            '>' => escaped.push_str("&gt;"),
            '"' => escaped.push_str("&quot;"),
            '\'' => escaped.push_str("&apos;"),
            '\t'
            | '\n'
            | '\r'
            | '\u{0020}'..='\u{D7FF}'
            | '\u{E000}'..='\u{FFFD}'
            | '\u{10000}'..='\u{10FFFF}' => escaped.push(ch),
            _ => escaped.push('\u{FFFD}'),
        }
    }
    escaped
}

pub(super) fn toast_xml(title: &str, body: &str, tone: Option<&str>) -> String {
    let audio = if matches!(tone, Some("warn" | "error")) {
        r#"<audio src="ms-winsoundevent:Notification.IM"/>"#
    } else {
        ""
    };
    format!(
        r#"<toast><visual><binding template="ToastGeneric"><text>{}</text><text>{}</text></binding></visual>{audio}</toast>"#,
        xml_escape(title),
        xml_escape(body),
    )
}

#[derive(Clone, serde::Serialize)]
pub(super) struct ToastTarget {
    task_id: String,
    tab: Option<String>,
    anchor: Option<String>,
}

impl ToastTarget {
    pub(super) fn new(
        task_id: Option<String>,
        tab: Option<String>,
        anchor: Option<String>,
    ) -> Option<Self> {
        let task_id = task_id.filter(|id| valid_ticket_id(id))?;
        Some(Self {
            task_id,
            tab: tab.filter(|value| value.len() <= 32 && valid_token(value)),
            anchor: anchor.filter(|value| {
                !value.is_empty()
                    && value.len() <= 160
                    && value.bytes().all(|byte| {
                        byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-' | b':' | b'.')
                    })
            }),
        })
    }
}

struct ToastRequest {
    app: AppHandle,
    xml: String,
    target: Option<ToastTarget>,
    result: mpsc::SyncSender<Result<(), String>>,
}

struct ActiveToast {
    notification: ToastNotification,
    activation: i64,
}

impl Drop for ActiveToast {
    fn drop(&mut self) {
        let _ = self.notification.RemoveActivated(self.activation);
    }
}

fn show_toast(
    app: AppHandle,
    xml: &str,
    target: Option<ToastTarget>,
) -> windows::core::Result<ActiveToast> {
    let document = XmlDocument::new()?;
    document.LoadXml(&HSTRING::from(xml))?;
    let notification = ToastNotification::CreateToastNotification(&document)?;
    let activation = notification.Activated(&TypedEventHandler::new(move |_, _| {
        let (app, target) = (app.clone(), target.clone());
        let activation_app = app.clone();
        let _ = app.run_on_main_thread(move || {
            show_main_window(&activation_app);
            if let Some(target) = target {
                let _ = super::publish_desktop_event(
                    &activation_app,
                    super::DesktopAction::FocusTask(serde_json::json!(target)),
                );
            }
        });
        Ok(())
    }))?;
    let toast = ActiveToast {
        notification,
        activation,
    };
    ToastNotificationManager::CreateToastNotifierWithId(&HSTRING::from(APP_ID))?
        .Show(&toast.notification)?;
    Ok(toast)
}

pub(super) struct ToastService(mpsc::Sender<ToastRequest>);

impl ToastService {
    pub(super) fn start() -> std::io::Result<Self> {
        let (sender, requests) = mpsc::channel::<ToastRequest>();
        thread::Builder::new()
            .name("windows-toasts".into())
            .spawn(move || {
                let initialized = unsafe { RoInitialize(RO_INIT_MULTITHREADED) };
                // Keep the projected notification and its callback alive after Show returns.
                let mut active = VecDeque::new();
                for request in requests {
                    let result = match &initialized {
                        Ok(()) => show_toast(request.app, &request.xml, request.target),
                        Err(err) => Err(err.clone()),
                    };
                    let result = result.map(|toast| {
                        if active.len() == 128 {
                            active.pop_front();
                        }
                        active.push_back(toast);
                    });
                    let _ = request
                        .result
                        .send(result.map_err(|err| format!("无法显示 Windows 通知：{err}")));
                }
                drop(active);
                if initialized.is_ok() {
                    unsafe { RoUninitialize() };
                }
            })?;
        Ok(Self(sender))
    }
}

pub(super) fn notify(
    app: &AppHandle,
    title: &str,
    body: &str,
    target: Option<ToastTarget>,
    tone: Option<&str>,
) -> Result<(), String> {
    let service = app
        .try_state::<ToastService>()
        .ok_or("Windows 通知服务不可用。")?;
    let (result, response) = mpsc::sync_channel(1);
    service
        .0
        .send(ToastRequest {
            app: app.clone(),
            xml: toast_xml(title, body, tone),
            target,
            result,
        })
        .map_err(|_| "Windows 通知服务已停止。")?;
    response
        .recv_timeout(std::time::Duration::from_secs(3))
        .map_err(|_| "Windows 通知服务未响应。")?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn toast_target_preserves_valid_attention_anchor() {
        let id = Some("0123456789abcdef0123456789abcdef".to_owned());
        let target = ToastTarget::new(
            id.clone(),
            Some("overview".into()),
            Some("attention-A-1".into()),
        )
        .expect("valid task target");
        assert_eq!(
            serde_json::to_value(target).unwrap(),
            serde_json::json!({
                "task_id": id,
                "tab": "overview",
                "anchor": "attention-A-1",
            })
        );
        for invalid in [
            "file:///tmp",
            "T-0000000000000001",
            "J-0000000000000001",
            "0123456789ABCDEF0123456789abcdef",
        ] {
            assert!(ToastTarget::new(Some(invalid.into()), None, None).is_none());
        }
        assert!(ToastTarget::new(id, None, Some("#other".into()))
            .unwrap()
            .anchor
            .is_none());
    }

    #[test]
    fn default_scope_uses_the_fixed_name() {
        assert_eq!(scope_hash(Path::new("")).unwrap(), 0xf5b70c2266e452ad);
    }

    #[test]
    fn equivalent_windows_paths_have_the_same_scope() {
        let root = std::env::current_dir().unwrap();
        let state = root.join("instance-test-state");
        let alias = root.join("instance-test-other/../INSTANCE-TEST-STATE/");
        let canonical_root = root.canonicalize().unwrap();
        let verbatim = canonical_root.join("instance-test-state");
        let expected = scope_hash(&state).unwrap();

        assert_eq!(expected, scope_hash(&alias).unwrap());
        assert_eq!(expected, scope_hash(&verbatim).unwrap());
        assert_eq!(
            expected,
            scope_hash(Path::new("instance-test-state")).unwrap()
        );
        assert_ne!(
            expected,
            scope_hash(&root.join("instance-test-other")).unwrap()
        );
    }

    #[test]
    fn second_acquisition_signals_the_primary_and_releases_its_handles() {
        let unique = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let scope = std::env::temp_dir().join(format!(
            "ascendfirst-instance-test-{}-{unique}",
            std::process::id()
        ));
        let primary = acquire_single_instance(&scope).unwrap().unwrap();
        let wake = HANDLE(primary.wake.as_raw_handle());
        assert_eq!(unsafe { WaitForSingleObject(wake, 0) }, WAIT_TIMEOUT);

        assert!(acquire_single_instance(&scope).unwrap().is_none());
        assert_eq!(unsafe { WaitForSingleObject(wake, 1000) }, WAIT_OBJECT_0);
        assert_eq!(unsafe { WaitForSingleObject(wake, 0) }, WAIT_TIMEOUT);

        drop(primary);
        assert!(acquire_single_instance(&scope).unwrap().is_some());
    }

    #[test]
    fn engine_process_wait_reports_live_and_missing_processes() {
        let current = open_engine_process(std::process::id()).unwrap().unwrap();
        assert!(!current.wait(Duration::ZERO).unwrap());
        assert!(open_engine_process(0).unwrap().is_none());
    }
}
