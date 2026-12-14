use serde::{Deserialize, Serialize};
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Mutex};
use std::thread;
use std::time::Duration;
use tauri::{Monitor, PhysicalPosition, PhysicalSize, Window};

pub(super) const MIN_WIDTH: u32 = 960;
pub(super) const MIN_HEIGHT: u32 = 620;
const MAX_DIMENSION: u32 = 16_384;
const SAVE_DELAY: Duration = Duration::from_millis(350);

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
pub(super) struct WindowState {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
    pub maximized: bool,
}

#[derive(Clone, Copy)]
pub(super) struct WorkArea {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
    pub scale: f64,
}

impl From<&Monitor> for WorkArea {
    fn from(monitor: &Monitor) -> Self {
        let area = monitor.work_area();
        Self {
            x: area.position.x,
            y: area.position.y,
            width: area.size.width,
            height: area.size.height,
            scale: monitor.scale_factor(),
        }
    }
}

impl WorkArea {
    fn contains(self, state: WindowState) -> bool {
        let x = i64::from(state.x) - i64::from(self.x);
        let y = i64::from(state.y) - i64::from(self.y);
        (0..i64::from(self.width)).contains(&x) && (0..i64::from(self.height)).contains(&y)
    }

    fn fit(self, state: WindowState, centered: bool) -> WindowState {
        let minimum = PhysicalSize::new(MIN_WIDTH, MIN_HEIGHT).to_logical::<f64>(1.0);
        let minimum = minimum.to_physical::<u32>(self.scale);
        let width = state.width.max(minimum.width).min(self.width);
        let height = state.height.max(minimum.height).min(self.height);
        let dx = i64::from(self.width - width);
        let dy = i64::from(self.height - height);
        let relative_x = i64::from(state.x) - i64::from(self.x);
        let relative_y = i64::from(state.y) - i64::from(self.y);
        WindowState {
            x: (i64::from(self.x)
                + if centered {
                    dx / 2
                } else {
                    relative_x.clamp(0, dx)
                }) as i32,
            y: (i64::from(self.y)
                + if centered {
                    dy / 2
                } else {
                    relative_y.clamp(0, dy)
                }) as i32,
            width,
            height,
            ..state
        }
    }
}

impl WindowState {
    pub(super) fn valid(self) -> bool {
        (MIN_WIDTH..=MAX_DIMENSION).contains(&self.width)
            && (MIN_HEIGHT..=MAX_DIMENSION).contains(&self.height)
    }

    pub(super) fn read(path: &Path) -> Option<Self> {
        let bytes = fs::read(path).ok()?;
        let state: Self = serde_json::from_slice(&bytes).ok()?;
        state.valid().then_some(state)
    }

    pub(super) fn fit(self, monitors: &[WorkArea], primary: WorkArea) -> Self {
        match monitors.iter().find(|area| area.contains(self)) {
            Some(area) => area.fit(self, false),
            None => primary.fit(self, true),
        }
    }

    pub(super) fn apply(self, window: &tauri::WebviewWindow) {
        let _ = window.set_position(PhysicalPosition::new(self.x, self.y));
        let _ = window.set_size(PhysicalSize::new(self.width, self.height));
    }
}

pub(super) fn initial_geometry(
    saved: Option<WindowState>,
    monitors: &[Monitor],
    primary: Option<&Monitor>,
) -> Option<WindowState> {
    let primary = WorkArea::from(primary.or_else(|| monitors.first())?);
    let monitors: Vec<_> = monitors.iter().map(WorkArea::from).collect();
    if let Some(saved) = saved {
        return Some(saved.fit(&monitors, primary));
    }
    let size = tauri::LogicalSize::new(1440.0, 900.0).to_physical::<u32>(primary.scale);
    Some(primary.fit(
        WindowState {
            x: primary.x,
            y: primary.y,
            width: size.width,
            height: size.height,
            maximized: false,
        },
        true,
    ))
}

pub(super) fn state_path(state_dir: &Path) -> PathBuf {
    state_dir.join("ui/window-state.json")
}

pub(super) fn save(path: &Path, state: WindowState) -> io::Result<()> {
    static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);
    let parent = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
    fs::create_dir_all(parent)?;
    let temp = parent.join(format!(
        ".window-state-{}-{}.tmp",
        std::process::id(),
        TEMP_SEQ.fetch_add(1, Ordering::Relaxed)
    ));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temp)?;
    let result = (|| {
        file.write_all(&serde_json::to_vec(&state)?)?;
        file.sync_all()?;
        drop(file);
        fs::rename(&temp, path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

enum Save {
    Record(WindowState),
    Flush(mpsc::SyncSender<()>),
}

pub(super) struct WindowMemory {
    last_geometry: Mutex<Option<WindowState>>,
    writer: mpsc::Sender<Save>,
}

impl WindowMemory {
    pub(super) fn new(path: PathBuf, initial: Option<WindowState>) -> io::Result<Self> {
        let (writer, receiver) = mpsc::channel();
        thread::Builder::new()
            .name("window-state".into())
            .spawn(move || {
                let mut pending = None;
                loop {
                    match receiver.recv_timeout(SAVE_DELAY) {
                        Ok(Save::Record(state)) => pending = Some(state),
                        Ok(Save::Flush(done)) => {
                            if let Some(state) = pending.take() {
                                let _ = save(&path, state);
                            }
                            let _ = done.send(());
                        }
                        Err(mpsc::RecvTimeoutError::Timeout) => {
                            if let Some(state) = pending.take() {
                                let _ = save(&path, state);
                            }
                        }
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                    }
                }
            })?;
        Ok(Self {
            last_geometry: Mutex::new(initial),
            writer,
        })
    }

    pub(super) fn record(&self, window: &Window) -> Option<()> {
        if !window.is_visible().ok()?
            || window.is_minimized().ok()?
            || window.is_fullscreen().ok()?
        {
            return None;
        }
        let maximized = window.is_maximized().ok()?;
        let mut last_geometry = self.last_geometry.lock().ok()?;
        let state = if maximized {
            // Keep the last normal rectangle, including moves within the debounce interval.
            WindowState {
                maximized,
                ..(*last_geometry)?
            }
        } else {
            let position = window.outer_position().ok()?;
            let size = window.inner_size().ok()?;
            WindowState {
                x: position.x,
                y: position.y,
                width: size.width,
                height: size.height,
                maximized,
            }
        };
        if state.valid() && *last_geometry != Some(state) {
            *last_geometry = Some(state);
            let _ = self.writer.send(Save::Record(state));
        }
        Some(())
    }

    pub(super) fn flush(&self) {
        let (done, finished) = mpsc::sync_channel(0);
        if self.writer.send(Save::Flush(done)).is_ok() {
            let _ = finished.recv_timeout(SAVE_DELAY);
        }
    }
}
