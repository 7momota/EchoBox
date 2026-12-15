<div align="center">
  <img src="docs/assets/logo.svg" alt="EchoBox Logo" width="84" height="84" />
  <h1>EchoBox</h1>
  <p><strong>私人 AI 情报管理与知识消化助手</strong></p>
  <p>收藏一篇文章之后，先试着复述，再对照原文。围绕一个问题积累证据，记录什么会改变你的判断。</p>

  <p>
    <strong>简体中文</strong> · <a href="README.en.md">English</a> · <a href="CHANGELOG.md">更新记录</a> · <a href="SECURITY.md">升级与安全</a> · <a href="CONTRIBUTING.md">参与贡献</a>
  </p>

  <p>
    <a href="https://github.com/7momota/EchoBox/releases/latest">
      <img src="https://img.shields.io/github/v/release/7momota/EchoBox?display_name=tag&color=1A73E8&label=Release" alt="Latest Release" />
    </a>
    <a href="https://github.com/7momota/EchoBox/actions/workflows/ci.yml">
      <img src="https://github.com/7momota/EchoBox/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI Status" />
    </a>
    <a href="LICENSE">
      <img src="https://img.shields.io/badge/License-MIT-22C55E.svg" alt="MIT License" />
    </a>
    <img src="https://img.shields.io/badge/Android-8.0%2B-3DDC84?logo=android&logoColor=white" alt="Android 8.0+" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/MCP-%2Fmcp%20Ready-8B64E8" alt="MCP Ready" />
  </p>

  <p>
    <a href="https://github.com/7momota/EchoBox/releases/latest"><strong>📥 下载 Android / Windows 客户端</strong></a>
    &nbsp;·&nbsp;
    <a href="#quick-start"><strong>🚀 一键部署</strong></a>
    &nbsp;·&nbsp;
    <a href="#screenshots"><strong>🖼️ 查看截图</strong></a>
    &nbsp;·&nbsp;
    <a href="docs/GUIDE.md"><strong>📖 使用指南</strong></a>
  </p>

  <br />

  <p>
    <img src="docs/screenshots/home.png" alt="EchoBox 收件箱与今日研读" width="310" />
    &nbsp;&nbsp;
    <img src="docs/screenshots/overlap.png" alt="长期问题中相似摘录与相反立场对照" width="310" />
  </p>
  <sub>左：收件箱与今日研读入口　｜　右：长期问题中的相似摘录与相反立场对照（均为隔离演示数据）</sub>
</div>

---

## 为什么做 EchoBox？用一个问题串起完整流程

大多数“稍后阅读”工具只帮你把链接存下来，却很难帮你消化。EchoBox 围绕**主动回忆**与**长期问题证据追踪**设计。以一个具体问题为例：

> **「同样复习 20 分钟，先回忆再核对，比反复重读记得更久吗？」**

1. **无打断收集**：在 Android 任意 App 点击「系统分享 → 收藏到 EchoBox」弹出轻量原生半屏卡片，顺手敲一句批注发完即退；也可通过 Web 收件箱或可选企业微信转发文字、链接、截图与文档。
2. **先回忆，再核对**：首页 **今日研读** 每天精选收藏，先隐藏原文让你用自己的话复述，再展开原文与摘要对照并自评；收件箱批量选中两篇即可开启 **两篇对读**，所有记录沉淀在可检索的 **研读本** 中。
3. **建立长期问题**：点 **长期问题** 写下想弄清的问题与 1–6 个关键词，系统仅在**本地资料库**内自动匹配线索，不会向外部网站发起搜索。
4. **分清原文、摘要与同源转述**：在 **线索与依据** 中逐条标记 **支持 / 反对 / 待核**；若相反立场出现高度相似的摘录，本机直接给出并排对照提示，帮你核查是否转引自同一来源。
5. **反方推演与逐字引文核对**：写判断时，本机先给出证据缺口提示；需要 AI 协助找盲点时，手动勾选 1–6 段摘录发起 **AI 反方推演**，模型返回的引文会逐条与所选原文核对，未配置模型或校验未通过时自动回退本地提示。
6. **记录判断与七天回访**：写下当前结论、**能推翻它的条件**和下一步验证行动（可选生成待办），设定 1 / 3 / 7 / 14 / 30 / 90 天回访周期，在 **时间线** 中回看每次观念变化。
7. **待办保护与断网自测**：在 **待办** 中点 **保留** 可防止重新分析覆盖有用建议，被替换的 AI 建议可在 **待办 → 找回** 按出处恢复；Android 断网后可在 **离线阅读** 里使用加密本地缓存进行标题回忆自测。

完整图文演练请参阅 [4.4.1 使用指南](docs/GUIDE.md)。

---

<a id="quick-start"></a>
## 下载与一键部署

### 1. Android 客户端（正式版）

| 项目 | 说明 |
| --- | --- |
| **下载入口** | [GitHub Releases 最新正式版](https://github.com/7momota/EchoBox/releases/latest)（含 `EchoBox-v4.4.1.apk` 与 `.sha256` 校验文件） |
| **包名与系统要求** | `com.echobox.app` · Android 8.0（API 26）及以上 |
| **连接方式** | 首次打开引导填入你自己的**受信任 HTTPS 服务器地址**，支持直接用电脑/网页生成的 **8 位一次性配对码**一键获取密钥（或手填 `ACCESS_TOKEN`），强制 HTTPS 校验 |
| **校验下载包** | Linux/macOS：`sha256sum -c EchoBox-v4.4.1.apk.sha256`；Windows：`Get-FileHash EchoBox-v4.4.1.apk -Algorithm SHA256` |

> [!NOTE]
> 公开正式版不包含任何默认云端服务器（示例地址为 `https://example.invalid:8000`）。已有旧版若保存了自定义 HTTP 地址，升级后会保留供手动修改为 HTTPS。

### 2. Windows 桌面客户端（免安装绿色便携版 · 与手机实时同步）

| 项目 | 说明 |
| --- | --- |
| **下载入口** | [GitHub Releases 最新正式版](https://github.com/7momota/EchoBox/releases/latest)（`EchoBox-Desktop-v4.4.1-windows-x64.zip` 及 `.sha256`） |
| **系统要求** | Windows 10 / 11 (x64)，基于原生 WebView2，**解压双击 `EchoBox.exe` 即用**（无需装 Python / Node） |
| **与手机实时同步** | 支持 **8 位一次性配对码**（手机/网页「设置 → 生成配对码」）、**拖拽导入本机 `.env`** 或手动填入 `ACCESS_TOKEN`，收藏、研读、长期问题与待办实时双向同步 |
| **原生效率特性** | 全局快捷键 `Ctrl+Shift+E` 呼出悬浮速记与剪贴板一键收藏、系统托盘驻留、多服务器切换、免管理员开机自启、Windows DPAPI 本机加密存储凭据 |

### 3. 一键自托管后端（推荐 Docker Compose）

**依赖要求**：Git、Docker Engine 或 Docker Desktop、Docker Compose v2（`docker compose version`）。

#### Linux / macOS

```bash
git clone https://github.com/7momota/EchoBox.git
cd EchoBox
chmod +x scripts/setup.sh
./scripts/setup.sh
```

#### Windows PowerShell

```powershell
git clone https://github.com/7momota/EchoBox.git
cd EchoBox
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

> 无 Docker 环境可使用本机 Python 3.12+ 快速体验：`./scripts/setup.sh --mode local`（Linux/macOS）或 `.\scripts\setup.ps1 -Mode local`（Windows）。

**从旧版升级**请先备份 `data/` 和 `.env`。当前源码默认使用非 root 容器，旧挂载目录需满足[权限要求](SECURITY.md)。新配对的设备可以在「设置 → 管理设备」中单独撤销。

**首次启动自动完成**：
- 仅在缺少 `.env` 时从模板创建，用密码学安全随机数分别生成独立的 `ACCESS_TOKEN` 与 `APP_SECRET`，收紧 `.env` 文件权限（`600` / 当前用户 NTFS ACL），并在终端显示一次首次登录密钥（不写入日志）；
- 拒绝模板占位值进入部署；重复执行自动保留原有 `.env` 密钥、配置与 `data/` 中的数据，不重置数据库；
- 自动构建镜像并等待 `/health` 健康检查通过。

**成功标志**：

```bash
curl -s http://127.0.0.1:8000/health
# 返回包含 "status":"ok" 与 "version":"4.4.1" 即部署成功
```

### 4. 配置 HTTPS 反向代理（供 Android 手机与 PC 远程同步访问）

Docker Compose 默认仅监听本机回环地址 `127.0.0.1:8000`。**手机上的 `127.0.0.1` 指向手机自身**，供 Android 客户端或远程浏览器访问时，请使用 [Caddy](deploy/Caddyfile.example) 或 [Nginx](deploy/nginx.conf.example) 配置受信任 HTTPS 域名，并在 `.env` 中开启 `ECHOBOX_EDGE=true`。

完整的 HTTPS 配置、数据备份、平滑升级、还原回退与故障排查请参阅 [**部署与运维指南 (docs/DEPLOYMENT.md)**](docs/DEPLOYMENT.md)。

---

<a id="privacy"></a>
## AI 边界与数据主权说明

EchoBox 坚持**数据留在本机/自有服务器**与**可选 BYOK（自带 API Key）模型**原则：

| 场景 | 发送到外部模型的内容 | 未配置模型 / 超时 / 断网时的行为 |
| --- | --- | --- |
| **基础收藏、FTS5 检索、长期问题匹配、相似摘录对照** | **不发送任何外部请求** | 全部在你的服务器本地运行 |
| **自动摘要 / 视觉读图 / 待办提取**（可选） | 对应单条收藏的正文或压缩截图 | 保留原文、标题、基础卡片与手动编辑能力 |
| **长期问题 AI 反方推演**（可选） | **仅限**你手动勾选的 1–6 段摘录、摘录类型（原文/摘要）、立场标签与问题文本；**不附带**个人批注、历史判断或聊天记录 | 自动回退为本机确定性证据缺口检查提示 |
| **Android 离线阅读与自测** | **不联网、不调用模型** | 读取本机加密缓存的最近收藏摘要与待办 |

- API Key 与平台 Cookie 使用由 `APP_SECRET` 派生的 Fernet 加密存储在你的 SQLite 数据库中；
- Android 客户端使用 `EncryptedSharedPreferences` 加密保存服务器地址与 `ACCESS_TOKEN`，支持指纹/人脸应用锁与敏感页防截屏；
- 系统发送外部模型前会对常见链接、邮箱和密钥格式尝试脱敏，但**无法识别所有个人信息**，勾选发送前请先人工核对摘录内容。

---

<a id="capabilities"></a>
## 平台与能力对照

| 能力 | Android 原生客户端 | Web / PWA 控制台 | 说明 |
| --- | :---: | :---: | --- |
| 今日研读（先回忆再核对）& 两篇对读 | ✅ | ✅ | 共用服务端状态与研读本时间线 |
| 长期问题、立场标记、相似摘录对照、判断时间线 | ✅ | ✅ | 本地计算相似摘录，可选 AI 反方推演 |
| AI 待办保护（保留）与被替换待办找回 | ✅ | ✅ | 保留最近 100 条被替换建议并附出处 |
| 系统分享半屏浮窗 / 桌面待办小组件 / 快捷磁贴 | ✅ | — | 原生 Kotlin 实现，秒弹不打断浏览 |
| 断网加密缓存阅读与标题回忆自测 / 离线续传队列 | ✅ | — | 原生无脚本面板 + WorkManager 自动续传 |
| 生物识别应用锁 & 一键内置登录同步平台 Cookie | ✅ | — | 密钥经 Android Keystore 加密存储 |
| 语音速记 & 摘要朗读（TTS） | ✅ | 浏览器支持 | 原生录音失败自动进离线队列 |
| 多平台解析器（文字/截图/小黑盒/B站/通用网页/PDF/DOCX） | ✅ | ✅ | 服务端异步队列 + 优雅降级 |
| 原生 MCP 服务端 (`/mcp`) & 可选企业微信静默转发 | 服务端能力 | 服务端能力 | Streamable HTTP MCP，供外部 AI 客户端检索 |

---

<a id="architecture"></a>
## 系统架构

```mermaid
flowchart LR
    subgraph Clients["客户端与入口"]
        AND["Android 原生客户端\nKotlin · 分享浮窗 · 离线自测"]
        WEB["Web / PWA 控制台\n桌面与移动端自适应"]
        WECOM["企业微信（可选）\n自建应用 / 微信客服配对"]
        MCP["外部 AI 客户端（可选）\nStreamable HTTP /mcp"]
    end

    subgraph Edge["安全边界"]
        TLS["Caddy / Nginx\n受信任 HTTPS 反向代理"]
    end

    subgraph Server["EchoBox 后端（Python 3.12 · FastAPI）"]
        API["API / Webhooks / MCP\nCSP · Bearer 鉴权 · 边缘防护"]
        PIPE["Connectors → Parsers → QueueWorker\n文字 · 截图 · B站 · 小黑盒 · 网页 · 文档"]
        STUDY["Study & Inquiry 引擎\n主动回忆 · 相似摘录 · 引文校验 · 待办找回"]
        DB[("SQLite WAL + FTS5\nFernet 密钥库 · ./data/media")]
    end

    LLM["可选 BYOK 模型\nOpenAI 兼容接口（文本/视觉）"]

    AND & WEB & WECOM & MCP --> TLS --> API
    API --> PIPE --> DB
    API --> STUDY --> DB
    PIPE -. "可选摘要/读图" .-> LLM
    STUDY -. "仅发送勾选的 1–6 段" .-> LLM
```

---

<a id="screenshots"></a>
## 真实界面截图

> 以下所有截图均采自隔离演示环境的虚构数据，展示桌面与移动端真实渲染效果。

<p align="center">
  <img src="docs/screenshots/question.png" alt="新建长期问题与关键词" width="230" />
  &nbsp;
  <img src="docs/screenshots/judgment.png" alt="选择可发给模型的摘录并写下判断" width="230" />
  &nbsp;
  <img src="docs/screenshots/trajectory.png" alt="判断时间线与当时的依据快照" width="230" />
  &nbsp;
  <img src="docs/screenshots/recall.png" alt="主动回忆练习先复述再对照" width="230" />
</p>
<p align="center">
  <sub>从左至右：① 创建长期问题 → ② 勾选摘录与写下判断 → ③ 判断演进时间线 → ④ 主动回忆先复述再核对</sub>
</p>

<details>
<summary><strong>展开更多截图（暗色模式 · 待办找回 · Android 离线自测 · 桌面宽屏）</strong></summary>

<br />

<p align="center">
  <img src="docs/screenshots/night-evidence.png" alt="暗色主题长期问题线索与上次判断" width="250" />
  &nbsp;&nbsp;
  <img src="docs/screenshots/recover.png" alt="待办找回列表按来源核对" width="250" />
  &nbsp;&nbsp;
  <img src="docs/screenshots/offline.png" alt="Android 飞行模式离线回忆自测" width="250" />
</p>
<p align="center">
  <sub>暗色主题证据页　｜　待办找回（按来源核对）　｜　Android 飞行模式原生离线自测</sub>
</p>

<p align="center">
  <img src="docs/screenshots/desktop.png" alt="EchoBox 桌面端 1366px 宽屏收件箱" width="760" />
</p>
<p align="center">
  <sub>桌面端宽屏布局（1366×900）</sub>
</p>

</details>

---

## 核心特性与插件扩展

- **多平台解析器 + 优雅降级**：
  - **文字 & 文档**：短灵感保留原意，长文 / PDF / DOCX 提炼结构化分块要点与待办。
  - **截图**：自动压缩为高清 WebP（≤2048px）与缩略图存在自有服务器，支持可选视觉模型读图与 **FTS5 中文全文搜词找原截图**。
  - **B站视频**：还原 `b23.tv` 短链、拉取带时间戳字幕与热评，支持点击时间戳空降对应秒数；无字幕自动降级为「标题+简介+热评」。
  - **小黑盒 & 通用网页**：`trafilatura` 轻量正文抽取 + 按需懒加载 Playwright 兜底（闲置 60s 自动释放内存）；遇反爬保留原卡片，更新 Cookie 后可一键重试。
- **双插件架构与 MCP**：通过继承 `BaseConnector` 与 `BaseParser` 可快速扩展 QQ (NapCat)、Telegram、小红书、知乎等入口或解析器，详见 [插件开发指南](docs/plugin-development.md)；企业微信静默转发配置见 [企微保姆教程](docs/wecom-setup-guide.md)。

---

## 仓库结构

```text
EchoBox/
├── docker-compose.yml            # Docker Compose 编排（默认绑定 127.0.0.1，挂载 ./data）
├── .env.example                  # 环境变量配置模板
├── scripts/
│   ├── setup.sh                  # Linux / macOS 一键部署与幂等初始化脚本
│   └── setup.ps1                 # Windows PowerShell 一键部署与幂等初始化脚本
├── deploy/
│   ├── Caddyfile.example         # Caddy 自动 HTTPS 反向代理模板
│   └── nginx.conf.example        # Nginx HTTPS 反向代理模板
├── backend/                      # Python 3.12 + FastAPI + SQLite (WAL / FTS5) + 内嵌 Web UI
│   ├── app/connectors/           # 可插拔入口连接器（内置企业微信 / 企微客服）
│   ├── app/parsers/              # 可插拔内容解析器（文字/截图/小黑盒/B站/网页/文档）
│   ├── tests/                    # pytest 全链路测试套件
│   └── check_mobile.py           # Playwright 多视口（320/390/430/1366）端到端验收脚本
├── android/                      # 当前正式 Android 客户端（Kotlin + 原生分享/离线/安全存储）
├── desktop/                      # Windows 原生桌面客户端（Rust + Tauri v2 + WebView2，与手机实时同步）
├── app/                          # 早期 Flutter 客户端（仅保留兼容参考）
└── docs/                         # 使用指南、部署运维、截图资源、企微教程与插件开发文档
```

---

<a id="development"></a>
## 开发与自动化验证

```bash
# 1. 后端单元测试与安全边界测试（backend/ 目录下执行）
cd backend
python -m pytest -q

# 2. 移动端 & 桌面端多视口真实浏览器全流程验收（需 Playwright + Chromium）
python check_mobile.py

# 3. Android Kotlin 单元测试与 Debug 构建（需 JDK 17 + Android SDK 34）
cd ../android
./gradlew --no-daemon :app:testDebugUnitTest :app:assembleDebug
```

每次推送到 `main` 分支都会自动触发 [GitHub Actions CI](https://github.com/7momota/EchoBox/actions/workflows/ci.yml)，并行运行后端测试、Playwright 多视口网页测试、Kotlin 单元测试与构建、遗留 Flutter 构建，以及 Linux Docker Compose 一键脚本幂等部署冒烟验证。

---

## 开源许可

本项目基于 [MIT License](LICENSE) 开源。
