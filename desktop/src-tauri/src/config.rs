//! Multi-server configuration, strict HTTPS trust policy, and DPAPI-encrypted persistence.

use std::fs;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use url::Url;

use crate::win_native::{dpapi_decrypt, dpapi_encrypt};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StoredServer {
    pub id: String,
    pub name: String,
    pub base_url: String,
    pub encrypted_token: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PublicServer {
    pub id: String,
    pub name: String,
    pub base_url: String,
    pub has_token: bool,
    pub is_local: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct DesktopConfig {
    pub active_server_id: String,
    pub servers: Vec<StoredServer>,
}

pub fn is_loopback_host(host: &str) -> bool {
    matches!(
        host.to_ascii_lowercase().as_str(),
        "127.0.0.1" | "localhost" | "[::1]" | "::1"
    )
}

/// Normalizes and validates an EchoBox server URL.
/// Remote servers MUST use https://. Loopback addresses may use http:// for local testing.
pub fn normalize_and_validate_url(input: &str) -> Result<String, String> {
    let raw = input.trim().trim_end_matches('/');
    if raw.is_empty() {
        return Err("请填写 EchoBox 服务器地址".to_string());
    }
    if raw.contains('\\') || raw.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return Err("服务器地址包含无效空格或特殊字符".to_string());
    }
    let with_scheme = if raw.contains("://") {
        raw.to_string()
    } else if raw.starts_with("127.0.0.1")
        || raw.starts_with("localhost")
        || raw.starts_with("[::1]")
    {
        format!("http://{raw}")
    } else {
        format!("https://{raw}")
    };

    let parsed = Url::parse(&with_scheme).map_err(|_| "服务器地址格式无效".to_string())?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("服务器地址中不要包含用户名或密码".to_string());
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return Err("请填写服务器根地址，不要附带参数或锚点".to_string());
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| "服务器地址缺少有效主机名".to_string())?;
    if host.eq_ignore_ascii_case("example.invalid") {
        return Err("请将示例地址替换为你自己的 EchoBox 服务器地址".to_string());
    }
    let scheme = parsed.scheme();
    if scheme != "https" && !(scheme == "http" && is_loopback_host(host)) {
        return Err("远程服务器必须使用受信任的 https:// 地址（仅 127.0.0.1 / localhost 允许 http://）".to_string());
    }
    Ok(parsed.as_str().trim_end_matches('/').to_string())
}

pub fn same_origin(base: &str, target: &str) -> bool {
    let (Ok(a), Ok(b)) = (Url::parse(base), Url::parse(target)) else {
        return false;
    };
    a.scheme() == b.scheme()
        && a.host_str() == b.host_str()
        && a.port_or_known_default() == b.port_or_known_default()
        && b.username().is_empty()
        && b.password().is_none()
}

pub fn parse_env_file_content(content: &str) -> Result<(u16, String), String> {
    let mut port: u16 = 8000;
    let mut token = String::new();
    for line in content.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let Some((k, v)) = trimmed.split_once('=') else {
            continue;
        };
        let key = k.trim();
        let val = v.trim().trim_matches('"').trim_matches('\'').trim();
        if key == "PORT" {
            if let Ok(p) = val.parse::<u16>() {
                if p > 0 {
                    port = p;
                }
            }
        } else if key == "ACCESS_TOKEN" {
            token = val.to_string();
        }
    }
    let blocked = [
        "",
        "change-me-to-a-strong-random-token",
        "dev-access-token",
    ];
    if blocked.contains(&token.as_str()) {
        return Err("该 .env 文件中未找到有效的 ACCESS_TOKEN（请确认不是 .env.example 模板）".to_string());
    }
    Ok((port, token))
}

pub fn default_config_path() -> PathBuf {
    let base = std::env::var_os("APPDATA")
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".config")))
        .unwrap_or_else(|| PathBuf::from("."));
    base.join("EchoBoxDesktop").join("config.json")
}

pub struct ConfigStore {
    path: PathBuf,
}

impl ConfigStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    pub fn load(&self) -> DesktopConfig {
        let Ok(raw) = fs::read_to_string(&self.path) else {
            return DesktopConfig::default();
        };
        serde_json::from_str(&raw).unwrap_or_default()
    }

    pub fn save(&self, cfg: &DesktopConfig) -> Result<(), String> {
        if let Some(parent) = self.path.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("无法创建配置目录: {e}"))?;
        }
        let body = serde_json::to_string_pretty(cfg)
            .map_err(|e| format!("序列化配置失败: {e}"))?;
        let tmp = self.path.with_extension("json.tmp");
        fs::write(&tmp, body).map_err(|e| format!("写入临时配置文件失败: {e}"))?;
        if self.path.exists() {
            let _ = fs::remove_file(&self.path);
        }
        fs::rename(&tmp, &self.path).map_err(|e| format!("保存配置文件失败: {e}"))
    }

    pub fn public_servers(&self) -> (Vec<PublicServer>, String) {
        let cfg = self.load();
        let list = cfg
            .servers
            .iter()
            .map(|s| {
                let is_local = Url::parse(&s.base_url)
                    .ok()
                    .and_then(|u| u.host_str().map(is_loopback_host))
                    .unwrap_or(false);
                PublicServer {
                    id: s.id.clone(),
                    name: s.name.clone(),
                    base_url: s.base_url.clone(),
                    has_token: !s.encrypted_token.trim().is_empty(),
                    is_local,
                }
            })
            .collect();
        (list, cfg.active_server_id)
    }

    pub fn active_credentials(&self) -> Option<(StoredServer, String)> {
        let cfg = self.load();
        let srv = cfg
            .servers
            .iter()
            .find(|s| s.id == cfg.active_server_id)
            .or_else(|| cfg.servers.first())?
            .clone();
        let tok = dpapi_decrypt(&srv.encrypted_token).unwrap_or_default();
        Some((srv, tok))
    }

    pub fn token_for_url(&self, base_url: &str) -> String {
        let cfg = self.load();
        cfg.servers
            .iter()
            .find(|s| s.base_url.eq_ignore_ascii_case(base_url))
            .and_then(|s| dpapi_decrypt(&s.encrypted_token).ok())
            .unwrap_or_default()
    }

    pub fn upsert_and_activate(
        &self,
        name: &str,
        raw_url: &str,
        raw_token: &str,
    ) -> Result<StoredServer, String> {
        let clean_url = normalize_and_validate_url(raw_url)?;
        let clean_tok = raw_token.trim();
        let mut cfg = self.load();

        let fallback_name = Url::parse(&clean_url)
            .ok()
            .and_then(|u| u.host_str().map(|h| h.to_string()))
            .unwrap_or_else(|| "EchoBox".to_string());
        let clean_name = if name.trim().is_empty() {
            fallback_name
        } else {
            name.trim().to_string()
        };

        if let Some(existing) = cfg
            .servers
            .iter_mut()
            .find(|s| s.base_url.eq_ignore_ascii_case(&clean_url))
        {
            existing.name = clean_name;
            existing.base_url = clean_url;
            if !clean_tok.is_empty() {
                existing.encrypted_token = dpapi_encrypt(clean_tok)?;
            }
            let updated = existing.clone();
            cfg.active_server_id = updated.id.clone();
            self.save(&cfg)?;
            return Ok(updated);
        }

        if clean_tok.is_empty() {
            return Err("首次添加服务器请填写 ACCESS_TOKEN".to_string());
        }
        let id = format!(
            "srv_{}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_millis())
                .unwrap_or(0)
        );
        let created = StoredServer {
            id: id.clone(),
            name: clean_name,
            base_url: clean_url,
            encrypted_token: dpapi_encrypt(clean_tok)?,
        };
        cfg.servers.push(created.clone());
        cfg.active_server_id = id;
        self.save(&cfg)?;
        Ok(created)
    }

    pub fn set_active(&self, id: &str) -> Result<StoredServer, String> {
        let mut cfg = self.load();
        let found = cfg
            .servers
            .iter()
            .find(|s| s.id == id)
            .cloned()
            .ok_or_else(|| "未找到指定的服务器配置".to_string())?;
        cfg.active_server_id = found.id.clone();
        self.save(&cfg)?;
        Ok(found)
    }

    pub fn delete_server(&self, id: &str) -> Result<(), String> {
        let mut cfg = self.load();
        cfg.servers.retain(|s| s.id != id);
        if cfg.active_server_id == id {
            cfg.active_server_id = cfg
                .servers
                .first()
                .map(|s| s.id.clone())
                .unwrap_or_default();
        }
        self.save(&cfg)
    }

    #[allow(dead_code)]
    pub fn path(&self) -> &Path {
        &self.path
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn url_validation_enforces_https_except_loopback() {
        assert_eq!(
            normalize_and_validate_url("echobox.example.com/").unwrap(),
            "https://echobox.example.com"
        );
        assert_eq!(
            normalize_and_validate_url("https://notes.example.com:8443/").unwrap(),
            "https://notes.example.com:8443"
        );
        assert_eq!(
            normalize_and_validate_url("127.0.0.1:8000").unwrap(),
            "http://127.0.0.1:8000"
        );
        assert_eq!(
            normalize_and_validate_url("http://localhost:8000/").unwrap(),
            "http://localhost:8000"
        );
        assert!(normalize_and_validate_url("http://remote.example.com:8000").is_err());
        assert!(normalize_and_validate_url("https://example.invalid:8000").is_err());
        assert!(normalize_and_validate_url("https://notes.example.com/?k=1").is_err());
        assert!(normalize_and_validate_url("https://notes.example.com/#top").is_err());
        assert!(normalize_and_validate_url("").is_err());
    }

    #[test]
    fn same_origin_matches_strictly() {
        assert!(same_origin(
            "https://notes.example.com",
            "https://notes.example.com/"
        ));
        assert!(same_origin(
            "http://127.0.0.1:8000",
            "http://127.0.0.1:8000/?tab=feed"
        ));
        assert!(!same_origin(
            "https://notes.example.com",
            "https://evil.example.com/"
        ));
        assert!(!same_origin(
            "https://notes.example.com",
            "http://notes.example.com/"
        ));
        assert!(!same_origin(
            "https://notes.example.com:8000",
            "https://notes.example.com:9000/"
        ));
    }

    #[test]
    fn dpapi_and_config_store_roundtrip() {
        let tmp = std::env::temp_dir().join(format!(
            "echobox-desktop-test-{}.json",
            std::process::id()
        ));
        let _ = fs::remove_file(&tmp);
        let store = ConfigStore::new(tmp.clone());

        let saved = store
            .upsert_and_activate("My Server", "https://notes.example.com", "demo-sync-value-123")
            .unwrap();
        assert!(!saved.encrypted_token.contains("demo-sync-value-123"));

        let (active, plain) = store.active_credentials().unwrap();
        assert_eq!(active.base_url, "https://notes.example.com");
        assert_eq!(plain, "demo-sync-value-123");

        // Updating name with empty token preserves existing encrypted token
        store
            .upsert_and_activate("Renamed", "https://notes.example.com", "")
            .unwrap();
        let (active2, plain2) = store.active_credentials().unwrap();
        assert_eq!(active2.name, "Renamed");
        assert_eq!(plain2, "demo-sync-value-123");

        store.delete_server(&active2.id).unwrap();
        assert!(store.active_credentials().is_none());
        let _ = fs::remove_file(&tmp);
    }

    #[test]
    fn parse_env_extracts_port_and_rejects_placeholders() {
        let sample = "# comment\nPORT=8088\nACCESS_TOKEN=real-demo-value-9999\n";
        let (p, t) = parse_env_file_content(sample).unwrap();
        assert_eq!(p, 8088);
        assert_eq!(t, "real-demo-value-9999");

        let bad = "PORT=8000\nACCESS_TOKEN=change-me-to-a-strong-random-token\n";
        assert!(parse_env_file_content(bad).is_err());
    }
}
