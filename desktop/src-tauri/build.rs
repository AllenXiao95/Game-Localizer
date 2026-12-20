fn main() {
    let commands = tauri_build::AppManifest::new().commands(&[
        "choose_project",
        "choose_directory",
        "choose_source",
        "create_project",
        "refresh_projects",
        "open_project",
        "session_status",
    ]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(commands))
        .expect("could not prepare the desktop window");
}
