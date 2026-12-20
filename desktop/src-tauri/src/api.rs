//! HTTP client helpers for testing EchoBox connectivity and quick-capturing items.

use std::sync::OnceLock;
use std::time::Duration;

use serde::{Deserialize, Serialize};

use crate::config::{is_loopback_host, normalize_and_validate_url};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConnectionCheckResult {
    pub ok: bool,
    pub message: String,
    pub server_version: String,
    pub normalized_url: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct QuickIngestResult {
    pub ok: bool,
    pub item_id: String,
    pub deduplicated: bool,
    pub message: String,
}

fn shared_client(local_probe: bool) -> Result<&'static reqwest::Client, String> {
    static CLIENT: OnceLock<reqwest::Client> = OnceLock::new();
    static PROBE: OnceLock<reqwest::Client> = OnceLock::new();
    let pool = if local_probe { &PROBE } else { &CLIENT };
    if let Some(client) = pool.get() {
        return Ok(client);
    }
    let builder = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .user_agent(concat!("EchoBoxDesktop/", env!("CARGO_PKG_VERSION")));
    let builder = if local_probe {
        builder.no_proxy().timeout(Duration::from_millis(500))
    } else {
        builder
            .connect_timeout(Duration::from_secs(10))
            .timeout(Duration::from_secs(30))
    };
    let client = builder
        .build()
        .map_err(|e| format!("初始化网络客户端失败: {e}"))?;
    Ok(pool.get_or_init(|| client))
}

fn local_version(health: &serde_json::Value) -> Option<String> {
    let version = health.get("version")?.as_str()?;
    if health.get("status")? != "ok"
        || health.get("ui_hash")?.as_str()?.is_empty()
        || version.len() > 24
        || version.split('.').count() != 3
        || !version.split('.').all(|part| part.parse::<u32>().is_ok())
    {
        return None;
    }
    Some(version.to_owned())
}

pub async fn probe_local_server() -> Option<String> {
    let response = shared_client(true)
        .ok()?
        .get("http://127.0.0.1:8000/health")
        .send()
        .await
        .ok()?;
    if !response.status().is_success()
        || response.content_length().is_some_and(|len| len > 8192)
    {
        return None;
    }
    let body = response.bytes().await.ok()?;
    if body.len() > 8192 {
        return None;
    }
    local_version(&serde_json::from_slice(&body).ok()?)
}

pub async fn test_connection(raw_url: &str, token: &str) -> ConnectionCheckResult {
    let normalized = match normalize_and_validate_url(raw_url) {
        Ok(u) => u,
        Err(msg) => {
            return ConnectionCheckResult {
                ok: false,
                message: msg,
                server_version: String::new(),
                normalized_url: raw_url.trim().to_string(),
            }
        }
    };

    let client = match shared_client(false) {
        Ok(c) => c,
        Err(msg) => {
            return ConnectionCheckResult {
                ok: false,
                message: msg,
                server_version: String::new(),
                normalized_url: normalized,
            }
        }
    };

    let health_url = format!("{normalized}/health");
    let health_resp = match client.get(&health_url).send().await {
        Ok(r) => r,
        Err(e) => {
            let hint = if e.is_connect() {
                "无法连接服务器，请检查地址、端口或防火墙"
            } else if e.is_timeout() {
                "连接服务器超时，请检查网络"
            } else {
                "连接或 TLS 证书校验失败，请确认使用受信任的 HTTPS 证书"
            };
            return ConnectionCheckResult {
                ok: false,
                message: format!("{hint} ({e})"),
                server_version: String::new(),
                normalized_url: normalized,
            };
        }
    };

    if !health_resp.status().is_success() {
        return ConnectionCheckResult {
            ok: false,
            message: format!("健康检查失败（HTTP {}）", health_resp.status().as_u16()),
            server_version: String::new(),
            normalized_url: normalized,
        };
    }

    let health_json: serde_json::Value = health_resp.json().await.unwrap_or_default();
    let version = health_json
        .get("version")
        .and_then(|v| v.as_str())
        .unwrap_or("unknown")
        .to_string();

    let clean_tok = token.trim();
    if clean_tok.is_empty() {
        return ConnectionCheckResult {
            ok: false,
            message: format!("已连通 EchoBox v{version}，请填入 ACCESS_TOKEN 完成鉴权"),
            server_version: version,
            normalized_url: normalized,
        };
    }

    let auth_url = format!("{normalized}/api/v1/settings");
    match client
        .get(&auth_url)
        .header("Authorization", format!("Bearer {clean_tok}"))
        .send()
        .await
    {
        Ok(r) if r.status().is_success() => {
            let is_local = url::Url::parse(&normalized)
                .ok()
                .and_then(|u| u.host_str().map(is_loopback_host))
                .unwrap_or(false);
            let sync_note = if is_local {
                "本机服务连接成功！若要与手机实时同步，请配好 HTTPS 域名并在手机与电脑填写同一地址。"
            } else {
                "连接与鉴权通过！电脑与手机使用同一服务器地址时，收藏、研读与待办自动实时同步。"
            };
            ConnectionCheckResult {
                ok: true,
                message: format!("EchoBox v{version} · {sync_note}"),
                server_version: version,
                normalized_url: normalized,
            }
        }
        Ok(r) if r.status().as_u16() == 401 => ConnectionCheckResult {
            ok: false,
            message: format!("已连通 EchoBox v{version}，但 ACCESS_TOKEN 不正确"),
            server_version: version,
            normalized_url: normalized,
        },
        Ok(r) => ConnectionCheckResult {
            ok: false,
            message: format!("认证接口异常（HTTP {}）", r.status().as_u16()),
            server_version: version,
            normalized_url: normalized,
        },
        Err(e) => ConnectionCheckResult {
            ok: false,
            message: format!("鉴权请求失败: {e}"),
            server_version: version,
            normalized_url: normalized,
        },
    }
}

pub async fn quick_ingest(
    base_url: &str,
    token: &str,
    raw_text: &str,
    user_note: &str,
) -> QuickIngestResult {
    let text = raw_text.trim();
    if text.is_empty() {
        return QuickIngestResult {
            ok: false,
            item_id: String::new(),
            deduplicated: false,
            message: "请输入要收藏的链接或文字内容".to_string(),
        };
    }
    let clean_url = match normalize_and_validate_url(base_url) {
        Ok(u) => u,
        Err(msg) => {
            return QuickIngestResult {
                ok: false,
                item_id: String::new(),
                deduplicated: false,
                message: msg,
            }
        }
    };
    let client = match shared_client(false) {
        Ok(c) => c,
        Err(msg) => {
            return QuickIngestResult {
                ok: false,
                item_id: String::new(),
                deduplicated: false,
                message: msg,
            }
        }
    };

    let mut payload = serde_json::json!({
        "connector": "desktop_quick",
        "raw_text": text,
    });
    if !user_note.trim().is_empty() {
        payload["user_note"] = serde_json::Value::String(user_note.trim().to_string());
    }

    let endpoint = format!("{clean_url}/api/v1/ingest");
    match client
        .post(&endpoint)
        .header("Authorization", format!("Bearer {}", token.trim()))
        .json(&payload)
        .send()
        .await
    {
        Ok(resp) if resp.status().is_success() => {
            let body: serde_json::Value = resp.json().await.unwrap_or_default();
            let item_id = body
                .get("item_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let deduplicated = body
                .get("deduplicated")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let msg = if deduplicated {
                "该内容已在资料库中（已自动去重并同步）"
            } else {
                "已收藏并同步到你的 EchoBox（手机端立即可见）"
            };
            QuickIngestResult {
                ok: true,
                item_id,
                deduplicated,
                message: msg.to_string(),
            }
        }
        Ok(resp) => {
            let status = resp.status().as_u16();
            let msg = if status == 401 {
                "鉴权失败（401），请检查服务器设置中的 ACCESS_TOKEN".to_string()
            } else {
                format!("投递失败（HTTP {status}）")
            };
            QuickIngestResult {
                ok: false,
                item_id: String::new(),
                deduplicated: false,
                message: msg,
            }
        }
        Err(e) => QuickIngestResult {
            ok: false,
            item_id: String::new(),
            deduplicated: false,
            message: format!("网络请求失败: {e}"),
        },
    }
}

pub async fn claim_pair_code(raw_url: &str, raw_code: &str) -> Result<(String, String), String> {
    let normalized = normalize_and_validate_url(raw_url)?;
    let code = raw_code.trim().replace('-', "").to_ascii_uppercase();
    if code.len() != 8 || !code.bytes().all(|c| c.is_ascii_alphanumeric()) {
        return Err("请填写手机或网页端生成的 8 位配对码（例如 K7M9-P2QX）".to_string());
    }
    let client = shared_client(false)?;
    let endpoint = format!("{normalized}/api/v1/settings/pair/claim");
    let resp = client
        .post(&endpoint)
        .json(&serde_json::json!({ "code": code, "label": "EchoBox Desktop" }))
        .send()
        .await
        .map_err(|e| format!("无法连接服务器进行配对: {e}"))?;
    if !resp.status().is_success() {
        let detail = resp
            .json::<serde_json::Value>()
            .await
            .ok()
            .and_then(|v| {
                v.get("detail")
                    .and_then(|d| d.as_str())
                    .map(|s| s.to_string())
            })
            .unwrap_or_else(|| "配对码无效或已过期，请在手机/网页端重新生成".to_string());
        return Err(detail);
    }
    let body: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "服务器返回了无效的配对响应".to_string())?;
    let tok = body
        .get("access_token")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "配对成功但未返回有效访问密钥".to_string())?;
    Ok((normalized, tok))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn probe_requires_echobox_health_fields() {
        let mut health = serde_json::json!({"status":"ok", "version":"4.4.1"});
        assert_eq!(local_version(&health), None);
        health["ui_hash"] = serde_json::json!("demo");
        assert_eq!(local_version(&health).as_deref(), Some("4.4.1"));
        health["status"] = serde_json::json!("error");
        assert_eq!(local_version(&health), None);
    }

    #[test]
    fn clients_reuse_separate_pools() {
        let normal = shared_client(false).unwrap();
        assert!(std::ptr::eq(normal, shared_client(false).unwrap()));
        assert!(!std::ptr::eq(normal, shared_client(true).unwrap()));
    }
}
