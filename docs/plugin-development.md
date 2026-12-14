# EchoBox 插件开发指南（扩展新平台与新入口）

EchoBox 后端采用「入口连接器（`connectors/`）+ 内容解析器（`parsers/`）」双插件解耦架构，新增平台或聊天软件无需改动队列、数据库或 Flutter UI 核心代码。

---

## 一、如何新增一个内容解析器（例如：小红书 / 知乎 / YouTube）

1. 复制模板文件 `backend/app/parsers/template_parser.py` 为新文件（如 `xiaohongshu_parser.py`）。
2. 继承 `BaseParser`，实现 `can_handle()` 与 `parse()`：
   * `source_type`：唯一平台标识（如 `"xiaohongshu"`）。
   * `can_handle(url, explicit_source_type)`：判断链接域名或显式类型是否归本解析器处理。
   * `parse(data, ctx)`：返回 `ParsedContent(source_type, title, content, meta, degraded_reason)`；如遇反爬或 Cookie 失效，请勿直接抛异常，而是填入 `degraded_reason` 并保留原始标题/简介以实现优雅降级。
3. 在 `backend/app/parsers/registry.py` 中，将新解析器注册在 `WebParser()` 之前：

```python
self._parsers = [
    ImageParser(),
    BilibiliParser(),
    HeyboxParser(),
    XiaohongshuParser(),  # 新增平台放在通用 WebParser 之前
    WebParser(),
    TextParser(),
]
```

4. （可选）在 `backend/app/services/prompt_defaults.py` 的 `DEFAULT_PROMPTS` 中添加与 `source_type` 同名的专属 Prompt，即可在 App「设置 → Prompt 模板工坊」中自动出现并支持在线微调。

---

## 二、如何新增一个聊天入口（例如：QQ NapCat / Telegram Bot）

1. 在 `backend/app/connectors/` 下新建文件并继承 `BaseConnector`（参考 `wecom.py`）。
2. 将外部平台收到的消息归一化为 `IngestPayload(connector="napcat_qq", raw_url=..., raw_text=..., media_bytes=..., external_msg_id=...)`。
3. 调用 `await container.item_service.ingest(payload)` 即可自动完成：幂等去重 → SQLite 持久化 → 异步解析 → LLM 分块总结 → 提取待办 → FTS5 全文索引。
4. 如需外部 Webhook 路由，在 `backend/app/api/webhooks.py` 中注册对应路由，并在 `ConnectorRegistry` 中挂载状态。
