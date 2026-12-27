# Changelog · 更新记录

## v4.6.2 · 推理思考模型兼容、小黑盒短图文保图与 26 项全栈用户体验加固

- 调整推理模型输出预算，截断时有限重试并恢复可用的 JSON 字段。问答过滤思考过程，重新总结失败时保留原摘要。
- 小黑盒短帖保留首屏配图，正文恢复后清理过期鉴真结果，保留人工评级。
- 26 项 P0/P1 修复覆盖微信聊天导入去重、图片鉴真反馈、知识库清空、雷达与登录态提示、合集规则、待办日报、网页版本检测和 Android 分享上传等流程。

## v4.6.1 · 全栈安全审计加固、数据完整性保护与五平台雷达稳定性修复

- **Android** 加强分享文件与压缩包校验，限制加密快照读取大小，完善退出登录时的本地清理。
- **后端** 保护已提交附件和历史正文、图库及快照，保留处理期间的手动编辑、质量评级和重试请求。修复全文索引重建、文档提取顺序与导出缺件提示。
- **雷达与 Cookie** 去重后再计算采集配额，轮换长关键词列表。抓取、解析或入库失败时如实报告并保留订阅缓存标识。串行保存登录信息，区分 B 站限流与登录失效，接入知乎账号验活。
- **Web** 退出时清理雷达和验活结果，同步清除原生登录状态，并校验媒体路径中的每一段。

## v4.6.0 · 五平台关键词热讯雷达、小黑盒正文抓取修复、小红书/抖音真实验活与全栈精简加速

- **小黑盒（HeyBox）正文抓取根因修复**：修复 `browser_runtime.py` 全局 `route.abort()` 拦截 `stylesheet` 导致小黑盒 Webpack/Vite 异步 CSS chunk `onerror` 阻断 Vue 路由挂载及 `/bbs/app/link/tree` 请求的问题；改为 0ms 零流量合成 `200 text/css` 空响应、补全无头反检测脚本、修复空 JSON 提前退出绕过 DOM 兜底的边界，并兼容 `link.content` / `link.article` 字段。
- **小红书 & 抖音 Cookie 真实验活（Web + Android）**：新增统一 `cookie_probe.py`（带成功态短时缓存、更新即失效与脱敏保护），接入小红书 `explore` `__INITIAL_STATE__.user` 与抖音 `passport/web/account/info/` + `user/profile/self/` 双探针真实验活，精准区分有效账号、未登录访客态、会话失效与风控/网络异常；Web 设置页新增「检测小红书状态」「检测抖音状态」「一键检测全部」与实时状态徽章，Android `CookieLoginActivity` 同步开启小红书/抖音登录后自动验活。
- **五平台关键词热讯探测雷达（暖色调 UI + 可配置频率）**：新增 `radar_queries` 表与 `keyword_probe.py`，支持自定义关键词、排除词与探测频率（5–1440 分钟，后台 5 分钟巡检调度），并行探测 **小黑盒 / 完美世界竞技平台（CS2/官网要闻与公告）/ B站 / 小红书 / 抖音** 最新动态并批量去重入库；前端 `#intel-sub-radar` 引入专属柔暖琥珀/米杏色调体系（明暗双主题适配）、5 平台切换胶囊、快捷频率按钮与单平台健康状态条，同时修复 RSS 雷达截断/失败时误推进 ETag 的问题。
- **大幅削减代码冗余与热路径提速**：新增 `parsers/common.py` 与统一 `_browser_session` / `_probe_playwright_search` / `_ingest_many`，共削减超过 3,000 行重复代码（`item_service.py` -981 行、`keyword_probe.py` -917 行、`radar_service.py` -501 行、解析器/Cookie/合集共 -669 行）；`ingest_batch` 升级批量 `IN (...)` 去重与单事务合并、`get_detail` 三查合一 `UNION ALL`、图谱交互引入 O(1) 空间网格命中索引、前端统一 `apiJson`/`apiAction` 与完整登出清理。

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
