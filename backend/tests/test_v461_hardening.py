"""Offline v4.6.1 regressions. Run the worker explicitly so DB interleavings are reproducible."""
import asyncio
import base64
import hashlib
import json
import re
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import httpx
import pytest
from PIL import Image

from app.core.config import Settings
from app.core.http_client import close_shared_http_client
from app.core.net_guard import SafeHttpResponse
from app.main import create_app
from app.models.domain import IngestPayload, ItemStatus, ParsedContent
from app.models.schemas import (
    BatchItemsRequest,
    CollectionCreateRequest,
    CookieSettingsUpdate,
    ItemUpdateRequest,
    QualityAuditOutput,
    RadarFeedCreateRequest,
    RadarQueryCreateRequest,
    SummaryOutput,
)
from app.parsers import browser_runtime, media_utils, xiaohongshu_parser
from app.parsers.base import ParseInput, ParserContext
from app.parsers.bilibili_parser import BilibiliParser
from app.parsers.document_parser import extract_text_from_document_bytes
from app.services import cookie_probe, keyword_probe, radar_service
from app.services.llm_service import parse_quality_audit_output
from app.services.queue_worker import QueueJob


@pytest.fixture(autouse=True)
async def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected external HTTP request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected)
    try:
        yield
    finally:
        cookie_probe.clear_probe_cache()
        await close_shared_http_client()


@pytest.fixture
async def box(tmp_path, monkeypatch):
    cfg = Settings(
        _env_file=None, data_dir=str(tmp_path), access_token="tk1", app_secret="sec1",
        default_llm_api_key="", enable_playwright=False,
    )
    app = create_app(cfg)
    c = app.state.container
    c.db.enable_pool()
    await c.db.init()
    monkeypatch.setattr(c.queue_worker, "enqueue", AsyncMock())
    monkeypatch.setattr(c.llm_service, "summarize_item", AsyncMock(return_value=(SummaryOutput(), False)))
    monkeypatch.setattr(c.llm_service, "audit_item_quality", AsyncMock(return_value=QualityAuditOutput()))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": f"Bearer {cfg.access_token}"},
        ) as client:
            yield c, client
    finally:
        await c.queue_worker.stop()
        await c.db.close()
        await c.llm_service.close()


async def one(c, sql, *args):
    async with c.db.connect() as conn:
        return await (await conn.execute(sql, args)).fetchone()


async def write(c, sql, *args):
    async with c.db.connect() as conn:
        await conn.execute(sql, args)
        await conn.commit()


@pytest.fixture
async def item(box):
    c, _ = box
    result = await c.item_service.ingest(IngestPayload(connector="web", raw_text="seed text"))
    return c, result.item_id


async def test_enqueue_failure_keeps_committed_upload(box):
    c, _ = box
    c.queue_worker.enqueue.side_effect = RuntimeError("queue unavailable")
    result = await c.item_service.ingest(IngestPayload(
        connector="web", source_type="document", media_filename="memo.txt", media_bytes=b"memo",
    ))
    c.queue_worker.enqueue.assert_awaited_once()
    row = await one(c, "SELECT media_path FROM items WHERE id=?", result.item_id)
    assert row and row["media_path"]
    assert (c.settings.media_path / row["media_path"]).read_bytes() == b"memo"


async def test_article_images_and_thumbs_are_versioned(tmp_path, monkeypatch):
    data = BytesIO()
    Image.new("RGB", (800, 600), "blue").save(data, "PNG")
    monkeypatch.setattr(media_utils, "safe_http_get", AsyncMock(return_value=httpx.Response(
        200, content=data.getvalue(), headers={"Content-Type": "image/png"},
    )))
    monkeypatch.setattr(media_utils, "secrets", SimpleNamespace(token_hex=Mock(side_effect=["abcd1234", "abcd5678"])))
    paths = set()
    for _ in range(2):
        images, thumb = await media_utils.download_and_store_article_images(
            [media_utils.ArticleImageCandidate(url="https://example.org/photo.png")], "article", tmp_path,
        )
        image, = images
        match = re.fullmatch(r"(.*/article_[0-9a-f]+)_img1\.webp", image.rel_path)
        assert match and thumb == f"{match[1]}_thumb.webp"
        paths.update((image.rel_path, thumb))
    assert len(paths) == 4
    assert all((tmp_path / path).stat().st_size for path in paths)


async def test_degraded_reparse_keeps_original_content_gallery_and_snapshot(item, monkeypatch):
    c, iid = item
    content = "original article " * 10
    image, snapshot = f"{iid}_old_img1.webp", f"{iid}_old.html"
    root = c.settings.media_path
    root.mkdir(exist_ok=True, parents=True)
    Image.new("RGB", (200, 200)).save(root / image)
    (root / snapshot).write_bytes(b"<p>original</p>")
    files = {p: (root / p).read_bytes() for p in (image, snapshot)}
    meta = {"gallery": [{"path": image}], "snapshot_path": snapshot}
    await write(c, """UPDATE items SET source_type='web', status=?, parsed_content=?,
                parsed_meta_json=?, has_snapshot=1 WHERE id=?""", ItemStatus.COMPLETED, content, json.dumps(meta), iid)
    failure = ParsedContent(source_type="web", title="error", content="", degraded_reason="web_fetch_error",
                            meta={"gallery": [], "snapshot_path": None})
    parse = AsyncMock(return_value=failure)
    monkeypatch.setattr(c.parser_registry, "resolve", lambda *a, **kw: SimpleNamespace(parse=parse))
    await c.queue_worker.process_item(QueueJob(iid, reparse=True))
    parse.assert_awaited_once()
    row = await one(c, "SELECT * FROM items WHERE id=?", iid)
    saved = json.loads(row["parsed_meta_json"])
    assert row["parsed_content"] == content and row["has_snapshot"] == 1
    assert row["status"] == ItemStatus.COMPLETED and not row["degraded_reason"]
    assert saved["last_reparse_error"] == "web_fetch_error"
    assert all(saved[k] == v for k, v in meta.items())
    assert all((root / p).read_bytes() == data for p, data in files.items())


async def test_user_edits_during_summary_reach_row_and_fts(item):
    c, iid = item

    async def summarize(*args, **kwargs):
        await c.item_service.update_item(iid, ItemUpdateRequest(
            parsed_title="handtitle", category="handcategory", tags=["handtag"],
        ))
        return SummaryOutput(title="auto", category="generated", tags=["guess"]), False

    c.llm_service.summarize_item.side_effect = summarize
    await c.queue_worker.process_item(QueueJob(iid))
    row = await one(c, "SELECT * FROM items WHERE id=?", iid)
    assert row["status"] == ItemStatus.COMPLETED
    assert (row["parsed_title"], row["category"], json.loads(row["tags_json"])) == (
        "handtitle", "handcategory", ["handtag"],
    )
    assert await one(c, "SELECT 1 FROM items_fts WHERE item_id=? AND items_fts MATCH ?",
                     iid, "title_seg:handtitle AND tags_seg:handcategory AND tags_seg:handtag")


async def test_new_manual_rating_survives_forced_audit_with_ai_todo(item):
    c, iid = item
    await c.queue_worker.process_item(QueueJob(iid))
    await write(c, """INSERT INTO todos(id,item_id,title,created_at,updated_at)
                      VALUES ('todo',?,'read','2026-01-01','2026-01-01')""", iid)

    async def audit(*args, **kwargs):
        await c.item_service.update_item(iid, ItemUpdateRequest(quality_level="high", quality_override=True))
        return QualityAuditOutput(quality_level="low", signal_score=1)

    c.llm_service.audit_item_quality.side_effect = audit
    await c.queue_worker._process_audit_only(QueueJob(iid, audit_only=True, force_audit=True))
    row = await one(c, "SELECT quality_level,quality_override FROM items WHERE id=?", iid)
    assert tuple(row) == ("high", 1)
    assert await one(c, "SELECT 1 FROM todos WHERE id='todo' AND is_manual=0 AND is_completed=0")


async def test_retry_during_summary_stays_pending(item):
    c, iid = item

    async def summarize(*args, **kwargs):
        assert await c.item_service.retry_item(iid)
        return SummaryOutput(title="obsolete"), False

    c.llm_service.summarize_item.side_effect = summarize
    await c.queue_worker.process_item(QueueJob(iid))
    c.llm_service.summarize_item.assert_awaited_once()
    row = await one(c, "SELECT status,parsed_title FROM items WHERE id=?", iid)
    assert row["status"] == ItemStatus.PENDING and row["parsed_title"] != "obsolete"


async def test_parallel_cookie_updates_persist_both_platforms(box):
    c, _ = box
    settings = c.settings_service
    await asyncio.gather(
        settings.update_cookies(CookieSettingsUpdate(bilibili_sessdata="ck1")),
        settings.update_cookies(CookieSettingsUpdate(xiaohongshu_cookie="ck2")),
    )
    saved = await settings.get_cookies(bypass_cache=True)
    assert saved["bilibili_sessdata"] == "ck1"
    assert saved["xiaohongshu_cookie"] == "ck2"


@pytest.mark.parametrize("raw", ['{"foo": "bar"}', '{"quality_level": "unknown_xyz"}'])
def test_invalid_quality_is_never_invented(raw):
    with pytest.raises(ValueError):
        parse_quality_audit_output(raw)


@pytest.fixture
async def query(box, monkeypatch):
    c, _ = box
    q = await c.radar_service.create_query(RadarQueryCreateRequest(
        keywords="news", platforms=["bilibili"], max_items_per_platform=5,
    ))
    candidates = [
        keyword_probe.ProbeCandidate("bilibili", str(i), f"news {i}", f"https://example.org/news/{i}")
        for i in range(1, 9)
    ]

    async def search(words, *, limit, **kwargs):
        return keyword_probe.PlatformProbeOutcome("bilibili", True, candidates[:limit], fetched_count=8)

    monkeypatch.setattr(keyword_probe, "probe_bilibili", search)
    return c, q.id, candidates


async def test_query_records_batch_failure(query, monkeypatch):
    c, qid, _ = query
    batch = AsyncMock(side_effect=RuntimeError("write failed"))
    monkeypatch.setattr(c.item_service, "ingest_batch", batch)
    result = await c.radar_service.probe_query(qid)
    batch.assert_awaited_once()
    assert result.platforms[0].ok is False and result.total_ingested == 0
    assert (await c.radar_service.get_query(qid)).last_status != "ok"


async def test_query_applies_quota_after_deduplication(query):
    c, qid, candidates = query
    await c.item_service.ingest_batch([
        IngestPayload(connector="web", raw_url=cand.url) for cand in candidates[:5]
    ])
    result = await c.radar_service.probe_query(qid)
    assert result.ok and result.skipped_duplicates == 5 and result.total_ingested == 3
    async with c.db.connect() as conn:
        rows = await conn.execute_fetchall("SELECT raw_url FROM items WHERE connector='keyword_radar'")
    assert {r[0] for r in rows} == {cand.url for cand in candidates[5:]}


@pytest.mark.parametrize("broken", [False, True], ids=["ingest_failure", "malformed_xml"])
async def test_feed_failure_preserves_validators(box, monkeypatch, broken):
    c, _ = box
    feed = await c.radar_service.create_feed(RadarFeedCreateRequest(
        name="news", feed_url="https://example.org/rss",
    ))
    await write(c, "UPDATE radar_feeds SET etag='old', last_modified='before' WHERE id=?", feed.id)
    # A single feed entry uses ingest(), so provide two distinct URLs to exercise ingest_batch().
    xml = b"<broken><xml" if broken else (
        b"<rss><channel><item><title>news</title><link>https://example.org/post</link></item>"
        b"<item><title>more</title><link>https://example.org/more</link></item></channel></rss>"
    )
    fetch = AsyncMock(return_value=SafeHttpResponse(
        200, feed.feed_url, httpx.Headers({"ETag": "new", "Last-Modified": "after"}), xml,
    ))
    monkeypatch.setattr(radar_service, "safe_http_get", fetch)
    batch = AsyncMock(side_effect=RuntimeError("write failed"))
    monkeypatch.setattr(c.item_service, "ingest_batch", batch)
    result = await c.radar_service.poll_feed(feed.id)
    fetch.assert_awaited_once()
    if broken:
        batch.assert_not_awaited()
        assert "XML" in result.error
    else:
        batch.assert_awaited_once()
    assert result.ok is False
    row = await one(c, "SELECT last_status,etag,last_modified FROM radar_feeds WHERE id=?", feed.id)
    assert tuple(row) == ("error", "old", "before")


async def test_missing_playwright_response_is_failure(monkeypatch):
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(browser_runtime._pw_manager, "fetch_intercepted_json", fetch)
    outcome = await keyword_probe.probe_douyin(["news"], cookie_raw="a=ck1")
    fetch.assert_awaited_once()
    assert outcome.ok is False


def test_preset_coverage_and_custom_rotation():
    assert keyword_probe._MAX_SEARCH_KEYWORDS >= 5
    assert len(keyword_probe.KEYWORD_PROBE_PRESETS) == 4
    for preset in keyword_probe.KEYWORD_PROBE_PRESETS:
        words = keyword_probe.split_probe_keywords(preset["keywords"])
        assert len(words) == 5 and keyword_probe._select_keywords(words) == words
    custom = list("abcdefg")
    assert keyword_probe._select_keywords(custom, offset=0) == list("abcde")
    assert keyword_probe._select_keywords(custom, offset=5) == list("fgabc")


async def test_bilibili_412_is_not_expired(monkeypatch):
    get = AsyncMock(return_value=httpx.Response(412))
    monkeypatch.setattr(cookie_probe.get_shared_http_client(), "get", get)
    ok, message = await cookie_probe._bilibili("ck1")
    assert get.await_args.args[0] == "https://api.bilibili.com/x/web-interface/nav"
    assert not ok and "风控" in message and "已失效" not in message


@pytest.mark.parametrize("status,expected", [(401, False), (200, True)])
async def test_zhihu_verifies_identity(monkeypatch, status, expected):
    payload = {"id": "u1", "name": "test"} if expected else {}
    get = AsyncMock(return_value=httpx.Response(status, json=payload))
    monkeypatch.setattr(cookie_probe.get_shared_http_client(), "get", get)
    ok, _ = await cookie_probe._zhihu("a=ck1")
    assert get.await_args.args[0] == "https://www.zhihu.com/api/v4/me"
    assert ok is expected


@pytest.mark.parametrize("target", ["aaa111", "aaa111" * 4])
def test_xhs_never_uses_another_note(monkeypatch, target):
    note = {"title": "other title", "desc": "other content"}
    state = {"note": {"noteDetailMap": {"bbb222": {"note": note}}}}
    html = f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"
    url = f"https://www.xiaohongshu.com/explore/{target}"
    # Short fixture IDs are below the URL recognizer's 16-character minimum.
    if target == "aaa111":
        monkeypatch.setattr(xiaohongshu_parser, "extract_xhs_note_id", lambda url: target)
    assert xiaohongshu_parser.extract_xhs_note_from_html(html, url)[:2] == ("", "")
    assert xiaohongshu_parser.extract_xhs_note_from_html(html.replace("bbb222", target), url)[:2] == (
        "other title", "other content",
    )


async def test_bilibili_invalid_part_reports_fallback(box, monkeypatch):
    c, _ = box
    parser = BilibiliParser()
    view = {"title": "test", "pages": [{"cid": 11}, {"cid": 22}]}
    for method, result in (
        ("_ensure_buvid", None), ("_fetch_view", view), ("_fetch_wbi_keys", None),
        ("_fetch_subtitles", "good subtitles " * 20), ("_fetch_tags", []), ("_save_cover_thumb", None),
    ):
        monkeypatch.setattr(parser, method, AsyncMock(return_value=result))
    ctx = ParserContext(c.settings, c.settings.media_path, {}, max_article_images=0)
    data = ParseInput("video", "bilibili", raw_url="https://www.bilibili.com/video/BV1xx411c7mD?p=9")
    parsed = await parser.parse(data, ctx)
    assert parsed.meta["requested_page"] == 9 and parsed.meta["page"] == 1
    assert parsed.degraded_reason


def test_docx_table_precedes_long_paragraph():
    buf = BytesIO()
    ns = "http://schemas.openxmlformats.org"
    with ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", f"""
            <Types xmlns="{ns}/package/2006/content-types">
              <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
              <Override PartName="/word/document.xml"
                ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
            </Types>""")
        archive.writestr("_rels/.rels", f"""
            <Relationships xmlns="{ns}/package/2006/relationships">
              <Relationship Id="rId1" Type="{ns}/officeDocument/2006/relationships/officeDocument"
                            Target="word/document.xml"/>
            </Relationships>""")
        archive.writestr("word/document.xml", f"""
            <w:document xmlns:w="{ns}/wordprocessingml/2006/main"><w:body>
              <w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid><w:tr><w:tc>
                <w:p><w:r><w:t>first cell</w:t></w:r></w:p>
              </w:tc></w:tr></w:tbl>
              <w:p><w:r><w:t>long paragraph {"x" * 19000}</w:t></w:r></w:p>
            </w:body></w:document>""")
    text, _, _ = extract_text_from_document_bytes(buf.getvalue(), "table.docx")
    assert text.index("first cell") < text.index("long paragraph")


@pytest.fixture
async def collection(item):
    c, iid = item
    group = await c.collection_service.create_collection(CollectionCreateRequest(name="reading"))
    assert await c.collection_service.add_item(group.id, iid)
    return c, iid, group.id


async def test_export_missing_media_includes_warning(collection):
    c, iid, cid = collection
    await write(c, "UPDATE items SET media_path='missing.png' WHERE id=?", iid)
    _, data = await c.collection_service.export_zip(cid)
    with ZipFile(BytesIO(data)) as archive:
        assert archive.testzip() is None
        assert "导出完整性提示" in archive.read("README.md").decode()


async def test_fts_repair_restores_searchable_tokens(item):
    c, iid = item
    await write(c, "UPDATE items SET parsed_title='repairneedle' WHERE id=?", iid)
    await write(c, "DELETE FROM items_fts WHERE item_id=?", iid)
    sql = "SELECT item_id FROM items_fts WHERE items_fts MATCH 'repairneedle' AND item_id=?"
    assert not await one(c, sql, iid)
    await c.db.init()
    assert await one(c, sql, iid)


async def test_corrupted_ota_manifest_is_unavailable(box):
    c, client = box
    root = c.settings.releases_path
    root.mkdir(parents=True, exist_ok=True)
    (root / "latest.json").write_text('{"version_code": "bad", "apk_filename": "../evil.apk"}', encoding="utf-8")
    response = await client.get("/api/v1/app/version")
    assert response.status_code == 200 and response.json()["has_release"] is False


@pytest.mark.parametrize("duration", ["inf", "-5"])
async def test_invalid_voice_duration(box, duration):
    _, client = box
    response = await client.post(
        "/api/v1/ingest/voice", files={"file": ("voice.wav", b"audio", "audio/wav")},
        data={"duration_sec": duration},
    )
    assert response.status_code == 422 and "时长" in response.json()["detail"]


async def test_item_chat_uses_latest_16_in_order(item, monkeypatch):
    c, iid = item
    async with c.db.connect() as conn:
        await conn.executemany(
            "INSERT INTO item_chats(id,item_id,role,content,created_at) VALUES (?,?,?,?,?)",
            [(str(i), iid, "user" if i % 2 == 0 else "assistant", f"msg{i}", f"2026-01-01T00:00:{i:02d}Z")
             for i in range(25)],
        )
        await conn.commit()
    chat = AsyncMock(return_value=("reply", False))
    monkeypatch.setattr(c.llm_service, "chat_with_item", chat)
    await c.item_service.chat_with_item(iid, "next")
    chat.assert_awaited_once()
    assert [m["content"] for m in chat.await_args.kwargs["history"]] == [f"msg{i}" for i in range(9, 25)]


async def test_duplicate_collection_add_affects_zero(collection):
    c, iid, cid = collection
    result = await c.item_service.batch_items(BatchItemsRequest(
        action="add_collection", item_ids=[iid], collection_id=cid,
    ))
    assert result.affected == 0


async def test_slow_web_subscriber_keeps_terminal_events(box):
    c, _ = box
    bus = c.event_bus
    queue = asyncio.Queue(maxsize=2)
    bus._subscribers.add(queue)
    try:
        bus.publish("item_created", {"item_id": "one"})
        bus.set_stage("one", "parsing")
        bus.set_stage("one", "completed")
        bus.set_stage("two", "parsing")
        assert queue.get_nowait()[0] == "item_created"
        assert '"stage":"completed"' in queue.get_nowait()[1]
    finally:
        bus._subscribers.discard(queue)


async def test_web_bundle_script_matches_strict_csp(box):
    _, client = box
    response = await client.get("/")
    assert response.status_code == 200
    csp = response.headers["content-security-policy"]
    assert "script-src-attr 'none'" in csp
    script, = re.findall(r"<script>(.*?)</script>", response.text, re.S)
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in csp
    assert not re.search(r"\son\w+\s*=", response.text.replace(script, ""), re.I)
