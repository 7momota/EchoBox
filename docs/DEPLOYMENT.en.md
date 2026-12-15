# EchoBox Self-Hosting, HTTPS, Backup & Operations Guide

> [简体中文](DEPLOYMENT.md) · [Back to README](../README.en.md)

This guide covers deploying EchoBox on your own VPS, NAS, or workstation—including **one-command setup, secret generation, HTTPS reverse proxy configuration, backup & restore, safe upgrades, and troubleshooting**.

---

## 1. Prerequisites

| Mode | Requirements | Best For |
| --- | --- | --- |
| **Docker Compose (Recommended)** | Git, Docker Engine or Docker Desktop, Docker Compose v2 (`docker compose version`) | Production self-hosting on Linux VPS, NAS, macOS, or Windows |
| **Local Python Mode** | Git, Python 3.12+ | Local evaluation or development without Docker |

Recommended hardware:
- Backend + SQLite FTS5 only: 1 vCPU, 1 GB RAM, 2 GB free disk space.
- With Playwright enabled (for JS-heavy pages): 2 vCPU, 2 GB RAM recommended (browser idles out and frees RAM automatically after 60 seconds). Pass `--skip-playwright` / `-SkipPlaywright` on constrained hosts.

---

## 2. One-Command Quick Start (Fresh Environment)

### Linux / macOS (Docker Compose)

```bash
git clone https://github.com/7momota/EchoBox.git
cd EchoBox
chmod +x scripts/setup.sh
./scripts/setup.sh
```

### Windows PowerShell (Docker Desktop / Compose v2)

```powershell
git clone https://github.com/7momota/EchoBox.git
cd EchoBox
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

### Without Docker (Local Python 3.12+)

```bash
# Linux / macOS
./scripts/setup.sh --mode local
```

```powershell
# Windows PowerShell
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Mode local
```

### What the Setup Script Does

1. **Environment & Port Checks**: Verifies Docker & Compose v2 (or Python 3.12+) and confirms `127.0.0.1:${PORT}` is not occupied by an unrelated service.
2. **Secure First-Run Secret Generation**:
   - Creates `.env` from `.env.example` **only when `.env` does not exist**, generating independent cryptographically random 32-byte hex values for `ACCESS_TOKEN` and `APP_SECRET`.
   - Locks down file permissions (`chmod 600` on Unix; user-only NTFS ACL via `icacls` on Windows).
   - Displays the first-time `ACCESS_TOKEN` once on the terminal without writing it to log files or command history.
   - **Blocks template defaults**: Refuses to start if `ACCESS_TOKEN` or `APP_SECRET` still holds an example/dev placeholder.
3. **Idempotent Re-Runs**:
   - Detects existing `.env` and `data/echobox.db`, preserving all secrets, settings, and records without resetting volumes or re-printing secrets.
4. **Build & Health Wait**: Review [backup and mount permissions](../SECURITY.md) before upgrading. The Linux script checks data access as a non-root user before replacing a container. The installer starts the container or local `uvicorn` and polls `http://127.0.0.1:8000/health` until `{"status":"ok",...}` is returned.

### Verify Deployment

```bash
curl -s http://127.0.0.1:8000/health
```

A JSON response containing `"status":"ok"` and `"version":"4.4.1"` confirms the backend is live. Open `http://127.0.0.1:8000/` in a browser **on the same host** and sign in with your `ACCESS_TOKEN`.

---

## 3. Trusted HTTPS Reverse Proxy (Required for Android)

> [!IMPORTANT]
> Docker Compose binds exclusively to `127.0.0.1:8000` (loopback only).
> **On an Android phone, `127.0.0.1` refers to the phone itself, not your server.**
> The EchoBox Android client enforces strict system-trusted **HTTPS** (no insecure certificate bypass). Configure a domain with a valid TLS certificate before connecting the mobile app.

### Option A: Caddy (Automatic Let's Encrypt TLS — Recommended)

Reference template: [deploy/Caddyfile.example](../deploy/Caddyfile.example)

```caddyfile
echobox.yourdomain.com {
    handle /WW_verify_*.txt {
        root * /srv/wecom-verify
        file_server
    }
    handle {
        reverse_proxy 127.0.0.1:8000
    }
}
```

Reload Caddy and verify from outside:

```bash
curl -fsS https://echobox.yourdomain.com/health
```

### Option B: Nginx + Certbot

Reference template: [deploy/nginx.conf.example](../deploy/nginx.conf.example)

Key directives to keep:
- `client_max_body_size 25M;` (for high-resolution screenshots and attachments)
- `Host`, `X-Real-IP`, `X-Forwarded-For`, and `X-Forwarded-Proto` proxy headers
- `proxy_read_timeout 120s;` (for SSE live updates and longer parsing jobs)

### Production Edge Hardening

When serving behind a public HTTPS gateway, enable edge hardening in `.env` and restart:

```env
ECHOBOX_EDGE=true
```

With `ECHOBOX_EDGE=true`:
- Unauthenticated `/docs` and `/openapi.json` are disabled;
- Unauthenticated external `/health` returns only minimal fields (`status`, `version`, `ui_hash`);
- Public access to the self-hosted OTA upload endpoint is blocked;
- Startup fails fast if `ACCESS_TOKEN` or `APP_SECRET` still uses any default/template value.

---

## 4. Optional BYOK AI Models & WeCom

### Optional BYOK (Bring Your Own Key) LLMs

EchoBox works **without any LLM API key** for bookmarking, full-text search, active recall, long-term inquiries, and local evidence checks. To enable AI summaries, vision OCR, or counter-argument critique:

1. **Recommended (Live in Settings)**: Sign in and open **Settings → Model Configuration** to set an OpenAI-compatible `Base URL`, `API Key`, and model name. Keys are encrypted with Fernet (derived from `APP_SECRET`) inside `data/echobox.db`.
2. **Optional (`.env` defaults)**: Populate `DEFAULT_LLM_API_KEY`, `DEFAULT_LLM_BASE_URL`, and `DEFAULT_LLM_MODEL`.

### Optional WeCom Inbox

To forward messages, screenshots, and link cards silently from personal WeChat, follow [docs/wecom-setup-guide.md](wecom-setup-guide.md) (Chinese). Leave all `WECOM_*` variables blank if unused.

---

## 5. Backup, Upgrade, Restore & Rollback

> [!CAUTION]
> **Never lose or rotate `APP_SECRET` unexpectedly.** Encrypted LLM keys and platform cookies in SQLite depend on `APP_SECRET`. Always back up `.env` (stored securely offline) alongside `./data`.

### Backups

Because EchoBox runs SQLite in WAL mode, avoid copying only `echobox.db` while live without WAL checkpointing:

1. **Online consistent backup (zero downtime)**: Use **Settings → Data Backup** in the UI, or run SQLite's online backup API:
   ```bash
   mkdir -p backups/$(date +%F)
   docker compose exec -T echobox python -c \
     "import sqlite3; s=sqlite3.connect('/app/data/echobox.db'); d=sqlite3.connect('/app/data/echobox-backup.db'); s.backup(d); d.close(); s.close()"
   cp data/echobox-backup.db backups/$(date +%F)/echobox.db
   rm -f data/echobox-backup.db
   tar -czf backups/$(date +%F)/media.tar.gz -C data media
   ```
2. **Offline archive (simplest full snapshot)**:
   ```bash
   docker compose stop echobox
   tar -czf echobox-data-$(date +%F).tar.gz data/
   docker compose start echobox
   ```

### Upgrading

```bash
# 1. Back up first (see above)
# 2. Pull latest release commits
git pull --ff-only origin main
# 3. Re-run setup (preserves existing .env and data/)
./scripts/setup.sh
```

Verify after upgrade:

```bash
curl -fsS http://127.0.0.1:8000/health
docker compose logs --tail=30 echobox
```

### Restore & Rollback

```bash
# 1. Stop container
docker compose stop echobox
# 2. Checkout the previous known-good tag (e.g. v4.4.0)
git checkout v4.4.0
# 3. Restore data/ and original .env if needed
#    mv data data.broken && tar -xzf echobox-data-YYYY-MM-DD.tar.gz
# 4. Rebuild and start
docker compose up -d --build
curl -fsS http://127.0.0.1:8000/health
```

---

## 6. Troubleshooting

| Symptom | Diagnostics & Fix |
| --- | --- |
| **Port already in use** | Check with `ss -ltnp \| grep 8000` (Windows: `Get-NetTCPConnection -LocalPort 8000`), or run `./scripts/setup.sh --port 8080`. |
| **Low disk space / build failure** | Inspect `df -h` and `docker system df`; run `docker builder prune`; pass `--skip-playwright` on small instances. |
| **`/health` timeout** | Inspect `docker compose logs --tail=80 echobox` for placeholder credentials, permission issues, or slow network downloads. |
| **Running an isolated second instance** | Use a separate directory and custom identifiers so you never collide with `echobox-backend`: `./scripts/setup.sh --project-name echobox-test --container-name echobox-test --port 18000`. |
| **Slow PyPI / Playwright downloads** | `PIP_INDEX_URL` applies to uv bootstrap. Locked dependencies require access to public PyPI files. Set `PLAYWRIGHT_DOWNLOAD_HOST` for Chromium downloads. |
| **Android app cannot connect** | Ensure you entered a public `https://yourdomain.com` URL (never `127.0.0.1`, never `http://`, never untrusted self-signed certs). Verify `https://yourdomain.com/health` in the phone's browser first. |
