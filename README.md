# EchoBox · 私人 AI 情报管理与知识消化助手

把文章、视频、截图或一段念头收进自己的资料库，按问题整理线索。先试着回忆，再回看出处。持续记录哪些证据改变了自己的判断，以及下一次该验证什么。

<img src="docs/echobox-4.4.0-home.png" alt="收件箱与今日研读" width="310">　<img src="docs/echobox-4.4.0-overlap.png" alt="对照不同来源的摘录" width="310">

## 4.4.0 快速上手

1. 在收件箱点 **长期问题**，写下一个能用材料检验的问题，填入 1 至 6 个关键词。也可从收藏详情开始。
2. 逐条展开出处，标记支持、反对或待核实。留意相近摘录的提示，检查几篇文章是否转述了同一个来源。
3. 在 **写判断** 中写下当前结论和能推翻它的条件，安排回访。可选 **请 AI 做反方推演**，先核对准备发给模型的段落。
4. 在 **时间线** 查看判断和依据的变化。点首页 **开始研读** 可做主动回忆，在 **研读本** 中回看练习。批量选两篇可开始对读。
5. 在 **待办** 中点 **保留** 可保护 AI 建议。在 **找回** 中恢复重新分析时被替换的建议。手动删除的记录不会收进这里。
6. 第一次联网登录后，让客户端完成同步。曾同步过的材料可用于断网阅读或自测。剪贴板与截图提示按需在原生设置里开启。

**自托管**　Android 示例地址为 `https://example.invalid:8000`。请在设置中填入自己的 HTTPS 地址。生产密钥、预签名安装包和真实用户数据均不随源码分发。

## 安全与部署

- Docker Compose 仅向回环地址发布端口。外部访问需启用 HTTPS，参考 [Caddy](deploy/Caddyfile.example) 或 [Nginx](deploy/nginx.conf.example) 示例，替换示例域名并核对证书。
- 保留 `.env`、`data/`、签名证书与加密密钥。迁移时先备份，不能直接用示例文件覆盖。不要把密钥拼到 URL 或写进命令历史。
- 企业微信客服启用发送人配对。新发送人须在设置中确认，配对码有效期为三分钟。

## 基础功能

* **微信入口** 使用企业微信自建应用和微信插件，支持转发文字、截图和网页卡片。也可跳过企微，直接使用 Android 分享和网页收藏。
* **安卓原生透明半屏分享浮窗**：在 B站、小黑盒、相册点「系统分享」秒弹原生轻量浮窗（不冷启动 Flutter 引擎），支持顺手敲一句批注，发完即退不打断浏览。
* **五大内置解析器 + 优雅降级**：
  * 📝 **文字**：短灵感保原意、长文提炼要点并自动提取待办。
  * 🖼️ **截图**：自动压缩为高清 WebP（≤2048px）+ 缩略图永久存在自家服务器，直传视觉模型读图，支持 **FTS5 中文全文搜词找原截图**。
  * 🎮 **小黑盒**：解析网页卡片 URL，轻量请求 + 按需懒加载 Playwright 兜底（闲置 60s 自动释放内存），提取正文 + 前 10 条热评避坑。
  * 📺 **B站视频**：自动还原 `b23.tv` 短链，WBI 签名拉取官方/AI 带时间戳字幕与热评，在 App 内点击 `[04:20]` **一键空降 B站 App 对应秒数**；无字幕视频自动降级为「标题+简介+热评」总结。
  * 🌐 **通用网页**：`trafilatura` 正文抽取；遇反爬或 Cookie 过期时保留原卡片，App 内刷新 Cookie 后支持**一键重试**。
* **原生分块总结 + 日报/周报 + 独立待办 Tab**：
  * 后端强制结构化 JSON 分块输出（一句话省流 / 核心要点 / B站时间轴 / 热评避坑 / 关键实体），弱模型自动回退 Markdown 块绝不报错。
  * 定时每晚生成日报、每周日晚基于单条摘要做**跨平台主题聚类周报**，全部支持导出 Markdown。
  * AI 自动提取截图/文字中的活动日期与待办，汇入独立「待办清单」Tab，支持点击一键溯源回原截图或原帖子。
* **BYOK 隐私主权 & 双插件架构**：所有 API Key 与 Cookie 使用 Fernet 加密存于自有服务器 SQLite，可在 App 设置页热更新；预留 `BaseConnector` 与 `BaseParser` 接口，极易扩展 QQ (NapCat)、Telegram、小红书、知乎等。

---

## 全新实例的本地部署

### 1. 启动后端（推荐 Docker Compose）

```bash
# 在仓库根目录执行。只为新实例生成模板。
test -e .env || cp .env.example .env
chmod 600 .env
# 首次使用前设置独立的 ACCESS_TOKEN 和 APP_SECRET
docker compose up -d --build
```

验证服务运行：
```bash
curl http://127.0.0.1:8000/health
```

### 2. 安装并配置安卓 App

1. 从 `android/` 构建客户端，最低支持 Android 8.0。自行托管更新时请保管好签名密钥，后续版本继续使用同一签名。
2. 客户端连接受信任的 HTTPS 根地址。自建实例须先配置证书，其他旧 HTTP 地址会保留供手动编辑。浏览器从旧地址切换后可能需要重新登录一次。
3. 源码位于 `android/`，使用 JDK 17 和 Android SDK 34。开发验证在该目录执行 `./gradlew :app:assembleDebug`。Windows 生产机可用 `.\build-release.ps1 -Offline`，依赖须已经缓存。脚本读取当前用户的 DPAPI 密文或构建进程提供的签名环境变量。请另外安全保管原始签名文件和密码。密文与用户及机器绑定。
4. 生产网关禁止从公网发布更新，发布操作经受控的服务器本机通道进行。正式包、密钥和签名材料不提交至 Git。

### 3. 连接企业微信

参阅 [docs/wecom-setup-guide.md](docs/wecom-setup-guide.md)。

---

## 🏗️ 仓库结构

```text
echobox/
├── docker-compose.yml          # 一键部署（SQLite + 本地图片挂载在 ./data）
├── .env.example                # 环境变量模板
├── backend/                    # Python 3.12 + FastAPI + SQLite (WAL/FTS5)
│   ├── app/connectors/         # 可插拔入口插件（内置企业微信）
│   ├── app/parsers/            # 可插拔解析插件（文字/截图/小黑盒/B站/网页 + 社区模板）
│   └── tests/                  # pytest 全链路测试
├── android/                    # 当前 Android 客户端，Kotlin 与 WebView
├── app/                        # 早期 Flutter 客户端
└── docs/                       # 企微保姆教程 & 插件开发指南
```

---

## 🧩 扩展其他软件与平台

想接入 **QQ (NapCatQQ)**、**Telegram** 或新增 **小红书 / 知乎 / 微信公众号** 解析器？请参阅 [docs/plugin-development.md](docs/plugin-development.md)。

---

## 开发验证

在独立的开发环境中运行 `python -m pytest -q` 和 `python check_mobile.py`，工作目录为 `backend/`。后者需要 Playwright 和 Chromium。`benchmark_feed.py` 和 `benchmark_mobile.py` 使用合成数据，用于在相同环境下对比性能。

## 📄 License

[MIT License](LICENSE)
