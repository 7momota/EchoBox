<div align="center">
  <img src="docs/assets/logo.svg" alt="EchoBox Logo" width="84" height="84" />
  <h1>EchoBox</h1>
  <p><strong>A self-hosted AI research and reading assistant</strong></p>
  <p>Recall what you read, check it against the source, and track which evidence changes your mind.</p>

  <p>
    <a href="README.md">简体中文</a> · <strong>English</strong> · <a href="CHANGELOG.md">Changelog</a> · <a href="SECURITY.md">Upgrades &amp; security</a> · <a href="CONTRIBUTING.md">Contributing</a>
  </p>

  <p>
    <a href="https://github.com/7momota/EchoBox/releases/latest">
      <img src="https://img.shields.io/github/v/release/7momota/EchoBox?display_name=tag&color=1A73E8&label=Release" alt="Latest Release" />
    </a>
    <a href="https://github.com/7momota/EchoBox/actions/workflows/ci.yml">
      <img src="https://img.shields.io/github/actions/workflow/status/7momota/EchoBox/ci.yml?branch=main&label=CI" alt="CI Status" />
    </a>
    <a href="LICENSE">
      <img src="https://img.shields.io/badge/License-MIT-22C55E.svg" alt="MIT License" />
    </a>
    <img src="https://img.shields.io/badge/Android-8.0%2B-3DDC84?logo=android&logoColor=white" alt="Android 8.0+" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/MCP-%2Fmcp%20Ready-8B64E8" alt="MCP Ready" />
  </p>

  <p>
    <a href="https://github.com/7momota/EchoBox/releases/latest"><strong>📥 Download Android / Windows</strong></a>
    &nbsp;·&nbsp;
    <a href="#quick-start"><strong>🚀 One-Click Deploy</strong></a>
    &nbsp;·&nbsp;
    <a href="#screenshots"><strong>🖼️ Screenshots</strong></a>
    &nbsp;·&nbsp;
    <a href="docs/GUIDE.en.md"><strong>📖 User Guide</strong></a>
  </p>

  <br />

  <p>
    <img src="docs/screenshots/home.png" alt="EchoBox Inbox and Today's Study (UI in Simplified Chinese)" width="310" />
    &nbsp;&nbsp;
    <img src="docs/screenshots/overlap.png" alt="Similar-excerpt overlap alert across opposing stances (UI in Simplified Chinese)" width="310" />
  </p>
  <sub>Left: Inbox & Today's Study · Right: Similar-source overlap alert in Long-Term Inquiry (synthetic demo data; app UI is currently in Simplified Chinese)</sub>
</div>

---

## Why EchoBox? One Question End to End

Most read-it-later apps stop at saving links. EchoBox is built to help you **digest what you collect** through active recall and evidence-backed judgment tracking. Follow one concrete question through the whole loop:

> **"Given 20 minutes to review, does active recall before checking the source beat rereading?"**

1. **Frictionless Capture**: Share links, text, screenshots, or documents via the native Android share sheet (a lightweight translucent bottom sheet with optional notes), the Web/PWA inbox, or an optional WeCom inbox.
2. **Recall First, Check Second**: **Today's Study** picks daily items from your library, hides summaries while you explain the key idea in your own words, and then reveals the source for comparison. Select any two items in Batch mode for **Pair Comparison**, with every exercise logged in a searchable **Study Notebook**.
3. **Frame a Long-Term Inquiry**: Create a falsifiable question with 1–6 keywords. EchoBox surfaces matching leads strictly from **your local library** without querying external search engines.
4. **Separate Excerpts, Summaries & Shared Sources**: Mark leads as **Support**, **Against**, or **Needs Check**. When excerpts assigned to opposing stances have strong textual overlap, EchoBox compares them side by side locally so you can verify whether both cite the same underlying study.
5. **Optional AI Counter-Argument & Verbatim Citation Check**: EchoBox checks evidence gaps locally first. When you opt into AI critique, you manually select **1–6 excerpts**; returned citations are checked verbatim against those excerpts, falling back to local prompts if unconfigured, timed out, or unverified.
6. **Record Judgment & Revisit**: Log your current conclusion, **what would change your mind**, and an optional next verification step (convertible to a Todo), then schedule a 1 / 3 / 7 / 14 / 30 / 90-day revisit and trace your evolution in the **Timeline**.
7. **Todo Recovery & Offline Recall**: Mark useful AI todos as **Keep** to protect them from re-analysis, recover replaced suggestions with source links under **Todos → Recover**, and practice title-first recall offline on Android using encrypted local snapshots.

Read the full illustrated walkthrough in [docs/GUIDE.en.md](docs/GUIDE.en.md).

---

<a id="quick-start"></a>
## Download & One-Click Deploy

### 1. Android Client (Official Release)

| Item | Details |
| --- | --- |
| **Download** | [GitHub Releases (Latest)](https://github.com/7momota/EchoBox/releases/latest) — includes `EchoBox-v4.4.1.apk` and `.sha256` checksum |
| **Package & OS** | `com.echobox.app` · Android 8.0 (API 26) or newer |
| **Server Setup** | First launch guides you to enter your **trusted HTTPS server URL** and either pair with a **one-time 8-char code** from Web/PC or enter `ACCESS_TOKEN` (strict TLS verification) |
| **Verify Checksum** | Linux/macOS: `sha256sum -c EchoBox-v4.4.1.apk.sha256` · Windows: `Get-FileHash EchoBox-v4.4.1.apk -Algorithm SHA256` |

> [!NOTE]
> The public release APK ships with no hosted backend (placeholder host: `https://example.invalid:8000`). Existing installations with legacy custom HTTP addresses keep those entries editable so you can switch them to HTTPS.

### 2. Windows Desktop Client (Portable · Real-Time Sync with Android)

| Item | Details |
| --- | --- |
| **Download** | [GitHub Releases (Latest)](https://github.com/7momota/EchoBox/releases/latest) — `EchoBox-Desktop-v4.4.1-windows-x64.zip` and `.sha256` |
| **System & Setup** | Windows 10 / 11 (x64), native WebView2; **extract and double-click `EchoBox.exe`** (no Python or Node required) |
| **Mobile Sync** | Pair via a **one-time 8-char code** from Android/Web, drag-and-drop a local `.env`, or enter `ACCESS_TOKEN` manually for real-time two-way sync |
| **Native Features** | Global `Ctrl+Shift+E` floating quick-capture & clipboard saver, system tray residency, multi-server switcher, non-admin auto-start, and Windows DPAPI encrypted credential storage |

### 3. One-Click Self-Hosted Server (Docker Compose Recommended)

**Prerequisites**: Git, Docker Engine or Docker Desktop, and Docker Compose v2 (`docker compose version`).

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

> No Docker? Try local Python 3.12+ mode: `./scripts/setup.sh --mode local` (Linux/macOS) or `.\scripts\setup.ps1 -Mode local` (Windows).

**Upgrading an existing installation?** Back up `data/` and `.env` together and review [bind mount permissions](SECURITY.md) before switching to the non-root container. You can revoke newly paired devices individually in Settings.

**What the script handles automatically**:
- Creates `.env` from `.env.example` **only on first run**, generating independent cryptographically random `ACCESS_TOKEN` and `APP_SECRET`, locking down permissions (`chmod 600` / user-only NTFS ACL), and printing the initial login token once on the terminal (never logged);
- Blocks template placeholder credentials; subsequent re-runs preserve existing `.env` secrets, settings, and `./data` intact without re-printing secrets;
- Builds the image and waits until `http://127.0.0.1:8000/health` reports healthy.

**Success check**:

```bash
curl -s http://127.0.0.1:8000/health
# Expect JSON containing "status":"ok" and "version":"4.4.1"
```

### 4. Trusted HTTPS Reverse Proxy (Required for Android & Remote Sync)

Docker Compose binds only to `127.0.0.1:8000` on the host. **On an Android phone, `127.0.0.1` points to the phone itself.** Before connecting the Android app or accessing EchoBox remotely, place [Caddy](deploy/Caddyfile.example) or [Nginx](deploy/nginx.conf.example) in front with a trusted TLS certificate and set `ECHOBOX_EDGE=true` in `.env`.

See the complete guide for HTTPS, backups, upgrades, rollback, and troubleshooting in [**docs/DEPLOYMENT.en.md**](docs/DEPLOYMENT.en.md).

---

<a id="privacy"></a>
## AI Boundaries & Data Ownership

EchoBox keeps your library on your own server and treats external LLMs as strictly optional **BYOK (Bring Your Own Key)** enhancers:

| Workflow | Sent to External LLM | Behavior When Offline / Unconfigured |
| --- | --- | --- |
| **Bookmarking, FTS5 search, inquiry lead matching, overlap comparison** | **Nothing** | Runs 100% locally on your server |
| **AI summarization, image OCR, todo extraction** *(optional)* | Single item's extracted text or compressed screenshot | Preserves raw content, title, card, and manual editing |
| **Inquiry counter-argument critique** *(optional)* | **Only** the 1–6 excerpts you explicitly check, their kind (original/summary), stance labels, and question text—**never** personal notes, prior judgments, or chat logs | Falls back cleanly to deterministic local evidence-gap checks |
| **Android offline reading & recall** | **No network / no LLM calls** | Reads encrypted on-device snapshot of recent summaries and todos |

- LLM API keys and platform cookies are encrypted at rest in SQLite using Fernet keys derived from `APP_SECRET`;
- Android stores server URLs and `ACCESS_TOKEN` in `EncryptedSharedPreferences`, with optional biometric lock and `FLAG_SECURE` on sensitive screens;
- Basic redaction filters common URLs, emails, and key patterns before optional LLM critique, but **cannot detect every form of personal data**—always review checked excerpts before sending.

---

<a id="capabilities"></a>
## Platform & Capability Matrix

| Capability | Android Native | Web / PWA | Notes |
| --- | :---: | :---: | --- |
| Today's Study (active recall) & Pair Comparison | ✅ | ✅ | Shared server history & Study Notebook |
| Long-Term Inquiries, Stances, Overlap Alerts & Timeline | ✅ | ✅ | Local overlap detection; optional BYOK critique |
| Keep AI Todos & Recover Replaced Suggestions | ✅ | ✅ | Keeps last 100 replaced AI todos with source links |
| Native Translucent Share Sheet, Home Widget & Quick Tile | ✅ | — | Native Kotlin; instant capture without cold-starting UI |
| Offline Encrypted Snapshot Recall & Auto-Sync Queue | ✅ | — | Script-free native offline reader + WorkManager retry |
| Biometric App Lock & One-Tap Cookie Sync Helper | ✅ | — | Android Keystore-backed encrypted preferences |
| Voice Memos & Summary TTS | ✅ | Browser API | Failed voice uploads queue offline automatically |
| Multi-Source Parsers (Text, Images, Web, Bilibili, HeyBox, PDF/DOCX) | ✅ | ✅ | Async queue worker with graceful degradation |
| Built-in MCP Server (`/mcp`) & Optional WeCom Connector | Server | Server | Streamable HTTP MCP for external AI assistants |

---

<a id="architecture"></a>
## Architecture

```mermaid
flowchart LR
    subgraph Clients["Clients & Connectors"]
        AND["Android Native Client\nKotlin · Share Sheet · Offline Recall"]
        WEB["Web / PWA Console\nDesktop & Mobile Responsive"]
        WECOM["WeCom (Optional)\nSelf-Built App / KF Pairing"]
        MCP["External AI Clients (Optional)\nStreamable HTTP /mcp"]
    end

    subgraph Edge["Security Boundary"]
        TLS["Caddy / Nginx\nTrusted HTTPS Reverse Proxy"]
    end

    subgraph Server["EchoBox Backend (Python 3.12 · FastAPI)"]
        API["API / Webhooks / MCP\nCSP · Bearer Auth · Edge Guards"]
        PIPE["Connectors → Parsers → QueueWorker\nText · Images · Bilibili · HeyBox · Web · Docs"]
        STUDY["Study & Inquiry Engine\nActive Recall · Overlap · Verbatim Citations"]
        DB[("SQLite WAL + FTS5\nFernet Vault · ./data/media")]
    end

    LLM["Optional BYOK LLM\nOpenAI-Compatible Text & Vision"]

    AND & WEB & WECOM & MCP --> TLS --> API
    API --> PIPE --> DB
    API --> STUDY --> DB
    PIPE -. "Optional summaries & vision" .-> LLM
    STUDY -. "Only checked 1–6 excerpts" .-> LLM
```

---

<a id="screenshots"></a>
## Screenshots

> All screenshots are captured from an isolated synthetic demo library. **Note:** The EchoBox application interface is currently in Simplified Chinese.

<p align="center">
  <img src="docs/screenshots/question.png" alt="Create a long-term inquiry with keywords (UI in Chinese)" width="230" />
  &nbsp;
  <img src="docs/screenshots/judgment.png" alt="Select excerpts for optional AI critique and write judgment (UI in Chinese)" width="230" />
  &nbsp;
  <img src="docs/screenshots/trajectory.png" alt="Judgment timeline with linked evidence snapshot (UI in Chinese)" width="230" />
  &nbsp;
  <img src="docs/screenshots/recall.png" alt="Active recall prompt before checking the source (UI in Chinese)" width="230" />
</p>
<p align="center">
  <sub>Left to right: ① Create Inquiry → ② Select Excerpts & Record Judgment → ③ Judgment Timeline → ④ Active Recall Prompt</sub>
</p>

<details>
<summary><strong>More Screenshots (Dark Mode · Todo Recovery · Android Offline Recall · Desktop)</strong></summary>

<br />

<p align="center">
  <img src="docs/screenshots/night-evidence.png" alt="Dark mode evidence list and last judgment (UI in Chinese)" width="250" />
  &nbsp;&nbsp;
  <img src="docs/screenshots/recover.png" alt="Recovering replaced AI todos with source attribution (UI in Chinese)" width="250" />
  &nbsp;&nbsp;
  <img src="docs/screenshots/offline.png" alt="Android airplane mode native offline recall (UI in Chinese)" width="250" />
</p>
<p align="center">
  <sub>Dark Mode Evidence · Todo Recovery · Android Airplane-Mode Offline Recall</sub>
</p>

<p align="center">
  <img src="docs/screenshots/desktop.png" alt="EchoBox desktop 1366px inbox view (UI in Chinese)" width="760" />
</p>
<p align="center">
  <sub>Desktop Widescreen Layout (1366×900)</sub>
</p>

</details>

---

## Parsers, MCP & Extensibility

- **Multi-Source Parsers with Graceful Degradation**:
  - **Text & Documents**: Keeps short notes faithful while extracting structured summaries and todos from long articles, PDFs, and DOCX files.
  - **Screenshots**: Compresses to high-resolution WebP (≤2048px) + thumbnails stored on your server, with optional vision OCR and **SQLite FTS5 full-text search**.
  - **Bilibili Videos**: Expands `b23.tv` links, fetches timestamped subtitles and top comments, and supports one-tap jump to timestamps (falls back to title + description + comments when no subtitles exist).
  - **HeyBox & Generic Web**: `trafilatura` extraction with lazy Playwright fallback (idles out after 60s to reclaim RAM); retains the original card on anti-bot failures with one-tap retry after refreshing cookies.
- **Pluggable Architecture**: Implement `BaseConnector` or `BaseParser` to add new chat gateways (e.g., Telegram, NapCatQQ) or content sites—see [docs/plugin-development.md](docs/plugin-development.md) (Chinese) and [docs/wecom-setup-guide.md](docs/wecom-setup-guide.md) (Chinese).

---

## Repository Structure

```text
EchoBox/
├── docker-compose.yml            # Loopback-bound Compose stack mounting ./data
├── .env.example                  # Environment configuration template
├── scripts/
│   ├── setup.sh                  # Linux / macOS one-click idempotent setup
│   └── setup.ps1                 # Windows PowerShell one-click idempotent setup
├── deploy/
│   ├── Caddyfile.example         # Automatic HTTPS reverse proxy template
│   └── nginx.conf.example        # Nginx HTTPS reverse proxy template
├── backend/                      # Python 3.12 + FastAPI + SQLite (WAL / FTS5) + Web UI
│   ├── app/connectors/           # Pluggable intake connectors (WeCom / WeCom KF)
│   ├── app/parsers/              # Pluggable parsers (Text/Image/HeyBox/Bilibili/Web/Docs)
│   ├── tests/                    # pytest end-to-end test suite
│   └── check_mobile.py           # Multi-viewport Playwright verification (320/390/430/1366)
├── android/                      # Official Android client (Kotlin + WebView + Native tools)
├── desktop/                      # Official Windows desktop client (Rust + Tauri v2 + WebView2)
├── app/                          # Legacy Flutter client (kept for reference)
└── docs/                         # Guides, deployment docs, screenshots & plugin docs
```

---

<a id="development"></a>
## Development & Verification

```bash
# 1. Backend tests & security boundary checks
cd backend
python -m pytest -q

# 2. Multi-viewport real-browser E2E verification (requires Playwright + Chromium)
python check_mobile.py

# 3. Android Kotlin unit tests & debug build (requires JDK 17 + Android SDK 34)
cd ../android
./gradlew --no-daemon :app:testDebugUnitTest :app:assembleDebug
```

Every push to `main` runs [GitHub Actions CI](https://github.com/7momota/EchoBox/actions/workflows/ci.yml): backend pytest, Playwright multi-viewport web E2E, Kotlin unit tests + debug build, legacy Flutter build, and Linux Docker Compose one-click setup + idempotency verification.

---

## License

Released under the [MIT License](LICENSE).
