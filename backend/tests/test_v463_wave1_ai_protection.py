"""Offline Wave 1 regression cases. Only temporary databases and media are used."""
from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import APITimeoutError
from PIL import Image

from app.core.config import Settings
from app.main import create_app
from app.models.domain import ImageAttachment, ParsedContent, utc_now_iso
from app.models.schemas import (
    ExtractedTodo,
    ItemUpdateRequest,
    MarkdownFallbackBlock,
    PromptStudioConfig,
    PromptTuning,
    QualityAuditOutput,
    SummaryOutput,
)
from app.parsers.bilibili_parser import BilibiliParser, compose_videoshot_sheets
from app.parsers.snapshot_utils import _save_snapshot_sync, load_offline_snapshot_sync
from app.services import queue_worker
from app.services.llm_service import (
    InvalidModelOutput,
    LLMService,
    is_usable_summary,
    parse_summary_output,
    prepare_item_prompt,
)
from app.services.queue_worker import QueueJob, _MAX_AUDIT_ATTEMPTS

GOOD = SummaryOutput(title="原题", category="财经", tags=["利率"], tldr="降息25基点。")
HIGH = QualityAuditOutput(quality_level="high", signal_score=5, evidence_scope="full")
LOW = QualityAuditOutput(quality_level="low", signal_score=1, evidence_scope="full")


@pytest.fixture
async def box(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, data_dir=str(tmp_path), access_token="tk1", app_secret="sec1",
        default_llm_api_key="", enable_playwright=False,
    )
    c = create_app(settings).state.container
    await c.db.init()
    c.settings.media_path.mkdir(exist_ok=True, parents=True)

    async def offline(*args, **kwargs):
        pytest.fail("No external HTTP calls in Wave 1 tests")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    try:
        yield c
    finally:
        await c.queue_worker.stop()
        await c.db.close()
        await c.llm_service.close()


async def execute(c, sql, *params):
    async with c.db.connect() as conn:
        await conn.execute(sql, params)
        await conn.commit()


async def fetch(c, sql, *params):
    async with c.db.connect() as conn:
        return await conn.execute_fetchall(sql, params)


async def seed(c, iid="clip", **changes):
    now = utc_now_iso()
    fields = dict(
        id=iid, connector="app_manual", source_type="web", status="completed",
        parsed_title=GOOD.title, parsed_content="原文资料" * 100, parsed_meta_json="{}",
        summary_tldr=GOOD.tldr, summary_blocks_json=GOOD.model_dump_json(),
        category=GOOD.category, tags_json=json.dumps(GOOD.tags), created_at=now, updated_at=now,
    )
    fields.update(changes)
    await execute(c, f"INSERT INTO items ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                  *fields.values())


async def item(c, iid="clip"):
    return (await fetch(c, "SELECT * FROM items WHERE id=?", iid))[0]


def use_parser(c, monkeypatch, parse):
    parser = SimpleNamespace(parse=parse)
    monkeypatch.setattr(c.parser_registry, "resolve", lambda *a, **kw: parser)


def models(c, monkeypatch, summary=GOOD, audit=HIGH):
    summarize = AsyncMock(return_value=(summary, False))
    check = AsyncMock(return_value=audit)
    monkeypatch.setattr(c.llm_service, "summarize_item", summarize)
    monkeypatch.setattr(c.llm_service, "audit_item_quality", check)
    return summarize, check


@pytest.mark.parametrize("raw", [
    "", " ", "<think>只有思考</think>", "嗯", "好！", "OK", "...？！", "### ***",
    "嗯好的", "# 总结\n- 嗯", '> - **"schema_version"**: 1,',
    '"schema_version": 1,', '- "schema_version": 1,', '> - "tldr": "未闭合', "1. \"blocks\": [",
    '{"title":"核心要点","tldr":"好","blocks":[]}',
    '{"blocks":[{"type":"key_points","items":["", "  ", "嗯"]}]}',
    '{"blocks":[{"type":"entities","items":[{"label":"价格","value":""}]}]}',
    '{"blocks":[{"type":"note_highlight","content":"..."}]}',
    '{"blocks":[{"type":"timeline","items":[{"time_sec":1,"summary":" "}]}]}',
    '{"title":"核心要点","extracted_todos":[{"title":"跟进回款"}]}',
])
def test_reject_unusable_display_content(raw):
    summary, fallback = parse_summary_output(raw, "资料标题")
    assert not is_usable_summary(summary, fallback, "资料标题")


def test_dense_short_and_markdown_remain_displayable():
    for raw, expected in [('{"tldr":"降息25bp"}', False), ("停牌。", True),
                          ("## 行动\n- [ ] 周五提交报告", True),
                          ('{"blocks":[{"type":"key_points","items":["增长3%"]}]}', False)]:
        saved, fallback = parse_summary_output(raw, "原标题")
        assert fallback is expected and is_usable_summary(saved, fallback, "原标题")
    fake = SummaryOutput(blocks=[MarkdownFallbackBlock(markdown="工厂停产三天")])
    assert not is_usable_summary(fake, False)
    assert is_usable_summary(fake, True)


async def test_todos_filtered_before_final_acceptance(box, monkeypatch):
    llm = box.llm_service
    studio = PromptStudioConfig(global_tuning=PromptTuning(todo_mode="off"))
    monkeypatch.setattr(llm.settings_service, "get_prompt_studio", AsyncMock(return_value=studio))
    parsed = ParsedContent("web", "合同", "合同约定明天寄送发票。")
    todo = {"title": "寄送发票", "due_hint": "明天", "priority": "high"}
    payload = {"title": "核心要点", "extracted_todos": [todo]}
    reply = AsyncMock(return_value=json.dumps(payload))
    monkeypatch.setattr(llm, "_item_completion", reply)
    with pytest.raises(InvalidModelOutput):
        await llm.summarize_item(parsed)
    payload["tldr"] = "发票明天寄出。"
    reply.return_value = json.dumps(payload)
    summary, fallback = await llm.summarize_item(parsed)
    assert not fallback and not summary.extracted_todos
    studio.global_tuning.todo_mode = "explicit"
    summary, _ = await llm.summarize_item(parsed, created_at="2026-12-01T00:00:00Z")
    assert summary.extracted_todos[0].priority == "high"
    assert summary.extracted_todos[0].due_date == "2026-12-02"


def response(content, reason="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=content), finish_reason=reason,
    )])


@pytest.fixture
def chat(monkeypatch):
    config = {"text": {"api_key": "k1", "base_url": "https://example.invalid", "model": "fixture"}}
    create = AsyncMock()
    llm = LLMService(SimpleNamespace(get_llm_config=AsyncMock(return_value=config)))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm, "_get_client", lambda *a: client)
    return llm, create


@pytest.mark.parametrize("replies", [
    [SimpleNamespace(choices=[])], [response("  ")], [response("...？！")], [response("<think>推理</think>")],
    [response(None, "length"), response("", "length")],
    [response('{"tldr":', "length"), response('{"tldr":"未结束', "length")],
])
async def test_empty_and_bounded_length_retry(chat, replies):
    llm, create = chat
    create.side_effect = replies
    with pytest.raises(InvalidModelOutput):
        await llm._chat_complete("text", [], operation="summarize", max_tokens=4096, item_id="clip")
    assert [call.kwargs["max_tokens"] for call in create.await_args_list] == [4096, 8192][:len(replies)]


async def test_empty_length_retry_recovers_valid_result(chat):
    llm, create = chat
    create.side_effect = [response("  ", "length"), response(GOOD.model_dump_json())]
    assert await llm._chat_complete("text", [], operation="summarize", item_id="clip") == GOOD.model_dump_json()
    assert create.await_count == 2
    assert create.await_args_list[1].kwargs["max_tokens"] > create.await_args_list[0].kwargs["max_tokens"]


async def test_json_mode_requires_specific_error_and_success_then_expires(chat):
    llm, create = chat
    create.side_effect = ValueError("unsupported parameter: temperature")
    with pytest.raises(ValueError, match="temperature"):
        await llm._chat_complete("text", [], operation="summarize", item_id="clip")
    assert create.await_count == 1 and not llm._no_json_mode_models
    echo = ValueError("unsupported parameter: temperature, request includes response_format=json_object")
    assert not llm._json_mode_rejected(echo)
    structured = ValueError("invalid response_format")
    setattr(structured, "body", {"error": {"param": "temperature", "message": "invalid response_format"}})
    assert not llm._json_mode_rejected(structured)
    unsupported = ValueError("unsupported parameter: response_format json_object")
    create.side_effect = [unsupported, response(" ")]
    with pytest.raises(InvalidModelOutput):
        await llm._chat_complete("text", [], operation="summarize", item_id="clip")
    assert not llm._no_json_mode_models
    create.side_effect = [unsupported, ValueError("provider offline")]
    with pytest.raises(ValueError, match="offline"):
        await llm._chat_complete("text", [], operation="summarize", item_id="clip")
    assert not llm._no_json_mode_models
    good = response('{"tldr":"明天停运"}')
    create.side_effect = [unsupported, good, good, good]
    await llm._chat_complete("text", [])
    key, expiry = next(iter(llm._no_json_mode_models.items()))
    assert 0 < expiry - time.monotonic() <= 1800
    await llm._chat_complete("text", [])
    llm._no_json_mode_models[key] = time.monotonic() - 1
    await llm._chat_complete("text", [])
    assert ["response_format" in call.kwargs for call in create.await_args_list[-4:]] == [True, False, False, True]


async def test_incremental_migrations_keep_legacy_rows_and_optional_fields(box):
    await seed(box, degraded_reason="llm_json_fallback", status="degraded")
    columns = ("audit_status", "audit_attempts", "audit_next_retry_at", "audit_error",
               "audit_input_fingerprint", "summary_degraded_reason")
    for name in columns:
        await execute(box, f"ALTER TABLE items DROP COLUMN {name}")
    await box.db.init()
    await box.db.init()
    row = await item(box)
    assert row["summary_blocks_json"] == GOOD.model_dump_json()
    assert row["audit_status"] is None and row["audit_attempts"] == 0
    assert row["summary_degraded_reason"] == row["degraded_reason"] == "llm_json_fallback"
    await execute(box, "UPDATE items SET audit_status='failed',audit_attempts=2,audit_error='鉴真超时'")
    box.db.bump_version()
    for full in (True, False):
        detail = await box.item_service.get_detail("clip", include_content=full)
        assert (detail.audit_status, detail.audit_attempts, detail.audit_error) == ("failed", 2, "鉴真超时")
    assert not await fetch(box, "PRAGMA foreign_key_check")


async def test_audit_timeout_persists_and_retries_only_stage_two(box, monkeypatch):
    await seed(box)
    summary = GOOD.model_copy(update={"extracted_todos": [ExtractedTodo(title="核对利率")]})
    summarize, check = models(box, monkeypatch, summary=summary)
    worker = box.queue_worker
    monkeypatch.setattr(queue_worker, "_AUDIT_TIMEOUT_SEC", 0.04)

    async def slow(*args, **kwargs):
        await asyncio.sleep(3)

    check.side_effect = slow
    await worker.process_item(QueueJob("clip", reparse=False))
    row = await item(box)
    assert row["status"] == "completed" and row["audit_status"] == "failed"
    assert row["audit_error"] == "鉴真超时" and row["audit_attempts"] == 1
    assert row["audit_next_retry_at"] and row["audit_input_fingerprint"]
    assert worker._queued_jobs["clip"].audit_only and "clip" in worker._delayed
    assert (await fetch(box, "SELECT title FROM todos"))[0][0] == "核对利率"
    await worker.stop()
    await execute(box, "UPDATE items SET audit_next_retry_at='2001-01-01T00:00:00Z'")
    check.side_effect = None
    monkeypatch.setattr(box.parser_registry, "resolve", Mock(side_effect=AssertionError("must not parse")))
    await worker.start()
    await asyncio.wait_for(worker._queue.join(), timeout=5)
    row = await item(box)
    assert row["quality_level"] == "high" and row["audit_status"] == "completed"
    assert row["audit_attempts"] == 2 and not row["audit_error"] and not row["audit_next_retry_at"]
    assert check.await_count == 2 and summarize.await_count == 1 and not worker.pending_count
    box.parser_registry.resolve.assert_not_called()


async def test_recovery_filters_manual_terminal_unconfigured_and_exhausted(box):
    for status in ("pending", "running", "failed", "completed", "unconfigured", "skipped"):
        await seed(box, status, status="degraded", audit_status=status)
    await seed(box, "manual", audit_status="pending", quality_level="low", quality_override=1)
    await seed(box, "limit", audit_status="failed", audit_attempts=_MAX_AUDIT_ATTEMPTS)
    worker = box.queue_worker
    assert await worker.recover_pending() == 3
    assert await worker.recover_pending() == 0
    assert set(worker._queued_jobs) == {"pending", "running", "failed"}
    assert all(job.audit_only and not job.reparse for job in worker._queued_jobs.values())


async def test_invalid_audit_stops_at_limit_and_keeps_same_evidence_rating(box, monkeypatch):
    await seed(box, quality_level="high", signal_score=5, quality_audit_json=HIGH.model_dump_json())
    _, check = models(box, monkeypatch)
    check.side_effect = ValueError("private provider detail")
    worker = box.queue_worker
    for attempt in range(1, _MAX_AUDIT_ATTEMPTS + 1):
        await worker.process_item(QueueJob("clip", audit_only=True))
        row = await item(box)
        assert row["audit_status"] == "failed" and row["audit_attempts"] == attempt
        assert "private provider" not in row["audit_error"]
        assert row["quality_level"] == "high" and row["quality_audit_json"] == HIGH.model_dump_json()
        assert bool(row["audit_next_retry_at"]) == (attempt < _MAX_AUDIT_ATTEMPTS)
        await worker.stop()
    assert await worker.recover_pending() == 0


async def test_unconfigured_then_fast_skip_are_distinct(box, monkeypatch):
    await seed(box, source_type="text", summary_blocks_json=None, summary_tldr=None, parsed_content="下周开会")
    await box.queue_worker.process_item(QueueJob("clip", reparse=False))
    row = await item(box)
    assert row["audit_status"] == "unconfigured" and row["quality_level"] is None
    assert row["status"] == "completed" and json.loads(row["parsed_meta_json"])["local_summary_only"]
    await seed(box, "fast")
    studio = PromptStudioConfig(global_tuning=PromptTuning(audit_mode="fast"))
    monkeypatch.setattr(box.llm_service.settings_service, "get_prompt_studio", AsyncMock(return_value=studio))
    monkeypatch.setattr(box.llm_service, "summarize_item", AsyncMock(return_value=(GOOD, False)))
    monkeypatch.setattr(box.llm_service, "_chat_complete", AsyncMock(side_effect=AssertionError))
    await box.queue_worker.process_item(QueueJob("fast", reparse=False))
    fast = await item(box, "fast")
    assert (fast["audit_status"], fast["quality_level"], fast["signal_score"]) == ("skipped", "normal", 3)
    box.llm_service._chat_complete.assert_not_awaited()


async def test_quarantine_only_confirmed_low_never_manual_or_completed_todos(box, monkeypatch):
    await seed(box)
    for title, manual, completed in (("open", 0, 0), ("manual", 1, 0), ("done", 0, 1)):
        await execute(box, """INSERT INTO todos(id,item_id,title,is_manual,is_completed,created_at,updated_at)
                            VALUES (?,'clip',?,?,?,?,?)""", title, title, manual, completed, utc_now_iso(), utc_now_iso())
    _, check = models(box, monkeypatch, audit=LOW)
    check.side_effect = ValueError("invalid audit")
    await box.queue_worker.process_item(QueueJob("clip", audit_only=True))
    assert len(await fetch(box, "SELECT * FROM todos")) == 3
    await box.queue_worker.stop()
    check.side_effect = None
    await box.queue_worker.process_item(QueueJob("clip", audit_only=True))
    assert {r["title"] for r in await fetch(box, "SELECT * FROM todos")} == {"manual", "done"}
    await box.item_service.update_item("clip", ItemUpdateRequest(quality_level="high", quality_override=True))
    await box.queue_worker.process_item(QueueJob("clip", audit_only=True))
    row = await item(box)
    assert row["quality_level"] == "high" and row["quality_override"] == 1
    assert check.await_count == 2


async def test_cached_bad_summary_cannot_be_promoted_by_timeout_then_empty(box, monkeypatch):
    marker = "llm_json_fallback"
    bad = SummaryOutput(title=GOOD.title, tldr="嗯", blocks=[MarkdownFallbackBlock(markdown="嗯")])
    await seed(box, degraded_reason=marker, status="degraded", summary_tldr="嗯",
               summary_blocks_json=bad.model_dump_json(), summary_degraded_reason=marker)
    summarize, check = models(box, monkeypatch)
    worker = box.queue_worker
    job = QueueJob("clip", reparse=False)
    summarize.side_effect = APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))
    with pytest.raises(APITimeoutError) as failure:
        await worker.process_item(job)
    await worker._record_failure(job, failure.value)
    row = await item(box)
    assert row["degraded_reason"] == row["summary_degraded_reason"] == marker
    assert row["status"] == "pending" and row["retry_reparse"] == 0
    await worker.stop()
    await execute(box, "UPDATE items SET retry_count=3")
    summarize.side_effect = None
    summarize.return_value = parse_summary_output("", GOOD.title)
    await worker.process_item(job)
    row = await item(box)
    assert row["status"] != "completed" and row["degraded_reason"] == row["summary_degraded_reason"] == marker
    check.assert_not_awaited()
    summarize.return_value = (GOOD, False)
    await worker.process_item(job)
    row = await item(box)
    assert row["status"] == "completed" and row["summary_tldr"] == GOOD.tldr
    assert row["degraded_reason"] is None and row["summary_degraded_reason"] is None


async def test_exhausted_invalid_reparse_does_not_half_commit_or_publish_new_data(box, monkeypatch):
    await seed(box)
    summarize, check = models(box, monkeypatch)
    worker = box.queue_worker
    await worker.process_item(QueueJob("clip", reparse=False))
    await execute(box, "UPDATE items SET retry_count=3")
    before = await item(box)
    index = [tuple(r) for r in await fetch(box, "SELECT * FROM items_fts WHERE item_id='clip'")]
    assert index
    use_parser(box, monkeypatch, AsyncMock(return_value=ParsedContent("web", "错误新标题", "新网页" * 100)))
    summarize.return_value = (SummaryOutput(title="新标题", category="其他", tags=["新标签"], tldr="嗯"), False)
    publish = Mock()
    monkeypatch.setattr(worker.event_bus, "publish", publish)
    await worker.process_item(QueueJob("clip"))
    after = await item(box)
    for key in ("parsed_title", "parsed_content", "category", "tags_json", "summary_tldr",
                "summary_blocks_json", "quality_level", "quality_audit_json", "audit_input_fingerprint"):
        assert before[key] == after[key]
    assert after["status"] == "completed" and "保留" in after["error_message"]
    assert index == [tuple(r) for r in await fetch(box, "SELECT * FROM items_fts WHERE item_id='clip'")]
    assert check.await_count == 1
    assert not any(call.args[0] in ("item_parsed", "item_completed") for call in publish.call_args_list)


def write_media(root, revision):
    gallery = f"clip_{revision}_shot1.webp"
    thumb = f"clip_{revision}_thumb.webp"
    snapshot = f"clip_{revision}_snapshot.json"
    for path in (gallery, thumb, snapshot):
        (root / path).write_bytes(revision.encode())
    return {"gallery": [{"path": gallery}], "snapshot_path": snapshot}, thumb


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(("body", "error"), [
    ("失败占位页" * 3, None), ("HTTP 412 Precondition Failed", None),
    ("请完成验证码后重新访问", "heybox_captcha_required"), ("", None),
])
async def test_preserve_18510_chars_even_with_llm_fallback(box, monkeypatch, body, error):
    root = box.settings.media_path
    meta, thumb = write_media(root, "old")
    before = files(root)
    original = "一" * 18510
    await seed(box, status="degraded", parsed_content=original, degraded_reason="llm_json_fallback",
               parsed_meta_json=json.dumps(meta), thumb_path=thumb, has_snapshot=1)

    async def parse(data, ctx):
        new, cover = write_media(ctx.media_root, "new")
        return ParsedContent("web", "失败", body, meta=new, thumb_path=cover, degraded_reason=error)

    use_parser(box, monkeypatch, parse)
    summarize, _ = models(box, monkeypatch)
    assert await box.item_service.retry_item("clip", reparse=True)
    await box.queue_worker.start()
    await asyncio.wait_for(box.queue_worker._queue.join(), 5)
    row = await item(box)
    saved = json.loads(row["parsed_meta_json"])
    assert row["parsed_content"] == original and row["thumb_path"] == thumb and row["has_snapshot"] == 1
    assert row["status"] == "degraded" and row["degraded_reason"] == "llm_json_fallback"
    assert saved["last_reparse_error"] and all(saved[key] == value for key, value in meta.items())
    assert files(root) == before
    summarize.assert_not_awaited()


async def test_successful_recovery_adopts_new_snapshot_and_retires_old_files(box, monkeypatch):
    root = box.settings.media_path
    old, thumb = write_media(root, "old")
    await seed(box, status="degraded", degraded_reason="web_fetch_error", parsed_content="缺失",
               parsed_meta_json=json.dumps(old), has_snapshot=1, thumb_path=thumb)
    before = files(root)

    async def parse(data, ctx):
        meta, new_thumb = write_media(ctx.media_root, "new")
        (ctx.media_root / "clip_unused_cover.webp").write_bytes(b"unused")
        return ParsedContent("web", "新标题", "完整恢复" * 200, meta=meta, thumb_path=new_thumb)

    use_parser(box, monkeypatch, parse)
    _, check = models(box, monkeypatch, summary=SummaryOutput(title="恢复成功", tldr="已取得完整正文。"))

    async def summarize(*a, **kw):
        assert all((root / path).read_bytes() == data for path, data in before.items())
        assert (await item(box))["parsed_content"] == "缺失"
        return SummaryOutput(title="恢复成功", tldr="已取得完整正文。"), False

    monkeypatch.setattr(box.llm_service, "summarize_item", summarize)
    await box.queue_worker.process_item(QueueJob("clip"))
    row = await item(box)
    assert row["parsed_content"] == "完整恢复" * 200 and row["summary_tldr"] == "已取得完整正文。"
    assert row["quality_level"] == "high" and row["audit_status"] == "completed"
    assert set(files(root)) == {"clip_new_snapshot.json", "clip_new_thumb.webp", "clip_new_shot1.webp"}
    check.assert_awaited_once()


@pytest.mark.parametrize("failure", ["parse", "cancel-parse", "cancel-summary", "commit"])
async def test_aborted_attempt_owns_only_new_files(box, monkeypatch, failure):
    root = box.settings.media_path
    meta, thumb = write_media(root, "old")
    await seed(box, parsed_meta_json=json.dumps(meta), has_snapshot=1, thumb_path=thumb)
    before = files(root)

    async def parse(data, ctx):
        new, cover = write_media(ctx.media_root, "new")
        if failure == "parse":
            raise RuntimeError("parse")
        if failure == "cancel-parse":
            raise asyncio.CancelledError
        return ParsedContent("web", "新标题", "新正文" * 300, meta=new, thumb_path=cover)

    use_parser(box, monkeypatch, parse)
    summarize, _ = models(box, monkeypatch)
    if failure == "cancel-summary":
        summarize.side_effect = asyncio.CancelledError
    if failure == "commit":
        await execute(box, """CREATE TRIGGER reject_body BEFORE UPDATE OF parsed_content ON items
                              BEGIN SELECT RAISE(ABORT, 'reject'); END""")
    error = (asyncio.CancelledError if failure.startswith("cancel")
             else sqlite3.IntegrityError if failure == "commit" else RuntimeError)
    with pytest.raises(error):
        await box.queue_worker.process_item(QueueJob("clip"))
    row = await item(box)
    assert json.loads(row["parsed_meta_json"]) == meta and row["thumb_path"] == thumb
    assert files(root) == before


def test_same_month_snapshots_keep_legacy_and_previous_bytes(tmp_path):
    legacy = tmp_path / "clip_snapshot.json"
    legacy.write_text('{"version":1,"body_text":"old"}', encoding="utf-8")
    first = _save_snapshot_sync("clip", tmp_path, {"version": 1, "body_text": "one"})
    old_bytes = (tmp_path / first).read_bytes()
    second = _save_snapshot_sync("clip", tmp_path, {"version": 1, "body_text": "two"})
    assert first != second and (tmp_path / first).read_bytes() == old_bytes
    for rel, expected in [(legacy.name, "old"), (first, "one"), (second, "two")]:
        assert load_offline_snapshot_sync(rel, tmp_path)["body_text"] == expected


def test_same_month_covers_and_keyframes_are_unique(tmp_path):
    def make(color):
        buf = io.BytesIO()
        Image.new("RGB", (960, 540), color).save(buf, format="JPEG")
        raw = buf.getvalue()
        cover = BilibiliParser._save_cover_thumb_sync(raw, "clip", tmp_path)
        attachments, gallery = compose_videoshot_sheets(
            sheet_bytes_list=[raw], img_x_len=2, img_y_len=2, img_x_size=480, img_y_size=270,
            timestamps=[10, 60, 120], item_id="clip", media_root=tmp_path, max_sheets=2,
        )
        assert attachments and gallery
        return cover, gallery[0]["path"]

    first = make((60, 120, 220))
    before = files(tmp_path)
    second = make((200, 120, 60))
    assert set(first).isdisjoint(second)
    assert all((tmp_path / name).read_bytes() == data for name, data in before.items())


@pytest.mark.parametrize("change", ["user_note", "parsed_content"])
async def test_inflight_material_change_rejects_stale_low_and_requeues(box, monkeypatch, change):
    await seed(box)
    await execute(box, """INSERT INTO todos(id,item_id,title,is_manual,is_completed,created_at,updated_at)
                          VALUES ('task','clip','任务',0,0,?,?)""", utc_now_iso(), utc_now_iso())

    async def audit(*args, **kwargs):
        await execute(box, f"UPDATE items SET {change}='新的证据' WHERE id='clip'")
        return LOW

    monkeypatch.setattr(box.llm_service, "audit_item_quality", audit)
    await box.queue_worker.process_item(QueueJob("clip", audit_only=True))
    row = await item(box)
    assert row["audit_status"] == "pending" and not row["quality_level"]
    assert row[change] == "新的证据" and box.queue_worker._queued_jobs["clip"].audit_only
    assert (await fetch(box, "SELECT COUNT(*) FROM todos"))[0][0] == 1


@pytest.mark.parametrize("change", ["unchanged", "changed", "manual"])
async def test_fingerprint_not_length_controls_verdict_on_failure(box, monkeypatch, change):
    await seed(box)
    _, check = models(box, monkeypatch)
    worker = box.queue_worker
    await worker.process_item(QueueJob("clip", reparse=False))
    before = await item(box)
    if change == "manual":
        await box.item_service.update_item("clip", ItemUpdateRequest(quality_level="high", quality_override=True))
    check.side_effect = ValueError("bad audit")
    body = before["parsed_content"] if change == "unchanged" else "新" * len(before["parsed_content"])
    use_parser(box, monkeypatch, AsyncMock(return_value=ParsedContent("web", "第二版", body)))
    await worker.process_item(QueueJob("clip"))
    row = await item(box)
    assert row["parsed_content"] == body
    assert row["quality_level"] == (None if change == "changed" else "high")
    if change == "manual":
        assert row["quality_override"] and "clip" not in worker._delayed
    else:
        assert row["audit_status"] == "failed"
        assert (row["audit_input_fingerprint"] == before["audit_input_fingerprint"]) == (change == "unchanged")


async def test_queue_merges_manual_request_and_backfill_counts_real_acceptance(box, monkeypatch):
    await seed(box)
    await seed(box, "other")
    worker = box.queue_worker
    assert await worker.enqueue("clip", reparse=False)
    assert await box.item_service.audit_item("clip")
    job = worker._queued_jobs["clip"]
    assert job.force_audit and not job.audit_only
    assert (await box.item_service.audit_backfill_unaudited()).queued == 1
    assert (await box.item_service.audit_backfill_unaudited()).queued == 0
    assert await box.item_service.audit_item("missing") is None
    _, check = models(box, monkeypatch)
    await worker.start()
    await asyncio.wait_for(worker._queue.join(), 5)
    assert check.await_count == 2
    assert (await item(box))["audit_status"] == (await item(box, "other"))["audit_status"] == "completed"


async def test_manual_audit_while_full_job_runs_executes_after_it(box, monkeypatch):
    await seed(box)
    worker = box.queue_worker
    summarize, check = models(box, monkeypatch)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def paused(*a, **kw):
        entered.set()
        await resume.wait()
        return GOOD, False

    summarize.side_effect = paused
    await worker.enqueue("clip", reparse=False)
    await worker.start()
    await asyncio.wait_for(entered.wait(), 3)
    assert await box.item_service.audit_item("clip")
    assert worker._queued_jobs["clip"].audit_only and worker._queued_jobs["clip"].force_audit
    resume.set()
    await asyncio.wait_for(worker._queue.join(), 5)
    assert summarize.await_count == 1 and check.await_count == 2



def configure_vision(c, monkeypatch, enabled=True):
    slot = {"api_key": "k1", "base_url": "https://example.invalid", "model": "fixture"}
    config = {"text": slot, "vision": slot if enabled else {}}
    monkeypatch.setattr(c.settings_service, "get_llm_config", AsyncMock(return_value=config))


@pytest.mark.parametrize("source, hint", [
    ("douyin", "【图文配图说明】已提取并附带 1 张抖音图文配图，请结合图中的文字。"),
    ("heybox", "【文章配图说明】已提取并附带 1 张压缩配图。"),
    ("bilibili", "【视频关键画面说明】已附带 1 张按时间轴均匀采样的视频关键帧拼图。"),
])
async def test_auto_audit_sends_gallery_then_protects_visual_if_lost(box, monkeypatch, source, hint):
    configure_vision(box, monkeypatch)
    picture: Path = box.settings.media_path / "clip_photo.webp"
    picture.write_bytes(b"visual evidence")
    await seed(box, source_type=source, parsed_content=f"正文资料\n{hint}",
               parsed_meta_json=json.dumps({"gallery": [{"path": picture.name, "caption": "证据"}]}))
    llm = box.llm_service
    monkeypatch.setattr(llm, "summarize_item", AsyncMock(return_value=(GOOD, False)))
    complete = AsyncMock(return_value=HIGH.model_dump_json())
    monkeypatch.setattr(llm, "_chat_complete", complete)
    worker = box.queue_worker
    await worker.process_item(QueueJob("clip", reparse=False))
    before = await item(box)
    assert before["audit_status"] == "completed"
    assert json.loads(before["quality_audit_json"])["evidence_scope"] == "visual"
    call = complete.await_args.kwargs
    assert call["slot"] == "vision" and call["operation"] == "quality_audit"
    parts = call["messages"][1]["content"]
    assert any(part["type"] == "image_url" for part in parts) and hint in parts[0]["text"]
    picture.unlink()
    complete.return_value = LOW.model_dump_json()
    await worker.process_item(QueueJob("clip", audit_only=True, force_audit=True))
    row = await item(box)
    assert row["quality_audit_json"] == before["quality_audit_json"] and row["quality_level"] == "high"
    assert row["audit_input_fingerprint"] == before["audit_input_fingerprint"]
    assert row["audit_status"] == "skipped" and complete.await_count == 1


@pytest.mark.parametrize("vision, include, rejected", [(False, True, False), (True, False, False), (True, True, True)])
async def test_gallery_text_evidence_is_partial_and_never_claims_images(box, monkeypatch, vision, include, rejected):
    configure_vision(box, monkeypatch, enabled=vision)
    llm = box.llm_service
    parsed = ParsedContent("heybox", "利率", "利率下调。\n【文章配图说明】已提取并附带 1 张压缩配图。",
                           images=[ImageAttachment(base64_data="YWJj")])
    replies = [HIGH.model_dump_json()]
    if rejected:
        replies.insert(0, ValueError("unsupported image format"))
    chat = AsyncMock(side_effect=replies)
    monkeypatch.setattr(llm, "_chat_complete", chat)
    audit = await llm.audit_item_quality(parsed, GOOD, include_gallery=include)
    assert audit.evidence_scope == "partial"
    assert [call.kwargs["slot"] for call in chat.await_args_list] == (["vision", "text"] if rejected else ["text"])
    text = chat.await_args.kwargs["messages"][1]["content"]
    assert isinstance(text, str) and "partial" in text and "利率下调" in text and "附带" not in text
    if not include:
        return
    prompt = await prepare_item_prompt(llm.settings_service, parsed)
    assert ("附带" in prompt.user) == vision
    chat.side_effect = [ValueError("unsupported image format"), GOOD.model_dump_json()] if vision else [GOOD.model_dump_json()]
    await llm._item_completion(parsed, prompt, "summarize", "clip")
    text = chat.await_args.kwargs["messages"][1]["content"]
    assert chat.await_args.kwargs["slot"] == "text" and "附带" not in text and "利率下调" in text


async def test_missing_legacy_visual_gallery_on_cached_refresh_keeps_verdict(box, monkeypatch):
    prior = HIGH.model_copy(update={"evidence_scope": "visual"})
    await seed(box, source_type="douyin", quality_level="high", quality_audit_json=prior.model_dump_json(),
               parsed_meta_json=json.dumps({"gallery": ["missing.webp"]}))
    _, check = models(box, monkeypatch, audit=LOW)
    await box.queue_worker.process_item(QueueJob("clip", reparse=False))
    row = await item(box)
    assert row["quality_level"] == "high" and row["quality_audit_json"] == prior.model_dump_json()
    check.assert_not_awaited()


async def test_accepted_audit_intent_survives_restart_before_dequeue(box, monkeypatch):
    await seed(box, "single", audit_status="completed", quality_level="high")
    await seed(box, "batch", audit_status="failed", audit_attempts=_MAX_AUDIT_ATTEMPTS)
    assert await box.item_service.audit_item("single")
    assert (await box.item_service.audit_backfill_unaudited()).queued == 1
    waiting = await fetch(box, "SELECT id FROM items WHERE audit_status='pending' AND audit_attempts=0")
    assert {r["id"] for r in waiting} == {"batch", "single"}
    # A fresh worker has no in-memory queue or timers.
    c = box
    new = queue_worker.QueueWorker(c.db, c.settings, c.settings_service, c.parser_registry,
                                   c.llm_service, c.queue_worker.connectors)
    summarize, check = models(box, monkeypatch)
    try:
        await new.start()
        await asyncio.wait_for(new._queue.join(), 5)
        assert check.await_count == 2
        summarize.assert_not_awaited()
        assert len(await fetch(box, "SELECT id FROM items WHERE audit_status='completed'")) == 2
    finally:
        await new.stop()


async def test_retired_photo_still_referenced_by_another_item(box, monkeypatch):
    root = box.settings.media_path
    old, thumb = write_media(root, "old")
    shared = old["gallery"][0]["path"]
    await seed(box, parsed_meta_json=json.dumps(old), thumb_path=thumb)
    await seed(box, "second", parsed_meta_json=json.dumps({"gallery": [shared]}))
    models(box, monkeypatch)
    use_parser(box, monkeypatch, AsyncMock(return_value=ParsedContent("web", "新题", "完整新正文" * 200)))
    await box.queue_worker.process_item(QueueJob("clip"))
    assert (await item(box))["parsed_title"] == GOOD.title
    assert files(root) == {shared: b"old"}


async def test_gallery_changed_in_flight_cannot_apply_obsolete_low(box, monkeypatch):
    root = box.settings.media_path
    picture = root / "clip_asset.webp"
    picture.write_bytes(b"before")
    await seed(box, source_type="douyin", parsed_meta_json=json.dumps({"gallery": [picture.name]}))

    async def audit(parsed, *a, **kw):
        assert parsed.images and kw["include_gallery"]
        picture.write_bytes(b"after!")
        return LOW.model_copy(update={"evidence_scope": "visual"})

    monkeypatch.setattr(box.llm_service, "audit_item_quality", audit)
    await box.queue_worker.process_item(QueueJob("clip", audit_only=True))
    row = await item(box)
    assert row["audit_status"] == "pending" and not row["quality_level"]
    assert box.queue_worker._queued_jobs["clip"].audit_only


async def test_forced_audit_merged_into_fast_full_job_calls_model(box, monkeypatch):
    await seed(box)
    configure_vision(box, monkeypatch, enabled=False)
    studio = PromptStudioConfig(global_tuning=PromptTuning(audit_mode="fast"))
    monkeypatch.setattr(box.settings_service, "get_prompt_studio", AsyncMock(return_value=studio))
    monkeypatch.setattr(box.llm_service, "summarize_item", AsyncMock(return_value=(GOOD, False)))
    chat = AsyncMock(return_value=HIGH.model_dump_json())
    monkeypatch.setattr(box.llm_service, "_chat_complete", chat)
    worker = box.queue_worker
    await worker.enqueue("clip", reparse=False)
    assert await box.item_service.audit_item("clip")
    await worker.start()
    await asyncio.wait_for(worker._queue.join(), 5)
    assert (await item(box))["quality_level"] == "high"
    chat.assert_awaited_once()


async def test_cancel_while_snapshot_thread_is_writing_leaves_no_files(box, monkeypatch):
    import threading
    from app.parsers import snapshot_utils

    await seed(box)
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    finish = threading.Event()

    def delayed_save(*args):
        loop.call_soon_threadsafe(writing.set)
        assert finish.wait(timeout=4)
        return _save_snapshot_sync(*args)

    monkeypatch.setattr(snapshot_utils, "_save_snapshot_sync", delayed_save)

    async def parse(data, ctx):
        await snapshot_utils.save_offline_snapshot(
            item_id=data.item_id, media_root=ctx.media_root, source_type="web",
            original_url="https://example.invalid", title="示例", body_text="新正文",
        )
        pytest.fail("parser should be cancelled")

    use_parser(box, monkeypatch, parse)
    task = asyncio.create_task(box.queue_worker.process_item(QueueJob("clip")))
    await asyncio.wait_for(writing.wait(), 3)
    task.cancel()
    await asyncio.sleep(0)
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert files(box.settings.media_path) == {}


async def test_failed_manual_deep_audit_stays_deep_and_stops_after_limit(box, monkeypatch):
    await seed(box)
    configure_vision(box, monkeypatch, enabled=False)
    studio = PromptStudioConfig(global_tuning=PromptTuning(audit_mode="fast"))
    monkeypatch.setattr(box.settings_service, "get_prompt_studio", AsyncMock(return_value=studio))
    chat = AsyncMock(side_effect=APITimeoutError(request=httpx.Request("POST", "https://example.invalid")))
    monkeypatch.setattr(box.llm_service, "_chat_complete", chat)
    worker = box.queue_worker
    job = QueueJob("clip", reparse=False, audit_only=True, force_audit=True)
    for attempt in range(1, _MAX_AUDIT_ATTEMPTS + 1):
        await worker.process_item(job)
        row = await item(box)
        assert row["audit_status"] == "failed" and row["audit_error"] == "鉴真超时"
        assert row["audit_attempts"] == attempt and row["quality_level"] is None
        if attempt < _MAX_AUDIT_ATTEMPTS:
            job = worker._queued_jobs["clip"]
            assert job.audit_only and job.force_audit and not job.reparse
            await worker.stop()
    assert chat.await_count == _MAX_AUDIT_ATTEMPTS and not worker.pending_count


async def test_audit_missing_configuration_is_distinct_from_missing_verdict(box, monkeypatch):
    await seed(box)
    await box.queue_worker.process_item(QueueJob("clip", audit_only=True))
    row = await item(box)
    assert row["audit_status"] == "unconfigured" and not row["audit_next_retry_at"]
    configure_vision(box, monkeypatch)
    monkeypatch.setattr(box.llm_service, "audit_item_quality", AsyncMock(return_value=None))
    await box.queue_worker.process_item(QueueJob("clip", audit_only=True))
    row = await item(box)
    assert row["audit_status"] == "failed" and row["audit_next_retry_at"]


async def test_empty_attachments_are_not_visual_evidence(box, monkeypatch):
    configure_vision(box, monkeypatch)
    parsed = ParsedContent("douyin", "停运", "明天停运", images=[ImageAttachment(base64_data=" ")])
    chat = AsyncMock(return_value=HIGH.model_dump_json())
    monkeypatch.setattr(box.llm_service, "_chat_complete", chat)
    prompt = await prepare_item_prompt(box.settings_service, parsed)
    audit = await box.llm_service.audit_item_quality(parsed, GOOD)
    assert prompt.slot == chat.await_args.kwargs["slot"] == "text"
    assert isinstance(chat.await_args.kwargs["messages"][1]["content"], str)
    assert audit.evidence_scope == "partial"


@pytest.mark.parametrize("result", ["failed", "changed", "unchanged", "lost_thumb"])
async def test_local_image_recompression_uses_private_source_and_safe_thumb(box, monkeypatch, result):
    root = box.settings.media_path
    media, thumb = "clip.webp", "clip_thumb.webp"
    (root / media).write_bytes(b"old")
    if result != "lost_thumb":
        (root / thumb).write_bytes(b"small")
    before = files(root)
    await seed(box, source_type="image", parsed_content="图片", media_path=media, thumb_path=thumb)

    async def parse(data, ctx):
        assert (ctx.media_root / data.media_path).read_bytes() == b"old"
        (ctx.media_root / media).write_bytes(b"new" if result in ("failed", "changed") else b"old")
        (ctx.media_root / thumb).write_bytes(b"new thumb" if result != "unchanged" else b"small")
        assert (root / media).read_bytes() == b"old"
        if result == "failed":
            raise RuntimeError("not adopted")
        return ParsedContent("image", "截图", "图片", media_path=media, thumb_path=thumb, image_base64="YWJj")

    use_parser(box, monkeypatch, parse)
    models(box, monkeypatch)
    run = box.queue_worker.process_item(QueueJob("clip"))
    if result == "failed":
        with pytest.raises(RuntimeError):
            await run
    else:
        await run
    row = await item(box)
    if result in ("failed", "unchanged"):
        assert row["media_path"] == media and row["thumb_path"] == thumb and files(root) == before
    else:
        assert row["thumb_path"] != thumb and (root / row["thumb_path"]).read_bytes() == b"new thumb"
        assert (root / row["media_path"]).read_bytes() == (b"new" if result == "changed" else b"old")
        assert set(files(root)) == {row["media_path"], row["thumb_path"]}
