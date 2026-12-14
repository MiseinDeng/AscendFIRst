fn main() {
    // Track new assets as well as changes to files already embedded by Tauri.
    println!("cargo:rerun-if-changed=../../web");
    let attributes =
        tauri_build::Attributes::new().app_manifest(tauri_build::AppManifest::new().commands(&[
            "desktop_bootstrap",
            "desktop_engine_diagnostics",
            "desktop_restart_engine",
            "desktop_set_backdrop",
            "desktop_quit_app",
            "desktop_open_path",
            "desktop_pick_folder",
            "desktop_pick_file",
            "desktop_notify",
            "desktop_events_ready",
            "desktop_ack_event",
        ]));
    tauri_build::try_build(attributes).expect("failed to run tauri-build");
}
