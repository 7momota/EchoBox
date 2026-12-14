//! Native Windows helpers: DPAPI secret encryption, clipboard reading, HKCU auto-start,
//! and global hotkey listener (Ctrl+Shift+E, fallback Alt+Shift+E).

pub fn hex_encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut out, "{:02x}", b);
    }
    out
}

pub fn hex_decode(s: &str) -> Result<Vec<u8>, String> {
    let s = s.trim();
    if s.len() % 2 != 0 {
        return Err("无效的十六进制密文长度".to_string());
    }
    let mut out = Vec::with_capacity(s.len() / 2);
    for i in (0..s.len()).step_by(2) {
        let byte = u8::from_str_radix(&s[i..i + 2], 16)
            .map_err(|_| "无效的十六进制密文字符".to_string())?;
        out.push(byte);
    }
    Ok(out)
}

#[cfg(windows)]
pub fn dpapi_encrypt(plaintext: &str) -> Result<String, String> {
    use windows::Win32::Foundation::LocalFree;
    use windows::Win32::Security::Cryptography::{
        CryptProtectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    };

    if plaintext.is_empty() {
        return Ok(String::new());
    }
    let mut input_bytes = plaintext.as_bytes().to_vec();
    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: input_bytes.len() as u32,
        pbData: input_bytes.as_mut_ptr(),
    };
    let mut out_blob = CRYPT_INTEGER_BLOB::default();
    unsafe {
        CryptProtectData(
            &in_blob,
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
        .map_err(|e| format!("DPAPI 加密失败: {e}"))?;
        let slice = std::slice::from_raw_parts(out_blob.pbData, out_blob.cbData as usize);
        let encoded = format!("dpapi:{}", hex_encode(slice));
        let _ = LocalFree(Some(windows::Win32::Foundation::HLOCAL(out_blob.pbData as _)));
        Ok(encoded)
    }
}

#[cfg(not(windows))]
pub fn dpapi_encrypt(plaintext: &str) -> Result<String, String> {
    Ok(format!("plain:{}", hex_encode(plaintext.as_bytes())))
}

#[cfg(windows)]
pub fn dpapi_decrypt(stored: &str) -> Result<String, String> {
    use windows::Win32::Foundation::LocalFree;
    use windows::Win32::Security::Cryptography::{
        CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    };

    let trimmed = stored.trim();
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    let hex_part = trimmed
        .strip_prefix("dpapi:")
        .ok_or_else(|| "未知的密文格式".to_string())?;
    let mut cipher_bytes = hex_decode(hex_part)?;
    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: cipher_bytes.len() as u32,
        pbData: cipher_bytes.as_mut_ptr(),
    };
    let mut out_blob = CRYPT_INTEGER_BLOB::default();
    unsafe {
        CryptUnprotectData(
            &in_blob,
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
        .map_err(|e| format!("DPAPI 解密失败: {e}"))?;
        let slice = std::slice::from_raw_parts(out_blob.pbData, out_blob.cbData as usize);
        let text = String::from_utf8(slice.to_vec())
            .map_err(|_| "解密后的凭据不是有效的 UTF-8".to_string())?;
        let _ = LocalFree(Some(windows::Win32::Foundation::HLOCAL(out_blob.pbData as _)));
        Ok(text)
    }
}

#[cfg(not(windows))]
pub fn dpapi_decrypt(stored: &str) -> Result<String, String> {
    let hex_part = stored.trim().strip_prefix("plain:").unwrap_or("");
    let bytes = hex_decode(hex_part)?;
    String::from_utf8(bytes).map_err(|_| "UTF-8 decode error".to_string())
}

#[cfg(windows)]
pub fn read_clipboard_text() -> Option<String> {
    use windows::Win32::System::DataExchange::{CloseClipboard, GetClipboardData, OpenClipboard};
    use windows::Win32::System::Memory::{GlobalLock, GlobalUnlock};
    use windows::Win32::System::Ole::CF_UNICODETEXT;

    unsafe {
        if OpenClipboard(None).is_err() {
            return None;
        }
        let result = (|| {
            let handle = GetClipboardData(CF_UNICODETEXT.0 as u32).ok()?;
            let hglobal = windows::Win32::Foundation::HGLOBAL(handle.0);
            let ptr = GlobalLock(hglobal) as *const u16;
            if ptr.is_null() {
                return None;
            }
            let mut len = 0usize;
            while len < 16384 && *ptr.add(len) != 0 {
                len += 1;
            }
            let slice = std::slice::from_raw_parts(ptr, len);
            let text = String::from_utf16_lossy(slice);
            let _ = GlobalUnlock(hglobal);
            Some(text.trim().to_string())
        })();
        let _ = CloseClipboard();
        result.filter(|s| !s.is_empty())
    }
}

#[cfg(not(windows))]
pub fn read_clipboard_text() -> Option<String> {
    None
}

#[cfg(windows)]
const RUN_SUBKEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
#[cfg(windows)]
const RUN_VALUE: &str = "EchoBoxDesktop";

#[cfg(windows)]
pub fn get_autostart_enabled() -> bool {
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;

    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let Ok(key) = hkcu.open_subkey(RUN_SUBKEY) else {
        return false;
    };
    let Ok(val) = key.get_value::<String, _>(RUN_VALUE) else {
        return false;
    };
    !val.trim().is_empty()
}

#[cfg(not(windows))]
pub fn get_autostart_enabled() -> bool {
    false
}

#[cfg(windows)]
pub fn set_autostart_enabled(enabled: bool) -> Result<(), String> {
    use winreg::enums::{HKEY_CURRENT_USER, KEY_SET_VALUE};
    use winreg::RegKey;

    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let (key, _) = hkcu
        .create_subkey_with_flags(RUN_SUBKEY, KEY_SET_VALUE)
        .map_err(|e| format!("无法访问开机自启注册表项: {e}"))?;
    if enabled {
        let exe = std::env::current_exe()
            .map_err(|e| format!("无法获取当前程序路径: {e}"))?;
        let quoted = format!("\"{}\" --minimized", exe.display());
        key.set_value(RUN_VALUE, &quoted)
            .map_err(|e| format!("写入开机自启失败: {e}"))?;
    } else {
        let _ = key.delete_value(RUN_VALUE);
    }
    Ok(())
}

#[cfg(not(windows))]
pub fn set_autostart_enabled(_enabled: bool) -> Result<(), String> {
    Ok(())
}

/// Spawns a lightweight Win32 hotkey loop for Ctrl+Shift+E (fallback Alt+Shift+E).
/// Returns the human-readable shortcut label that was successfully registered.
#[cfg(windows)]
pub fn spawn_global_hotkey_listener<F>(on_trigger: F) -> String
where
    F: Fn() + Send + 'static,
{
    use std::sync::mpsc;
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        RegisterHotKey, UnregisterHotKey, HOT_KEY_MODIFIERS, MOD_ALT, MOD_CONTROL, MOD_NOREPEAT,
        MOD_SHIFT,
    };
    use windows::Win32::UI::WindowsAndMessaging::{GetMessageW, MSG, WM_HOTKEY};

    let (tx, rx) = mpsc::channel::<String>();
    std::thread::spawn(move || unsafe {
        const HK_ID: i32 = 0x4542; // 'EB'
        const VK_E: u32 = 0x45;

        let primary = HOT_KEY_MODIFIERS(MOD_CONTROL.0 | MOD_SHIFT.0 | MOD_NOREPEAT.0);
        let fallback = HOT_KEY_MODIFIERS(MOD_ALT.0 | MOD_SHIFT.0 | MOD_NOREPEAT.0);

        let registered = if RegisterHotKey(None, HK_ID, primary, VK_E).is_ok() {
            "Ctrl+Shift+E".to_string()
        } else if RegisterHotKey(None, HK_ID, fallback, VK_E).is_ok() {
            "Alt+Shift+E".to_string()
        } else {
            String::new()
        };
        let _ = tx.send(registered.clone());
        if registered.is_empty() {
            return;
        }
        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
            if msg.message == WM_HOTKEY && msg.wParam.0 as i32 == HK_ID {
                on_trigger();
            }
        }
        let _ = UnregisterHotKey(None, HK_ID);
    });
    rx.recv_timeout(std::time::Duration::from_secs(2))
        .unwrap_or_default()
}

#[cfg(not(windows))]
pub fn spawn_global_hotkey_listener<F>(_on_trigger: F) -> String
where
    F: Fn() + Send + 'static,
{
    String::new()
}
