#![cfg_attr(all(target_os = "windows", not(debug_assertions)), windows_subsystem = "windows")]

use arboard::Clipboard;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use tauri::menu::{MenuBuilder, MenuItemBuilder};
use tauri::tray::TrayIconBuilder;
use tauri::{AppHandle, Manager, State, WindowEvent};

const APP_AUTOSTART_NAME: &str = "ClipRelayGUI";
const WINDOWS_RUN_KEY: &str = "Software\\Microsoft\\Windows\\CurrentVersion\\Run";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
struct AppConfig {
    base: String,
    room: String,
    token: String,
    use_tls: bool,
    verbose: bool,
    close_to_tray: bool,
    autostart: bool,
    autostart_minimized: bool,
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            base: "example.com".to_string(),
            room: "YOUR_ROOM_KEY".to_string(),
            token: "YOUR_ROOM_KEY".to_string(),
            use_tls: true,
            verbose: false,
            close_to_tray: true,
            autostart: false,
            autostart_minimized: true,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct AutostartState {
    enabled: bool,
    minimized: bool,
}

#[derive(Debug, Clone, Serialize)]
struct LoadConfigResponse {
    config: AppConfig,
    path: String,
    autostart_state: Option<AutostartState>,
}

#[derive(Default)]
struct RuntimeState {
    close_to_tray: Mutex<bool>,
}

fn default_config_path(app: &AppHandle) -> PathBuf {
    if let Ok(dir) = app.path().app_config_dir() {
        return dir.join("config.json");
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            return parent.join("config.json");
        }
    }
    std::env::current_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join("config.json")
}

fn candidate_config_paths(app: &AppHandle) -> Vec<PathBuf> {
    let mut out = Vec::new();

    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            out.push(parent.join("config.json"));
        }
    }

    if let Ok(cwd) = std::env::current_dir() {
        out.push(cwd.join("config.json"));
        out.push(cwd.join("client").join("config").join("config.json"));
        out.push(cwd.join("..").join("config").join("config.json"));
        out.push(cwd.join("..").join("..").join("config").join("config.json"));
    }

    if let Ok(cfg_dir) = app.path().app_config_dir() {
        out.push(cfg_dir.join("config.json"));
    }

    out
}

fn read_config(path: &Path) -> Option<AppConfig> {
    let content = fs::read_to_string(path).ok()?;
    serde_json::from_str::<AppConfig>(&content).ok()
}

fn write_config(path: &Path, config: &AppConfig) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("create config dir failed: {e}"))?;
    }
    let content = serde_json::to_string_pretty(config).map_err(|e| format!("serialize config failed: {e}"))?;
    fs::write(path, format!("{content}\n")).map_err(|e| format!("write config failed: {e}"))
}

fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn hide_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.hide();
    }
}

fn get_existing_config_path(app: &AppHandle) -> Option<PathBuf> {
    candidate_config_paths(app).into_iter().find(|p| p.exists())
}

fn config_override_file(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .app_config_dir()
        .ok()
        .map(|dir| dir.join("config-path.txt"))
}

fn read_config_override_path(app: &AppHandle) -> Option<PathBuf> {
    let path = config_override_file(app)?;
    let content = fs::read_to_string(path).ok()?;
    let trimmed = content.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(PathBuf::from(trimmed))
    }
}

fn write_config_override_path(app: &AppHandle, path: &Path) -> Result<(), String> {
    let Some(override_file) = config_override_file(app) else {
        return Ok(());
    };
    if let Some(parent) = override_file.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("create override dir failed: {e}"))?;
    }
    fs::write(&override_file, format!("{}\n", path.to_string_lossy()))
        .map_err(|e| format!("write override path failed: {e}"))
}

fn parse_custom_path(raw: Option<String>) -> Option<PathBuf> {
    let text = raw?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(PathBuf::from(trimmed))
    }
}

fn resolve_target_config_path(app: &AppHandle, custom_path: Option<String>) -> Result<PathBuf, String> {
    if let Some(path) = parse_custom_path(custom_path) {
        write_config_override_path(app, &path)?;
        return Ok(path);
    }

    if let Some(path) = read_config_override_path(app) {
        return Ok(path);
    }

    if let Some(path) = get_existing_config_path(app) {
        return Ok(path);
    }

    Ok(default_config_path(app))
}

#[tauri::command]
fn load_config(
    app: AppHandle,
    state: State<RuntimeState>,
    config_path: Option<String>,
) -> Result<LoadConfigResponse, String> {
    let target_path = resolve_target_config_path(&app, config_path)?;
    let mut config = read_config(&target_path).unwrap_or_default();

    if let Ok(auto) = get_autostart_state() {
        config.autostart = auto.enabled;
        if auto.enabled {
            config.autostart_minimized = auto.minimized;
        }
    }

    {
        let mut close_to_tray = state
            .close_to_tray
            .lock()
            .map_err(|_| "close_to_tray lock poisoned".to_string())?;
        *close_to_tray = config.close_to_tray;
    }

    let autostart_state = get_autostart_state().ok();

    Ok(LoadConfigResponse {
        config,
        path: target_path.to_string_lossy().to_string(),
        autostart_state,
    })
}

#[tauri::command]
fn save_config(
    app: AppHandle,
    config: AppConfig,
    state: State<RuntimeState>,
    config_path: Option<String>,
) -> Result<String, String> {
    {
        let mut close_to_tray = state
            .close_to_tray
            .lock()
            .map_err(|_| "close_to_tray lock poisoned".to_string())?;
        *close_to_tray = config.close_to_tray;
    }

    let path = resolve_target_config_path(&app, config_path)?;
    write_config(&path, &config)?;
    Ok(path.to_string_lossy().to_string())
}

#[tauri::command]
fn set_clipboard_text(text: String) -> Result<(), String> {
    let mut clipboard = Clipboard::new().map_err(|e| format!("clipboard unavailable: {e}"))?;
    clipboard
        .set_text(text)
        .map_err(|e| format!("set clipboard failed: {e}"))
}

#[tauri::command]
fn get_autostart() -> Result<AutostartState, String> {
    get_autostart_state()
}

#[tauri::command]
fn set_autostart(enabled: bool, start_minimized: bool) -> Result<AutostartState, String> {
    set_autostart_state(enabled, start_minimized)
}

#[cfg(windows)]
fn get_autostart_state() -> Result<AutostartState, String> {
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;

    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let key = match hkcu.open_subkey(WINDOWS_RUN_KEY) {
        Ok(key) => key,
        Err(_) => {
            return Ok(AutostartState {
                enabled: false,
                minimized: false,
            });
        }
    };

    match key.get_value::<String, _>(APP_AUTOSTART_NAME) {
        Ok(command) => Ok(AutostartState {
            enabled: true,
            minimized: command.contains("--start-minimized"),
        }),
        Err(_) => Ok(AutostartState {
            enabled: false,
            minimized: false,
        }),
    }
}

#[cfg(not(windows))]
fn get_autostart_state() -> Result<AutostartState, String> {
    Ok(AutostartState {
        enabled: false,
        minimized: false,
    })
}

#[cfg(windows)]
fn set_autostart_state(enabled: bool, start_minimized: bool) -> Result<AutostartState, String> {
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;

    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let (key, _) = hkcu
        .create_subkey(WINDOWS_RUN_KEY)
        .map_err(|e| format!("open/create registry key failed: {e}"))?;

    if enabled {
        let exe = std::env::current_exe().map_err(|e| format!("resolve executable failed: {e}"))?;
        let mut command = format!("\"{}\"", exe.to_string_lossy());
        if start_minimized {
            command.push_str(" --start-minimized");
        }
        key.set_value(APP_AUTOSTART_NAME, &command)
            .map_err(|e| format!("write startup registry failed: {e}"))?;
    } else {
        let _ = key.delete_value(APP_AUTOSTART_NAME);
    }

    get_autostart_state()
}

#[cfg(not(windows))]
fn set_autostart_state(_enabled: bool, _start_minimized: bool) -> Result<AutostartState, String> {
    Ok(AutostartState {
        enabled: false,
        minimized: false,
    })
}

fn start_minimized_flag() -> bool {
    std::env::args().any(|a| a == "--start-minimized")
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .manage(RuntimeState::default())
        .setup(|app| {
            let show_item = MenuItemBuilder::with_id("show", "Show Window").build(app)?;
            let hide_item = MenuItemBuilder::with_id("hide", "Hide To Tray").build(app)?;
            let quit_item = MenuItemBuilder::with_id("quit", "Exit").build(app)?;

            let menu = MenuBuilder::new(app)
                .items(&[&show_item, &hide_item, &quit_item])
                .build()?;

            let tray_builder = TrayIconBuilder::new()
                .menu(&menu)
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "show" => show_main_window(app),
                    "hide" => hide_main_window(app),
                    "quit" => app.exit(0),
                    _ => {}
                });

            let tray_builder = if let Some(icon) = app.default_window_icon().cloned() {
                tray_builder.icon(icon)
            } else {
                tray_builder
            };

            let _tray = tray_builder.build(app)?;

            if start_minimized_flag() {
                hide_main_window(app.handle());
            }

            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let state = window.app_handle().state::<RuntimeState>();
                let should_hide = state
                    .close_to_tray
                    .lock()
                    .map(|v| *v)
                    .unwrap_or(false);

                if should_hide {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            load_config,
            save_config,
            set_clipboard_text,
            get_autostart,
            set_autostart
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}

fn main() {
    run();
}
