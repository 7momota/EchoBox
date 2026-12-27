"""Offline regressions for reasoning budgets, truncated summaries and recovered articles."""

import base64
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.models.domain import IngestPayload, ItemStatus, ParsedContent, SourceType
from app.models.schemas import CollectionCreateRequest, QualityAuditOutput, RadarQueryCreateRequest, SummaryOutput
from app.parsers import heybox_parser
from app.services import cookie_probe, digest_service, radar_service
from app.services.llm_service import (
    _MAX_TOKENS,
    LLMService,
    _extract_json_object,
    normalize_summary_payload,
    parse_quality_audit_output,
    parse_summary_output,
)
from app.services.queue_worker import QueueJob

BLOCK = '{"type":"key_points","title":"可确认范围与判断","items":["事实1"]}'


def test_reasoning_budgets():
    assert _MAX_TOKENS["summarize"] >= 6000
    assert _MAX_TOKENS["quality_audit"] >= 3000


def test_truncated_outer_summary_recovers_escaped_strings_not_block():
    raw = (
        '{\n"schema_version": 1,\n"title": "文章标题",\n'
        r'"tldr":"事实中的 \"引文\" 和 {括号}\u3002","blocks":[' + BLOCK
    )
    summary, fallback = parse_summary_output(raw, "原文")
    assert fallback is True
    assert summary.title == "文章标题"
    assert summary.tldr == '事实中的 "引文" 和 {括号}。'
    assert summary.blocks[0].type == "markdown_fallback"
    assert "schema_version" not in summary.blocks[0].markdown


@pytest.mark.parametrize("tail", ['"blocks":[' + BLOCK, '"tldr":"未完成', '"title":"文章标题",'])
def test_missing_tldr_never_shows_json_or_inner_title(tail):
    summary, fallback = parse_summary_output('{\n"schema_version": 1,\n' + tail, "原文标题")
    assert fallback is True
    assert summary.title in ("原文标题", "文章标题")
    assert summary.tldr == "原文标题"
    assert summary.blocks[0].markdown == "原文标题"


def test_title_only_and_inner_block_are_not_summaries():
    with pytest.raises(ValueError, match="Inner summary block"):
        normalize_summary_payload(json.loads(BLOCK))
    with pytest.raises(ValueError, match="no usable content"):
        normalize_summary_payload({"title": "可确认范围与判断"})
    summary, fallback = parse_summary_output('{"title":"可确认范围与判断"}', "原文标题")
    assert fallback and summary.tldr == "原文标题"


def test_plain_markdown_fallback_preserves_formatting():
    raw = "## 原文要点\n\n- 事实一\n- 事实二"
    summary, fallback = parse_summary_output(raw, "原文标题")
    assert fallback and summary.tldr == "原文要点"
    assert summary.blocks[0].markdown == raw


def test_preferred_keys_can_be_required_or_optional():
    assert _extract_json_object(BLOCK, preferred_keys=("tldr",)) == json.loads(BLOCK)
    with pytest.raises(ValueError):
        _extract_json_object(BLOCK, preferred_keys=("tldr",), require_preferred=True)
    summary, fallback = parse_summary_output(BLOCK + '\n{"tldr":"正文摘要"}', "原文")
    assert not fallback and summary.tldr == "正文摘要"


def test_audit_skips_stray_object():
    audit = parse_quality_audit_output(BLOCK + '\n{"quality_level":"high","signal_score":5}')
    assert (audit.quality_level, audit.signal_score) == ("high", 5)


def response(content, reason="length", tokens=7):
    choice = SimpleNamespace(finish_reason=reason, message=SimpleNamespace(content=content))
    return SimpleNamespace(choices=[choice], usage={"prompt_tokens": 3, "completion_tokens": tokens})


@pytest.fixture
def chat(monkeypatch):
    config = {"text": {"base_url": "https://example.invalid", "model": "test", "api_key": "k1"}}
    settings = SimpleNamespace(get_llm_config=AsyncMock(return_value=config))
    usage = SimpleNamespace(record=AsyncMock())
    service = LLMService(settings, usage)
    create = AsyncMock()
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(service, "_get_client", lambda *args: client)
    return service, create, usage.record


@pytest.mark.parametrize(("operation", "partial", "budget", "retry_budget"), [
    ("quality_audit", "", 3072, 6144),
    ("summarize", '{"tldr":"未完成', 6144, 12288),
    ("summarize", '{"blocks":[' + BLOCK, 10000, 16384),
])
async def test_length_retries_and_counts_both_responses(chat, operation, partial, budget, retry_budget):
    service, create, record = chat
    complete = '{"quality_level":"normal"}' if operation == "quality_audit" else '{"tldr":"完整"}'
    create.side_effect = [response(partial), response(complete, "stop", 13)]
    reply = await service._chat_complete("text", [], operation=operation, item_id="i1", max_tokens=budget)
    assert reply == complete
    assert [call.kwargs["max_tokens"] for call in create.await_args_list] == [budget, retry_budget]
    assert [call.kwargs["total_tokens"] for call in record.await_args_list] == [10, 16]
    for call in record.await_args_list:
        assert call.kwargs["item_id"] == "i1" and call.kwargs["operation"] == operation


async def test_length_retry_is_bounded_even_after_json_mode_rejection(chat):
    service, create, record = chat
    create.side_effect = [ValueError("unsupported response_format"), response(None), response('{"q":')]
    reply = await service._chat_complete("text", [], operation="quality_audit", max_tokens=3072)
    assert reply == '{"q":'
    assert [call.kwargs["max_tokens"] for call in create.await_args_list] == [3072, 3072, 6144]
    assert "response_format" not in create.await_args_list[-1].kwargs
    assert record.await_count == 2


@pytest.mark.parametrize(("content", "prefer_json", "budget"), [
    ('{"tldr":"完整"}', True, 6144),
    ("plain text", False, 6144),
    ("", True, None),
])
async def test_length_needs_incomplete_budgeted_json_to_retry(chat, content, prefer_json, budget):
    service, create, record = chat
    create.return_value = response(content)
    assert await service._chat_complete("text", [], prefer_json=prefer_json, max_tokens=budget) == content
    assert create.await_count == record.await_count == 1


@pytest.fixture
async def box(tmp_path, monkeypatch):
    cfg = Settings(
        _env_file=None, data_dir=str(tmp_path), access_token="tk1", app_secret="sec1",
        default_llm_api_key="", enable_playwright=False,
    )
    c = create_app(cfg).state.container
    await c.db.init()
    monkeypatch.setattr(c.queue_worker, "enqueue", AsyncMock())
    try:
        yield c
    finally:
        await c.queue_worker.stop()
        await c.db.close()
        await c.llm_service.close()


@pytest.mark.parametrize(("override", "audit_ok", "old_reason", "old_length", "new_length", "expected"), [
    (0, False, "heybox_content_unavailable", 0, 160, "clear"),
    (1, False, "heybox_content_unavailable", 0, 160, "keep"),
    (0, True, "heybox_content_unavailable", 0, 160, "replace"),
    (1, True, "heybox_content_unavailable", 0, 160, "keep"),
    (0, False, "heybox_content_unavailable", 160, 160, "clear"),
    (0, False, None, 119, 120, "clear"),
    (0, False, None, 120, 160, "keep"),
    (0, False, None, 0, 119, "keep"),
])
async def test_heybox_reparse_audit_writeback(
    box, monkeypatch, override, audit_ok, old_reason, old_length, new_length, expected,
):
    c = box
    item = await c.item_service.ingest(IngestPayload(connector="web", raw_text="seed"))
    old = QualityAuditOutput(quality_level="low", signal_score=1, red_flags=["正文缺失"])
    new = QualityAuditOutput(quality_level="high", signal_score=5)
    async with c.db.connect() as conn:
        await conn.execute(
            """UPDATE items SET source_type='heybox', status=?, parsed_content=?, degraded_reason=?,
               quality_level='low', signal_score=1, quality_audit_json=?, quality_override=? WHERE id=?""",
            (ItemStatus.DEGRADED if old_reason else ItemStatus.COMPLETED, "旧" * old_length,
             old_reason, old.model_dump_json(), override, item.item_id),
        )
        await conn.commit()

    parsed = ParsedContent(source_type="heybox", title="恢复文章", content="新" * new_length)
    parser = SimpleNamespace(parse=AsyncMock(return_value=parsed))
    monkeypatch.setattr(c.parser_registry, "resolve", lambda *args, **kwargs: parser)
    summary = SummaryOutput(title=parsed.title, tldr="正文摘要")
    monkeypatch.setattr(c.llm_service, "summarize_item", AsyncMock(return_value=(summary, False)))
    audit = AsyncMock(return_value=new) if audit_ok else AsyncMock(side_effect=ValueError("empty audit"))
    monkeypatch.setattr(c.llm_service, "audit_item_quality", audit)
    await c.queue_worker.process_item(QueueJob(item.item_id, reparse=True))
    parser.parse.assert_awaited_once()
    audit.assert_awaited_once()
    async with c.db.connect() as conn:
        row = await (await conn.execute("SELECT * FROM items WHERE id=?", (item.item_id,))).fetchone()
    assert row["status"] == ItemStatus.COMPLETED and row["degraded_reason"] is None
    assert row["parsed_content"] == parsed.content and row["summary_tldr"] == summary.tldr
    assert row["quality_override"] == override
    assert (row["quality_level"], row["signal_score"], row["quality_audit_json"]) == {
        "clear": (None, None, None),
        "keep": ("low", 1, old.model_dump_json()),
        "replace": ("high", 5, new.model_dump_json()),
    }[expected]


async def test_zip_chat_deduplicates_by_message_not_mentioned_url(box):
    url = "https://example.org/old"
    ingest = box.item_service.ingest
    old = await ingest(IngestPayload(connector="web", raw_url=url))
    payload = IngestPayload(
        connector="web", source_type=SourceType.TEXT, raw_text=f"小明：昨天提到了 {url}，今天继续讨论。",
        external_msg_id="zip1:chat", extra_meta={"from_wechat_zip": True},
    )
    chat_item = await ingest(payload)
    assert not chat_item.deduplicated and chat_item.item_id != old.item_id
    repeat = await ingest(payload)
    assert repeat.deduplicated and repeat.item_id == chat_item.item_id


async def test_heybox_short_fast_html_keeps_images(monkeypatch, tmp_path):
    candidate = heybox_parser.ArticleImageCandidate(
        url="https://example.org/post.jpg", caption="配图", width=800, height=600,
    )
    monkeypatch.setattr(heybox_parser, "get_shared_http_client", Mock())
    monkeypatch.setattr(heybox_parser, "safe_http_get", AsyncMock(return_value=httpx.Response(200, text="post")))
    monkeypatch.setattr(heybox_parser, "_parse_heybox_html_with_images",
                        lambda *_: ("攻略", "短图文" * 10, [], False, [candidate]))
    download = AsyncMock(return_value=([], None))
    monkeypatch.setattr(heybox_parser, "download_and_store_article_images", download)
    monkeypatch.setattr(heybox_parser, "save_offline_snapshot", AsyncMock(return_value=None))
    data = SimpleNamespace(raw_url="https://www.xiaoheihe.cn/app/bbs/link/123456",
                           item_id="post", extra_meta={}, user_note="")
    ctx = SimpleNamespace(settings=SimpleNamespace(enable_playwright=False), cookies={},
                          max_article_images=3, media_root=tmp_path)
    result = await heybox_parser.HeyboxParser().parse(data, ctx)
    download.assert_awaited_once()
    assert download.await_args.kwargs["candidates"] == [candidate]
    assert result.meta["images_total_found"] == 1


async def test_failed_resummary_keeps_structured_summary(box, monkeypatch):
    item = await box.item_service.ingest(IngestPayload(connector="web", raw_text="原始资料"))
    good = SummaryOutput(title="原题", tldr="有效摘要", blocks=[json.loads(BLOCK)])
    saved = good.model_dump_json()
    async with box.db.connect() as conn:
        await conn.execute(
            """UPDATE items SET parsed_title=?, parsed_content=?, summary_tldr=?, summary_blocks_json=?
               WHERE id=?""", (good.title, "正文" * 80, good.tldr, saved, item.item_id),
        )
        await conn.commit()
    fallback = SummaryOutput(title=good.title, tldr="（模型未返回内容）")
    summarize = AsyncMock(return_value=(fallback, True))
    monkeypatch.setattr(box.llm_service, "summarize_item", summarize)
    monkeypatch.setattr(box.llm_service, "audit_item_quality", AsyncMock(return_value=None))
    await box.queue_worker.process_item(QueueJob(item.item_id, reparse=False))
    summarize.assert_awaited_once()
    async with box.db.connect() as conn:
        rows = await conn.execute_fetchall(
            "SELECT summary_tldr, summary_blocks_json FROM items WHERE id=?", (item.item_id,),
        )
    assert tuple(rows[0]) == (good.tldr, saved)


def test_markdown_checkboxes_survive_json_recovery():
    raw = "## 本周行动\n\n- [ ] 整理资料\n- [ ] 完成验收"
    summary, fallback = parse_summary_output(raw, "行动")
    assert fallback and summary.blocks[0].type == "markdown_fallback"
    assert summary.blocks[0].markdown == raw


@pytest.mark.parametrize("status", ["ok", "failed"])
async def test_image_reaudit_loads_local_bytes_and_reports_result(box, monkeypatch, status):
    item = await box.item_service.ingest(IngestPayload(connector="web", raw_text="配图"))
    path = box.queue_worker.settings.media_path / "image.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    ))
    async with box.db.connect() as conn:
        await conn.execute("UPDATE items SET source_type='image', media_path=? WHERE id=?", (path.name, item.item_id))
        await conn.commit()
    audit = AsyncMock(return_value=QualityAuditOutput(quality_level="high", signal_score=5))
    if status == "failed":
        audit.side_effect = ValueError("audit error")
    publish = Mock()
    monkeypatch.setattr(box.llm_service, "audit_item_quality", audit)
    monkeypatch.setattr(box.queue_worker.event_bus, "publish", publish)
    await box.queue_worker._process_audit_only(QueueJob(item.item_id, audit_only=True))
    audit.assert_awaited_once()
    parsed = audit.await_args.args[0]
    assert isinstance(parsed, ParsedContent) and base64.b64decode(parsed.image_base64) == path.read_bytes()
    publish.assert_called_once()
    event, payload = publish.call_args.args
    assert (event, payload["item_id"], payload["status"]) == ("item_audited", item.item_id, status)


@pytest.mark.parametrize("scope", ["item", "kb"])
@pytest.mark.parametrize("visible", [True, False])
async def test_chat_hides_thinking_and_rejects_empty_answer(box, monkeypatch, scope, visible):
    llm = box.llm_service
    reply = "<think>internal</think>最终答案" if visible else "<think>only thoughts</think>"
    monkeypatch.setattr(llm, "_chat_complete", AsyncMock(return_value=reply))
    call = llm.chat_with_item("正文", [], "问题") if scope == "item" else llm.chat_with_kb("问题", [], [])
    if visible:
        result = await call
        assert (result[0] if scope == "item" else result) == "最终答案"
    else:
        with pytest.raises(ValueError):
            await call


async def test_clear_during_kb_inference_prevents_late_write(box, monkeypatch):
    service = box.item_service
    monkeypatch.setattr(service, "semantic_search", AsyncMock(return_value=SimpleNamespace(hits=[])))

    async def answer(**kwargs):
        if kwargs["question"] == "追问":
            assert len(kwargs["history"]) == 2
            await service.clear_kb_messages()
        return "回答"

    monkeypatch.setattr(box.llm_service, "chat_with_kb", answer)
    await service.chat_with_kb("首问")
    await service.chat_with_kb("追问")
    async with box.db.connect() as conn:
        assert not await conn.execute_fetchall("SELECT 1 FROM kb_chats")


async def test_mixed_radar_probe_is_partial(box, monkeypatch):
    platforms = ["heybox", "bilibili"]
    query = await box.radar_service.create_query(RadarQueryCreateRequest(keywords="游戏", platforms=platforms))
    outcomes = [
        SimpleNamespace(platform=name, ok=ok, fetched_count=0, candidates=[], error=None if ok else "timeout")
        for name, ok in zip(platforms, (True, False), strict=True)
    ]
    monkeypatch.setattr(radar_service, "probe_platforms_for_keywords", AsyncMock(return_value=outcomes))
    assert (await box.radar_service.probe_query(query.id)).status == "partial"


@pytest.mark.parametrize(("platform", "code", "status"), [
    ("zhihu", None, "unconfigured"), ("bilibili", 412, "restricted"),
    ("zhihu", 401, "invalid"), ("zhihu", 200, "valid"),
])
async def test_cookie_probe_status(monkeypatch, platform, code, status):
    monkeypatch.setattr(cookie_probe, "_cache", {})
    monkeypatch.setattr(cookie_probe, "_locks", {})
    get = AsyncMock(return_value=httpx.Response(code or 200, json={"id": "u1", "name": "测试"}))
    monkeypatch.setattr(cookie_probe, "get_shared_http_client", lambda: SimpleNamespace(get=get))
    result = await cookie_probe.probe_platform_cookie(platform, "ck1" if code else " ")
    assert result.status == status
    assert get.await_count == int(code is not None)



async def test_deleted_collection_disables_single_action_rule(box):
    service = box.collection_service
    collection = await service.create_collection(CollectionCreateRequest(name="资料"))
    async with box.db.connect() as conn:
        await conn.execute(
            """INSERT INTO auto_rules(id,name,actions_json,created_at,updated_at)
               VALUES ('r1','归档',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            (json.dumps({"add_collection_id": collection.id}),),
        )
        await conn.commit()
    assert await service.delete_collection(collection.id)
    async with box.db.connect() as conn:
        rows = await conn.execute_fetchall("SELECT is_enabled, actions_json FROM auto_rules WHERE id='r1'")
    assert rows[0]["is_enabled"] == 0
    assert json.loads(rows[0]["actions_json"]).get("add_collection_id") is None


@pytest.mark.parametrize("change", ["complete", "delete"])
async def test_digest_refreshes_after_todo_change(box, monkeypatch, change):
    service = box.digest_service
    bounds = digest_service.compute_period_bounds("daily", service.settings.tz, "2026-01-02")
    monkeypatch.setattr(digest_service, "compute_period_bounds", lambda *_: bounds)
    generate = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "generate", generate)
    blocks = {"todo_highlights": [{"todo_id": "t1", "is_completed": False}]} if change == "delete" else {}
    async with box.db.connect() as conn:
        await conn.execute(
            """INSERT INTO todos(id,title,created_at,updated_at) VALUES ('t1','整理','2026-01-01','2026-01-01')"""
        )
        await conn.execute(
            """INSERT INTO digests(id,digest_type,period_key,period_start,period_end,title,blocks_json,
               created_at,updated_at) VALUES ('d1','daily',?,?,?,'日报',?,'2026-01-02','2026-01-02')""",
            (*bounds[:3], json.dumps(blocks)),
        )
        await conn.commit()
    await service._scheduled_run("daily")
    generate.assert_awaited_once_with(digest_type="daily", force=False, skip_if_empty=True)
    generate.reset_mock()
    async with box.db.connect() as conn:
        if change == "complete":
            await conn.execute("UPDATE todos SET is_completed=1, updated_at='2026-01-03' WHERE id='t1'")
        else:
            await conn.execute("DELETE FROM todos WHERE id='t1'")
        await conn.commit()
    await service._scheduled_run("daily")
    generate.assert_awaited_once_with(digest_type="daily", force=True, skip_if_empty=True)


async def test_ui_hash_matches_health_etag_and_script_policy(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=str(tmp_path), access_token="tk1", app_secret="sec1"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/")
        health = await client.get("/health")
    assert page.status_code == health.status_code == 200
    digest = health.json()["ui_hash"]
    assert digest and page.headers["etag"] == f'"{digest}"'
    assert re.findall(r'<meta name="echobox-ui-hash" content="([^"]+)">', page.text) == [digest]
    assert len(re.findall(rb"<script\b", page.content, re.I)) == 1
    script, = re.findall(rb"<script>(.*?)</script>", page.content, re.S)
    signature = base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
    directives = [part.strip() for part in page.headers["content-security-policy"].split(";")]
    assert [part for part in directives if part.startswith("script-src")] == [
        f"script-src 'sha256-{signature}'", "script-src-attr 'none'",
    ]
