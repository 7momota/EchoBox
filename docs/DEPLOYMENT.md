# EchoBox 自托管部署、HTTPS、备份与运维指南

> [English Version](DEPLOYMENT.en.md) · [返回首页](../README.md)

本指南面向希望在个人云服务器、NAS 或本机部署 EchoBox 的用户，覆盖**全新部署、安全初始化、HTTPS 反向代理、备份还原、平滑升级与常见排障**。

---

## 1. 环境准备

| 方式 | 必备依赖 | 推荐场景 |
| --- | --- | --- |
| **Docker Compose（推荐）** | Git、Docker Engine 或 Docker Desktop、Docker Compose v2 (`docker compose version`) | Linux VPS / 云服务器 / NAS / macOS / Windows 生产自托管 |
| **本地 Python 模式** | Git、Python 3.12+ | 无 Docker 环境的本机试用或开发调试 |

硬件建议：
- 仅运行后端 + SQLite FTS5：1 核 1 GB 内存、2 GB 可用磁盘即可稳定运行。
- 开启 Playwright（用于抓取小黑盒等强 JS 渲染页面）：建议 2 核 2 GB 内存（内置闲置 60 秒自动释放浏览器进程）。低配机器可通过 `--skip-playwright` / `-SkipPlaywright` 跳过安装 Chromium。

---

## 2. 一键部署（全新环境）

### Linux / macOS（Docker Compose）

```bash
git clone https://github.com/7momota/EchoBox.git
cd EchoBox
chmod +x scripts/setup.sh
./scripts/setup.sh
```

### Windows PowerShell（Docker Desktop / Compose v2）

```powershell
git clone https://github.com/7momota/EchoBox.git
cd EchoBox
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

### 无 Docker 环境（本机 Python 3.12+ 快速体验）

```bash
# Linux / macOS
./scripts/setup.sh --mode local
```

```powershell
# Windows PowerShell
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Mode local
```

### 一键脚本自动完成什么？

1. **检查环境与端口**：验证 Docker / Compose v2（或 Python 3.12+）可用，检测回环端口 `127.0.0.1:${PORT}` 是否被其他无关进程占用。
2. **安全生成凭据（仅首次）**：
   - 若目录内**不存在 `.env`**，自动从 `.env.example` 复制并调用密码学安全随机数（32 字节 Hex）分别生成独立的 `ACCESS_TOKEN` 与 `APP_SECRET`。
   - 自动收紧 `.env` 权限（Linux/macOS 为 `chmod 600`，Windows 为当前用户独占 NTFS ACL）。
   - 仅在首次创建 `.env` 时在终端显示一次 `ACCESS_TOKEN` 供管理员记录，**不写入日志或命令历史**。
   - **禁止模板占位值启动**：若检测到 `ACCESS_TOKEN` 或 `APP_SECRET` 仍是示例默认值，脚本与后端生产校验都会拒绝启动。
3. **重复执行幂等保护**：
   - 若目录内**已存在 `.env` 或 `data/echobox.db`**，脚本会完整保留原有密钥、配置与全部数据，不会覆盖 `.env`、不会清空数据卷，也不会再次在屏幕打印密钥。
4. **构建并等待就绪**：Linux 脚本先构建镜像、检查非 root 用户的数据权限，再启动容器。升级前请阅读[备份和挂载目录迁移](../SECURITY.md)。本地模式启动 `uvicorn`，轮询 `http://127.0.0.1:8000/health` 直到返回 `{"status":"ok",...}`。

### 验证成功标志

```bash
curl -s http://127.0.0.1:8000/health
```

返回包含 `"status":"ok"` 与当前版本号（例如 `"version":"4.4.1"`）即表示后端启动成功。在**同一台机器的浏览器**访问 `http://127.0.0.1:8000/` 并输入 `ACCESS_TOKEN` 即可登录。

---

## 3. 配置受信任 HTTPS（Android 客户端必备）

> [!IMPORTANT]
> Docker Compose 默认只将服务绑定在 `127.0.0.1:8000`（仅本机回环可访问）。
> **Android 手机上的 `127.0.0.1` 指向手机自身，而非你的服务器。**
> EchoBox Android 客户端强制要求经过系统信任 CA 签发的 **HTTPS** 地址（不提供跳过证书校验的开关），请在连接手机前配置好域名与 HTTPS 反向代理。

### 方式 A：Caddy（自动申请并续期 Let's Encrypt 证书，推荐）

参考模板：[deploy/Caddyfile.example](../deploy/Caddyfile.example)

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

配置完成后重载 Caddy 并验证外部 HTTPS 健康检查：

```bash
curl -fsS https://echobox.yourdomain.com/health
```

### 方式 B：Nginx + Certbot

参考模板：[deploy/nginx.conf.example](../deploy/nginx.conf.example)

重点核对：
- `client_max_body_size 25M;`（允许上传高清截图与附件）
- 正确转发 `Host`、`X-Real-IP`、`X-Forwarded-For`、`X-Forwarded-Proto`
- `proxy_read_timeout 120s;`（支持 SSE 实时流与较长解析任务）

### 反向代理上线安全建议

通过反代暴露到公网后，建议在 `.env` 中启用边缘保护模式并重启服务：

```env
ECHOBOX_EDGE=true
```

启用 `ECHOBOX_EDGE=true` 后：
- 关闭未鉴权的 `/docs` 与 `/openapi.json` 接口文档；
- 未鉴权的外网 `/health` 仅返回最小状态字段（`status` / `version` / `ui_hash`），不暴露队列或连接器内部信息；
- 禁止经公网访问应用内 OTA 发布接口；
- 若 `ACCESS_TOKEN` 或 `APP_SECRET` 仍为默认值，服务会直接拒绝启动。

---

## 4. 配置可选 AI 模型与企业微信

### 可选 BYOK（自带密钥）模型

EchoBox **无需配置任何 LLM 即可运行基础收藏、检索、主动回忆、长期问题与本地检查提示**。需要 AI 摘要、视觉读图或反方推演时，可在两个位置配置：

1. **推荐（Web / App 内热更新）**：登录后进入 **设置 → 模型配置**，填写兼容 OpenAI 接口的 `Base URL`、`API Key` 与模型名。密钥经 `APP_SECRET` 派生的 Fernet 加密后保存在 `data/echobox.db` 中。
2. **可选（`.env` 初始默认值）**：在 `.env` 中填写 `DEFAULT_LLM_API_KEY`、`DEFAULT_LLM_BASE_URL`、`DEFAULT_LLM_MODEL`。

### 可选企业微信入口

希望在个人微信中像「文件传输助手」一样静默转发收藏时，请参阅 [企业微信单人自建应用保姆教程](wecom-setup-guide.md)。不需要时留空全部 `WECOM_*` 变量即可。

---

## 5. 备份、升级、还原与回退

> [!CAUTION]
> **切勿删除或随意修改 `APP_SECRET`**。数据库中加密保存的 LLM API Key 与平台 Cookie 均由 `APP_SECRET` 派生密钥加密，修改后旧密文将无法解密。迁移或备份时必须将 `.env` 与 `./data` **成对妥善保管**。

### 安全备份

建议采用以下任一方式定期备份（SQLite WAL 模式下请勿仅复制 `.db` 单文件而遗漏 `-wal`/`-shm`）：

1. **热备份（无需停服）**：在 Web/App **设置 → 数据备份** 下载完整快照，或在宿主机使用 `sqlite3` 在线一致性备份：
   ```bash
   mkdir -p backups/$(date +%F)
   docker compose exec -T echobox python -c \
     "import sqlite3; s=sqlite3.connect('/app/data/echobox.db'); d=sqlite3.connect('/app/data/echobox-backup.db'); s.backup(d); d.close(); s.close()"
   cp data/echobox-backup.db backups/$(date +%F)/echobox.db
   rm -f data/echobox-backup.db
   tar -czf backups/$(date +%F)/media.tar.gz -C data media
   # 请将 .env 加密后单独离线保管，不要混入公开目录
   ```
2. **停服全量归档（最稳妥）**：
   ```bash
   docker compose stop echobox
   tar -czf echobox-data-$(date +%F).tar.gz data/
   docker compose start echobox
   ```

### 平滑升级

```bash
# 1. 先做一次备份（见上文）
# 2. 拉取最新代码
git pull --ff-only origin main
# 3. 复用一键脚本（自动保留 .env 与 data/）
./scripts/setup.sh
```

升级完成后核验：

```bash
curl -fsS http://127.0.0.1:8000/health
docker compose logs --tail=30 echobox
```

### 还原与版本回退

若升级后出现异常需要回退：

```bash
# 1. 停止当前容器
docker compose stop echobox
# 2. 切回上一个稳定提交或标签（例如 v4.4.0）
git checkout v4.4.0
# 3. 如需恢复数据库与图片，从备份还原 data/ 与原 .env
#    mv data data.broken && tar -xzf echobox-data-YYYY-MM-DD.tar.gz
# 4. 重新构建并启动
docker compose up -d --build
curl -fsS http://127.0.0.1:8000/health
```

---

## 6. 常见故障排查

| 现象 | 排查命令与解决办法 |
| --- | --- |
| **端口已被占用** | 执行 `ss -ltnp \| grep 8000`（Windows: `Get-NetTCPConnection -LocalPort 8000`）定位占用进程；或使用 `./scripts/setup.sh --port 8080` 改用空闲端口。 |
| **磁盘空间不足 / 构建失败** | 执行 `df -h` 与 `docker system df`；清理无用构建缓存 `docker builder prune`；若内存或磁盘偏小，使用 `./scripts/setup.sh --skip-playwright`。 |
| **容器启动但 `/health` 超时** | 执行 `docker compose logs --tail=80 echobox` 检查是否因 `.env` 中仍是占位密钥、文件权限或依赖下载超时导致。 |
| **需要隔离部署第二套实例** | 使用独立目录与参数避免与默认 `echobox-backend` 冲突：`./scripts/setup.sh --project-name echobox-test --container-name echobox-test --port 18000`。 |
| **国内网络拉取 PyPI / Playwright 较慢** | `PIP_INDEX_URL` 仅用于安装 uv。锁定依赖仍需访问公共 PyPI 文件源。浏览器下载可配置 `PLAYWRIGHT_DOWNLOAD_HOST`。 |
| **Android 客户端提示连不上服务器** | 确认填入的是 `https://你的域名`（非 `127.0.0.1`、非 `http://`、非自签名证书），并先在手机浏览器打开 `https://你的域名/health` 验证证书受系统信任。 |
