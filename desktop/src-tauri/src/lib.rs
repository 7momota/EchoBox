//! EchoBox Desktop Tauri v2 core: system tray, global quick-capture hotkey,
//! multi-server management, and secure same-origin workspace auto-login.

pub mod api;
pub mod config;
pub mod win_native;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use serde::Serialize;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::webview::PageLoadEvent;
use tauri::{AppHandle, Emitter, Manager, State, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use url::Url;

use crate::api::{claim_pair_code, quick_ingest, test_connection, ConnectionCheckResult, QuickIngestResult};
use crate::config::{default_config_path, parse_env_file_content, same_origin, ConfigStore, PublicServer};
use crate::win_native::{
    get_autostart_enabled, read_clipboard_text, set_autostart_enabled, spawn_global_hotkey_listener,
};

const APP_VERSION: &str = env!("CARGO_PKG_VERSION");

pub struct AppState {
    pub store: ConfigStore,
    pub hotkey_label: Mutex<String>,
    pub quitting: AtomicBool,
}

#[derive(Debug, Clone, Serialize)]
pub struct DesktopStateDto {
    pub version: String,
    pub active_server_id: String,
    pub servers: Vec<PublicServer>,
    pub autostart: bool,
    pub hotkey: String,
}

fn show_settings_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("settings") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
        let _ = win.emit("echobox:refresh-state", ());
    }
}

fn show_quick_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("quick") {
        let _ = win.unminimize();
        let _ = win.center();
        let _ = win.show();
        let _ = win.set_focus();
        let _ = win.emit("echobox:quick-opened", ());
    }
}

fn open_or_reload_workspace(app: &AppHandle) -> Result<(), String> {
    let state = app.state::<AppState>();
    let Some((srv, token)) = state.store.active_credentials() else {
        show_settings_window(app);
        return Err("尚未配置服务器".to_string());
    };
    let target_url = Url::parse(&format!("{}/", srv.base_url.trim_end_matches('/')))
        .map_err(|_| "服务器地址无效".to_string())?;

    if let Some(existing) = app.get_webview_window("workspace") {
        let _ = existing.close();
    }

    let base_url_for_load = srv.base_url.clone();
    let token_for_load = token.clone();
    let title = format!("EchoBox · {}", srv.name);

    let win = WebviewWindowBuilder::new(app, "workspace", WebviewUrl::External(target_url))
        .title(&title)
        .inner_size(1280.0, 840.0)
        .min_inner_size(900.0, 620.0)
        .center()
        .on_page_load(move |window, payload| {
            if matches!(payload.event(), PageLoadEvent::Finished)
                && same_origin(&base_url_for_load, payload.url().as_str())
                && !token_for_load.is_empty()
            {
                if let Ok(quoted) = serde_json::to_string(&token_for_load) {
                    let js = format!(
                        "try{{if(window.EchoBoxWeb&&typeof window.EchoBoxWeb.applyNativeAuth==='function'){{window.EchoBoxWeb.applyNativeAuth({quoted});}}}}catch(e){{}}"
                    );
                    let _ = window.eval(&js);
                }
            }
        })
        .build()
        .map_err(|e| format!("创建主窗口失败: {e}"))?;

    let app_handle = app.clone();
    win.on_window_event(move |event| {
        if let WindowEvent::CloseRequested { api, .. } = event {
            let st = app_handle.state::<AppState>();
            if !st.quitting.load(Ordering::Relaxed) {
                api.prevent_close();
                if let Some(w) = app_handle.get_webview_window("workspace") {
                    let _ = w.hide();
                }
            }
        }
    });

    if let Some(settings) = app.get_webview_window("settings") {
        let _ = settings.hide();
    }
    let _ = win.show();
    let _ = win.set_focus();
    Ok(())
}

fn focus_primary_window(app: &AppHandle) {
    if let Some(ws) = app.get_webview_window("workspace") {
        let _ = ws.unminimize();
        let _ = ws.show();
        let _ = ws.set_focus();
    } else if app.state::<AppState>().store.active_credentials().is_some() {
        let _ = open_or_reload_workspace(app);
    } else {
        show_settings_window(app);
    }
}

#[tauri::command]
fn get_app_state(state: State<'_, AppState>) -> DesktopStateDto {
    let (servers, active_server_id) = state.store.public_servers();
    let hotkey = state
        .hotkey_label
        .lock()
        .map(|g| g.clone())
        .unwrap_or_default();
    DesktopStateDto {
        version: APP_VERSION.to_string(),
        active_server_id,
        servers,
        autostart: get_autostart_enabled(),
        hotkey,
    }
}

#[tauri::command]
async fn probe_local_server() -> Option<String> {
    api::probe_local_server().await
}

#[tauri::command]
async fn test_server_connection(
    url: String,
    token: String,
    state: State<'_, AppState>,
) -> Result<ConnectionCheckResult, String> {
    let effective_tok = if token.trim().is_empty() {
        let clean = config::normalize_and_validate_url(&url).unwrap_or_else(|_| url.clone());
        state.store.token_for_url(&clean)
    } else {
        token
    };
    Ok(test_connection(&url, &effective_tok).await)
}

#[tauri::command]
async fn save_and_connect_server(
    name: String,
    url: String,
    token: String,
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<ConnectionCheckResult, String> {
    let clean_url = config::normalize_and_validate_url(&url)?;
    let effective_tok = if token.trim().is_empty() {
        state.store.token_for_url(&clean_url)
    } else {
        token.trim().to_string()
    };
    let check = test_connection(&clean_url, &effective_tok).await;
    if !check.ok {
        return Ok(check);
    }
    state
        .store
        .upsert_and_activate(&name, &clean_url, &effective_tok)?;
    open_or_reload_workspace(&app)?;
    Ok(check)
}

#[tauri::command]
async fn pair_and_connect_server(
    name: String,
    url: String,
    code: String,
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<ConnectionCheckResult, String> {
    let (clean_url, token) = claim_pair_code(&url, &code).await?;
    let check = test_connection(&clean_url, &token).await;
    if !check.ok {
        return Ok(check);
    }
    state.store.upsert_and_activate(&name, &clean_url, &token)?;
    open_or_reload_workspace(&app)?;
    Ok(check)
}

#[tauri::command]
async fn import_env_and_connect(
    env_text: String,
    custom_url: String,
    name: String,
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<ConnectionCheckResult, String> {
    let (port, token) = parse_env_file_content(&env_text)?;
    let target_url = if custom_url.trim().is_empty() {
        format!("http://127.0.0.1:{port}")
    } else {
        config::normalize_and_validate_url(&custom_url)?
    };
    let check = test_connection(&target_url, &token).await;
    if !check.ok {
        return Ok(check);
    }
    let display_name = if name.trim().is_empty() {
        if custom_url.trim().is_empty() {
            "本机 EchoBox".to_string()
        } else {
            String::new()
        }
    } else {
        name
    };
    state
        .store
        .upsert_and_activate(&display_name, &target_url, &token)?;
    open_or_reload_workspace(&app)?;
    Ok(check)
}

#[tauri::command]
fn activate_server(id: String, app: AppHandle, state: State<'_, AppState>) -> Result<(), String> {
    state.store.set_active(&id)?;
    open_or_reload_workspace(&app)
}

#[tauri::command]
fn delete_server(id: String, state: State<'_, AppState>) -> Result<(), String> {
    state.store.delete_server(&id)
}

#[tauri::command]
fn open_workspace(app: AppHandle) -> Result<(), String> {
    open_or_reload_workspace(&app)
}

#[tauri::command]
fn open_settings(app: AppHandle) {
    show_settings_window(&app);
}

#[tauri::command]
fn set_autostart(enabled: bool) -> Result<bool, String> {
    set_autostart_enabled(enabled)?;
    Ok(get_autostart_enabled())
}

#[tauri::command]
fn get_clipboard_preview() -> String {
    read_clipboard_text().unwrap_or_default()
}

#[tauri::command]
async fn submit_quick_ingest(
    raw_text: String,
    user_note: String,
    state: State<'_, AppState>,
) -> Result<QuickIngestResult, String> {
    let Some((srv, token)) = state.store.active_credentials() else {
        return Ok(QuickIngestResult {
            ok: false,
            item_id: String::new(),
            deduplicated: false,
            message: "尚未配置 EchoBox 服务器，请先在托盘打开「服务器与手机同步设置」".to_string(),
        });
    };
    Ok(quick_ingest(&srv.base_url, &token, &raw_text, &user_note).await)
}

#[tauri::command]
fn hide_quick_window(app: AppHandle) {
    if let Some(w) = app.get_webview_window("quick") {
        let _ = w.hide();
    }
}

#[tauri::command]
fn open_external_url(url: String) -> Result<(), String> {
    let parsed = Url::parse(url.trim()).map_err(|_| "无效的链接".to_string())?;
    if parsed.scheme() != "https" {
        return Err("仅允许打开 https:// 外部链接".to_string());
    }
    open::that(parsed.as_str()).map_err(|e| format!("打开浏览器失败: {e}"))
}

pub fn run() {
    let start_minimized = std::env::args().any(|a| a == "--minimized");
    let store = ConfigStore::new(default_config_path());

    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            focus_primary_window(app);
        }))
        .manage(AppState {
            store,
            hotkey_label: Mutex::new(String::new()),
            quitting: AtomicBool::new(false),
        })
        .invoke_handler(tauri::generate_handler![
            get_app_state,
            probe_local_server,
            test_server_connection,
            save_and_connect_server,
            pair_and_connect_server,
            import_env_and_connect,
            activate_server,
            delete_server,
            open_workspace,
            open_settings,
            set_autostart,
            get_clipboard_preview,
            submit_quick_ingest,
            hide_quick_window,
            open_external_url,
        ])
        .setup(move |app| {
            let app_handle = app.handle().clone();

            // Register global hotkey for instant quick-capture popup
            let hk_handle = app_handle.clone();
            let hk_label = spawn_global_hotkey_listener(move || {
                show_quick_window(&hk_handle);
            });
            if let Ok(mut guard) = app.state::<AppState>().hotkey_label.lock() {
                *guard = hk_label.clone();
            }

            // Keep settings & quick windows hiding to tray on close
            for label in ["settings", "quick"] {
                if let Some(w) = app.get_webview_window(label) {
                    let ah = app_handle.clone();
                    let wlabel = label.to_string();
                    w.on_window_event(move |event| {
                        if let WindowEvent::CloseRequested { api, .. } = event {
                            let st = ah.state::<AppState>();
                            if !st.quitting.load(Ordering::Relaxed) {
                                api.prevent_close();
                                if let Some(win) = ah.get_webview_window(&wlabel) {
                                    let _ = win.hide();
                                }
                            }
                        }
                    });
                }
            }

            // Build native system tray menu
            let quick_title = if hk_label.is_empty() {
                "⚡ 快速收藏剪贴板".to_string()
            } else {
                format!("⚡ 快速收藏剪贴板 ({hk_label})")
            };
            let item_open = MenuItem::with_id(app, "open", "打开 EchoBox 主窗口", true, None::<&str>)?;
            let item_quick = MenuItem::with_id(app, "quick", &quick_title, true, None::<&str>)?;
            let item_settings =
                MenuItem::with_id(app, "settings", "🌐 服务器与手机同步设置", true, None::<&str>)?;
            let item_reload = MenuItem::with_id(app, "reload", "🔄 重新加载主界面", true, None::<&str>)?;
            let sep1 = PredefinedMenuItem::separator(app)?;
            let item_autostart = CheckMenuItem::with_id(
                app,
                "autostart",
                "开机自动启动",
                true,
                get_autostart_enabled(),
                None::<&str>,
            )?;
            let sep2 = PredefinedMenuItem::separator(app)?;
            let item_quit = MenuItem::with_id(app, "quit", "退出 EchoBox", true, None::<&str>)?;

            let tray_menu = Menu::with_items(
                app,
                &[
                    &item_open,
                    &item_quick,
                    &item_settings,
                    &item_reload,
                    &sep1,
                    &item_autostart,
                    &sep2,
                    &item_quit,
                ],
            )?;

            let tray_icon = app
                .default_window_icon()
                .cloned()
                .ok_or_else(|| "缺少托盘图标".to_string())?;

            let autostart_item = item_autostart.clone();
            TrayIconBuilder::with_id("echobox-tray")
                .icon(tray_icon)
                .tooltip("EchoBox · 私人 AI 情报与知识消化助手")
                .menu(&tray_menu)
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        focus_primary_window(tray.app_handle());
                    }
                })
                .on_menu_event(move |app, event| match event.id().as_ref() {
                    "open" => focus_primary_window(app),
                    "quick" => show_quick_window(app),
                    "settings" => show_settings_window(app),
                    "reload" => {
                        let _ = open_or_reload_workspace(app);
                    }
                    "autostart" => {
                        let next = !get_autostart_enabled();
                        if set_autostart_enabled(next).is_ok() {
                            let _ = autostart_item.set_checked(get_autostart_enabled());
                        }
                    }
                    "quit" => {
                        app.state::<AppState>()
                            .quitting
                            .store(true, Ordering::Relaxed);
                        app.exit(0);
                    }
                    _ => {}
                })
                .build(app)?;

            // Initial window presentation
            if !start_minimized {
                if app.state::<AppState>().store.active_credentials().is_some() {
                    let _ = open_or_reload_workspace(&app_handle);
                } else {
                    show_settings_window(&app_handle);
                }
            }
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("EchoBox Desktop failed to start");
}
