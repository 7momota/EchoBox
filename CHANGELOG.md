# Changelog · 更新记录

## v4.5.0 · 手机微信转发极速化、全链路性能重构与 AI 提示词工坊升级

- **Android 手机端与微信转发极速体验**：新增独立 `<activity-alias>`「⚡ 极速收藏到 EchoBox」一键直达分享与本地持久 Outbox（`ShareUploadCoordinator`），分享瞬间落盘并返回微信（零网络 RTT 阻塞）；进程级单例内存缓存 `ServerConfigStore`、后台异步初始化、客户端智能压图（大图自动转 WebP/JPEG，保留长截屏高清晰度）、中央目录免解压 `WeChatZipHelper`（支持 GB18030 中文文件名）、批量入库 + 稳定 `external_msg_id` 幂等回执与 WebView 生命周期泄漏修复。
- **后端核心与解析器全面加速**：SQLite 连接池准入与 4 MiB 页缓存保护、单飞缓存合并、`quality_scope=trusted` 及单维度 O(1) 物化计数、标签键集分页、689× 重复投递早退回放、单事务批量删除、两阶段解析首帧推送（`item_parsed`）、SSE 单次预序列化与 `Last-Event-ID` 断线补发；`lxml` 公众号直出 + `data-ratio` 装饰图预过滤、`wechat_zip_utils` 先过滤扩展名防炸弹、Playwright 单并发保护与子资源拦截、ASR 连接池与 `verbose_json` 能力缓存、B站关键帧预采样。
- **网页端百倍增量渲染与交互升级**：`feedIndex` / `cardNodes` O(1) 索引补丁（4,000 卡片单条 SSE 刷新 P95 `0.1 ms`）、0ms 乐观新转入卡片与滚动防打扰悬浮胶囊、零 DOM 重建批量模式、持久化详情分区（操作不重建音频/图片/聊天滚动）、rAF 手势合批与完整登出隔离。
- **AI 提示词精修与全新智能能力**：22 套提示词全面重写（去套话、结论优先、防提示注入、无注释严格 JSON、推理模型 `<think>` 清洗、确定性相对时间待办解析与取消事项过滤、保结构长文压缩），新增**8 视角多模式摘要**（默认/极简/深读/学习/行动/批判/纪要/翻译）、**一键 AI 加工**（行动清单/主动记忆卡/反方追问）、**内联 `#指令` 转发语法**（`#深度`/`#待办`/`#批判`/`#指令:` 等）、**批量跨条 AI 研报**与 **Prompt Studio v2 提示词工坊**。

## Unreleased · 基于 4.4.1 的源码更新

- Serialized URL deduplication, note appends and receipt tracking in SQLite. Existing duplicate records and deliberate duplicates remain available.
- Persisted bounded retry schedules across restarts. Reuse saved parse results after transient summary failures. Defer stale attachment cleanup until the replacement is committed.
- Added individually revocable device credentials, recent activity and owner controls. Existing master-key clients can still sign in. See [upgrade notes](SECURITY.md).
- Added request throttling, connection-time address checks for public fetches, browser request filtering and safer redirect handling.
- Locked Python dependencies, pinned the base image, added container limits and expanded CI. Linux operators should check write access to existing bind mounts before upgrading.
- 修复并发收藏重复、批注覆盖及重解析失败时旧附件被提前清理的问题。新增配对设备管理、可恢复重试、网络请求约束与升级前权限检查。
- APK and desktop downloads remain on the [published release](https://github.com/7momota/EchoBox/releases/latest). A checkout of the main branch can contain newer backend changes.
