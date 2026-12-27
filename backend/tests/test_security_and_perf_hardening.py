"""Offline hardening tests. All credentials are ephemeral and generated locally."""
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import secrets
import sqlite3
import struct
import time
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Request

import app.main as main
from app.api.v1.app_ota import get_latest_apk_code
from app.api.v1.intelligence import stream_events

from app.connectors.wecom import WXBizMsgCryptError, _safe_parse_xml
from app.core.config import Settings
from app.core.devices import issue_device
from app.core.net_guard import UnsafeUrlError, validate_url_syntax
from app.core.response_cache import CachedRepresentation, ResponseCache, read_request
from app.main import create_app
from app.models.schemas import BatchItemsRequest, DossierDetail, LlmSettingsUpdate
from app.parsers.document_parser import _read_zip_member_bounded, extract_text_from_document_bytes
from app.parsers.wechat_zip_utils import unpack_wechat_chat_zip
from app.services.radar_service import _strip_html_text
from app.services.settings_service import _sanitize_error_detail


@pytest.fixture
async def box(tmp_path):
    cfg = Settings(_env_file=None, data_dir=str(tmp_path), access_token=secrets.token_urlsafe(32),
                   app_secret=secrets.token_hex(32), default_llm_api_key="", enable_playwright=False)
    app = create_app(cfg)
    c = app.state.container
    c.db.enable_pool()
    await c.db.init()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers=auth(cfg.access_token)) as client:
            yield app, c, client
    finally:
        await c.queue_worker.stop()
        await c.db.close()
        await c.llm_service.close()


def auth(value):
    return {"Authorization": f"Bearer {value}"}


def seed(db, count):
    with closing(sqlite3.connect(db.db_path)) as conn:
        conn.executemany("""
            INSERT INTO items(id, connector, source_type, status, category, tags_json,
                              parsed_title, created_at, updated_at)
            VALUES (?, 'app_manual', 'web', 'completed', ' Books ', '[" Alpha ", "Alpha", " "]',
                    ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
        """, [(str(n), f"Entry {n}") for n in range(count)])
        conn.commit()


async def test_shared_auth_and_webhook_limits(box, monkeypatch):
    app, c, client = box
    bad = auth(secrets.token_hex(20))
    assert (await client.get("/health", headers=bad)).status_code == 200
    buckets = app.state.rate_buckets
    assert buckets["auth", "127.0.0.1"][0] == 59
    buckets["auth", "127.0.0.1"] = (0, time.monotonic())
    assert (await client.get("/health", headers=bad)).status_code == 429
    assert (await client.get("/api/v1/items", headers=bad)).status_code == 429
    assert (await client.get("/health")).status_code == 200
    buckets["health", "127.0.0.1"] = (0, time.monotonic())
    assert (await client.get("/health")).status_code == 429

    c.settings.echobox_edge = True
    params = dict(timestamp="1000000000", nonce="x", echostr="ok", msg_signature="a" * 40)
    for connector, path in ((c.connectors.wecom, "/webhooks/wecom"), (c.connectors.wecom_kf, "/webhooks/wecom-kf")):
        monkeypatch.setattr(connector, "is_enabled", lambda: True)
        monkeypatch.setattr(connector, "verify_callback_url", lambda **kwargs: "ok")
        assert (await client.get(path, params=params)).status_code == 403
        assert (await client.get(path, params={**params, "timestamp": str(int(time.time()))})).status_code == 200
    buckets["webhooks", "127.0.0.1"] = (0, time.monotonic())
    assert (await client.post("/webhooks/wecom", params=params)).status_code == 429


def test_untrusted_xml_and_numeric_addresses():
    for declaration in ("<!DOCTYPE xml [<!ENTITY a 'test'>]>", "<!enTity a 'test'>"):
        with pytest.raises(WXBizMsgCryptError):
            _safe_parse_xml(declaration + "<xml>&a;</xml>")
    assert _safe_parse_xml("<xml><ok>yes</ok></xml>").findtext("ok") == "yes"
    for host in ("127.1", "2130706433", "0177.0.0.1", "0x7f000001"):
        with pytest.raises(UnsafeUrlError):
            validate_url_syntax(f"http://{host}/")
    for host in ("abc.def", "127.example.org", "0x7f.example.org"):
        assert validate_url_syntax(f"https://{host}")[1] == host
    assert _strip_html_text("<p>A<script>X</script>B</p><style>Y</style><noscript>Z</noscript>") == "A B"


def test_zip_actual_budget_and_forged_length():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("chat.txt", b"x" * 8192)
        archive.writestr("other.txt", b"ok")
    raw = bytearray(out.getvalue())
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        first, second = archive.infolist()
        budget = [8193]
        assert len(_read_zip_member_bounded(archive, first, 8192, budget)) == 8192
        with pytest.raises(ValueError):
            _read_zip_member_bounded(archive, second, 2, budget)
    struct.pack_into("<I", raw, raw.index(b"PK\x01\x02") + 24, 1)
    struct.pack_into("<I", raw, raw.index(b"PK\x03\x04") + 22, 1)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for cap in (128, 16384):
            with pytest.raises(ValueError):
                _read_zip_member_bounded(archive, archive.infolist()[0], cap, [cap])
    assert not unpack_wechat_chat_zip(bytes(raw)).is_chat_export
    with pytest.raises(ValueError, match="ZIP"):
        extract_text_from_document_bytes(bytes(raw), "report.docx")


async def test_asr_probe_url_and_errors(box, respx_mock, monkeypatch, caplog):
    _, c, _ = box
    service = c.settings_service
    password = secrets.token_urlsafe(16)
    credential_url = httpx.URL("https://example.org").copy_with(username="user", password=password)
    for value in ("file:///private", str(credential_url), "http://bad\\host", "http://a\nb"):
        with pytest.raises(ValueError):
            await service.update_llm(LlmSettingsUpdate(text={"base_url": value}))
    base = "http://127.0.0.1:11434/v1"
    key = secrets.token_hex(20)
    await service.update_llm(LlmSettingsUpdate(asr={"base_url": base, "api_key": key}))
    probe = respx_mock.post(base + "/audio/transcriptions")
    probe.mock(return_value=httpx.Response(400, json={"message": "audio too short"}))
    models = respx_mock.get(base + "/models").mock(return_value=httpx.Response(200))
    assert (await service.test_connection("asr")).ok and models.called
    echo = f"Bearer {key} sk-{key} {credential_url} " + "x" * 300
    probe.mock(return_value=httpx.Response(403, json={"message": echo}))
    result = await service.test_connection("asr")
    assert not result.ok and key not in result.message
    detail = _sanitize_error_detail(ValueError(echo))
    assert detail.startswith("ValueError") and key not in detail and password not in detail and len(detail) <= 160


    seed(c.db, 1)
    monkeypatch.setattr(c.llm_service, "semantic_search_items", AsyncMock(side_effect=ValueError(echo)))
    fallback = await c.item_service.semantic_search("Entry")
    assert not fallback.used_ai and "ValueError" in fallback.fallback_note
    for secret in (password, key):
        assert secret not in fallback.fallback_note and secret not in caplog.text


async def test_sse_cookie_and_export(box, monkeypatch):
    _, c, client = box
    bus = c.event_bus
    bus.max_subscribers = 1
    with_subscriber = bus.subscribe()
    await anext(with_subscriber)
    try:
        assert (await client.get("/api/v1/events/stream")).status_code == 429
    finally:
        await with_subscriber.aclose()
    assert bus.subscriber_count == 0
    for endpoint in ("session", "logout"):
        response = await client.post("/api/v1/settings/" + endpoint, headers={"x-forwarded-proto": "https"})
        assert "Secure" in response.headers["set-cookie"]
    dossier = DossierDetail(id="x", title="x", topic="x", created_at="now", updated_at="now")
    monkeypatch.setattr(c.intelligence_service, "get_dossier", AsyncMock(return_value=dossier))
    response = await client.get("/api/v1/intelligence/dossiers/x/export")
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; sandbox"
    )
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("foreign_keys", [0, 1])
async def test_external_updates_rebuild_and_delete(box, foreign_keys):
    _, c, _ = box
    seed(c.db, 2)
    with closing(sqlite3.connect(c.db.db_path)) as conn:
        conn.execute(f"PRAGMA foreign_keys={foreign_keys}")

        async def compare():
            conn.commit()
            result = await c.item_service.get_facets()
            counts = conn.execute("""
                SELECT COUNT(*) FILTER (WHERE quality_level='caution'),
                       COUNT(*) FILTER (WHERE quality_level='low'),
                       COUNT(*) FILTER (WHERE quality_level IS NULL AND status IN ('completed','degraded')
                                        AND COALESCE(quality_override,0)=0)
                FROM items WHERE is_archived=0
            """).fetchone()
            assert (result.caution_count, result.low_count, result.unaudited_count) == counts
            assert [(x.name, x.count) for x in result.categories] == conn.execute("""
                SELECT COALESCE(NULLIF(TRIM(category),''),'未分类'), COUNT(*) FROM items
                WHERE is_archived=0 GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 24
            """).fetchall()
            assert [(x.name, x.count) for x in result.tags] == conn.execute("""
                SELECT TRIM(tag), COUNT(*) FROM item_tags WHERE is_archived=0 AND TRIM(tag)!=''
                GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 40
            """).fetchall()
            assert conn.execute("SELECT * FROM platform_counts ORDER BY 1").fetchall() == conn.execute("""
                SELECT COALESCE(NULLIF(source_type,''),'web'), COUNT(*),
                  SUM(quality_level IS 'high'),SUM(quality_level IS 'normal'),SUM(quality_level IS 'low'),
                  SUM(quality_level IS 'caution'),COALESCE(SUM(signal_score),0),COUNT(signal_score)
                FROM items WHERE is_archived=0 GROUP BY 1 ORDER BY 1
            """).fetchall()
            assert conn.execute("SELECT * FROM entity_rank ORDER BY 1,4").fetchall() == conn.execute("""
                SELECT ie.entity_key, COALESCE(i.signal_score,3),i.created_at,i.id
                FROM items i JOIN item_entities ie ON ie.item_id=i.id WHERE is_archived=0 ORDER BY 1,4
            """).fetchall()
            assert conn.execute("SELECT * FROM entity_stats ORDER BY 1").fetchall() == conn.execute("""
                SELECT entity_key,entity_name,entity_type,COUNT(DISTINCT item_id)
                FROM item_entities INDEXED BY idx_item_entities_covering GROUP BY entity_key ORDER BY 1
            """).fetchall()

        await compare()
        conn.execute("INSERT INTO item_entities(item_id,entity_key,entity_name,created_at) SELECT id,'a','A','x' FROM items")
        for sql in (
            """UPDATE items SET tags_json='["new","new"]', category=' ', quality_level='low' WHERE id='0'""",
            "UPDATE items SET quality_level='caution' WHERE id='1'",
            "UPDATE item_tags SET tag=' new ' WHERE item_id='0'",
            "UPDATE item_entities SET entity_name='a' WHERE item_id='0'",
            "UPDATE items SET signal_score=5,source_type='text',quality_level='normal' WHERE id='1'",
            "UPDATE items SET is_archived=1",
            "UPDATE items SET is_archived=0,quality_level=NULL,quality_override=1",
        ):
            conn.execute(sql)
            await compare()
        neighbors = await c.intelligence_service.get_entity_neighbors("a")
        assert [x["id"] for x in neighbors["items"]] == ["1", "0"]
        conn.executescript("DROP TABLE facet_tag_counts; DROP TABLE entity_stats; DROP TABLE item_tags;")
        await c.db.init()
        assert conn.execute("SELECT COUNT(*) FROM item_tags").fetchone()[0] == 4
        await compare()
        for iid in ("0", "1"):
            conn.execute("DELETE FROM items WHERE id=?", (iid,))
            await compare()
        for table in ("item_tags", "item_entities", "entity_stats", "entity_rank", "platform_counts",
                      "facet_tag_counts", "facet_category_counts"):
            assert not conn.execute(f"SELECT * FROM {table}").fetchall()


async def test_conditional_auth_and_no_decode(box, monkeypatch):
    _, c, client = box
    seed(c.db, 10)
    device = await issue_device(c.db, c.settings, "test")
    url = "/api/v1/items"
    headers = auth(device["access_token"])
    first = await client.get(url, headers=headers)
    assert first.headers["content-encoding"] == "gzip" and c.db.read_cache
    assert c.db.device_cache and read_request.get() is None
    headers["If-None-Match"] = first.headers["etag"]
    from pydantic import TypeAdapter
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            pytest.fail("hit must not decode, serialize or recompress")
        patch.setattr(TypeAdapter, "validate_json", fail)
        patch.setattr(TypeAdapter, "dump_json", fail)
        patch.setattr(CachedRepresentation, "encode", fail)
        hit = await client.get(url, headers=headers)
        assert hit.status_code == 304 and hit.headers["cache-control"] == "private, no-store"
        raw = await client.get(url, headers={"Accept-Encoding": "gzip;q=0"})
        assert raw.content == first.content and "content-encoding" not in raw.headers
    assert (await client.get(url + "?page=0", headers=headers)).status_code == 422
    assert (await client.get(url, headers={**headers, **auth("invalid")})).status_code == 401
    old = c.db.read_stamp_sync()
    with closing(sqlite3.connect(c.db.db_path)) as conn:
        conn.execute("UPDATE items SET parsed_title='changed'")
        conn.commit()
    assert await c.db.read_stamp() != old
    assert (await client.get(url, headers=headers)).status_code == 200
    assert (await client.delete("/api/v1/settings/devices/" + device["device_id"])).status_code == 200
    assert (await client.get(url, headers=headers)).status_code == 401


async def test_device_external_revocation_and_rotation(box):
    _, c, client = box
    device = await issue_device(c.db, c.settings, "test")
    headers = auth(device["access_token"])
    url = "/api/v1/items"
    assert (await client.get(url, headers=headers)).status_code == 200
    owner = c.settings.access_token
    c.settings.access_token = secrets.token_hex(32)
    assert (await client.get(url, headers=headers)).status_code == 401
    c.settings.access_token = owner
    with closing(sqlite3.connect(c.db.db_path)) as conn:
        conn.execute("UPDATE paired_devices SET last_seen=0")
        conn.commit()
        assert (await client.get(url, headers=headers)).status_code == 200
        assert conn.execute("SELECT last_seen FROM paired_devices").fetchone()[0] > 0
        assert (await client.get(url, headers=headers)).status_code == 200
        conn.execute("DELETE FROM paired_devices")
        conn.commit()
    assert (await client.get(url, headers=headers)).status_code == 401


async def test_keyset_batch_and_export(box):
    _, c, _ = box
    seed(c.db, 263)
    service = c.item_service
    await service.list_items(page=20, page_size=10)
    assert service._page_cursors
    page = await service.list_items(page=21, page_size=10)
    service._page_cursors.clear()
    c.db.read_cache.clear()
    assert page == await service.list_items(page=21, page_size=10)
    ids = [r.id for r in page.items]
    req = BatchItemsRequest(item_ids=ids, action="add_tag", tag="newtopic")
    assert (await service.batch_items(req)).affected == 10
    assert (await service.batch_items(req)).affected == 0
    with closing(sqlite3.connect(c.db.db_path)) as conn:
        for sql in ("SELECT item_id FROM items_fts WHERE items_fts MATCH 'newtopic'",
                    "SELECT item_id FROM item_tags WHERE tag='newtopic'",
                    "SELECT item_id FROM item_entities WHERE entity_key='newtopic'"):
            assert {row[0] for row in conn.execute(sql)} == set(ids)
    bundle = await c.collection_service._load_export_bundle()
    assert len(bundle[1]) == 263
    _, data = await c.collection_service.export_zip()
    _, path = await c.collection_service.export_zip_to_file()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive, zipfile.ZipFile(path) as disk:
            assert len(archive.namelist()) == 264 and archive.testzip() is None
            assert archive.namelist() == disk.namelist() and disk.testzip() is None
    finally:
        path.unlink(missing_ok=True)


def test_bounded_response_lru():
    cache = ResponseCache(max_bytes=4)
    for key in ("a", "b"):
        cache.put((key,), CachedRepresentation.encode(b"12"))
    assert cache.get(("a",))
    cache.put(("c",), CachedRepresentation.encode(b"34"))
    assert cache.get(("a",)) and not cache.get(("b",))


async def test_single_document_modules_and_hot_reload(box, monkeypatch, tmp_path):
    _, c, _ = box
    web = tmp_path / "web"
    shutil.copytree(Path(main.__file__).parent / "web", web)
    monkeypatch.setattr(main, "__file__", str(tmp_path / "main.py"))
    app = create_app(c.settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/")
        html = page.content
        assert html.count(b"<script>") == html.count(b"</script>") == 1
        assert not re.search(rb"\son[a-z]+\s*=", html, re.I)
        script = html.split(b"<script>")[1].split(b"</script>")[0]
        signature = base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
        csp = page.headers["content-security-policy"]
        assert f"script-src 'sha256-{signature}';" in csp and "script-src-attr 'none'" in csp
        meta, = re.findall(rb'<meta name="echobox-ui-hash" content="[0-9a-f]{12}">', html)
        digest = hashlib.sha256(html.replace(meta, b"", 1)).hexdigest()[:12]
        assert meta == f'<meta name="echobox-ui-hash" content="{digest}">'.encode()
        assert page.headers["etag"] == f'"{digest}"'
        assert (await client.get("/health")).json()["ui_hash"] == digest
        for name in ("session", "feed", "detail", "graph"):
            path = web / f"{name}.js"
            assert path.read_text(encoding="utf-8").encode() in script
            assert f"/* ECHOBOX_{name.upper()}_SCRIPT */".encode() not in script
            stamp = path.stat().st_mtime_ns + 2_000_000_000
            path.write_bytes(path.read_bytes() + b"\n// reload test\n")
            os.utime(path, ns=(stamp, stamp))
            updated = (await client.get("/health")).json()["ui_hash"]
            assert updated != digest
            page = await client.get("/", headers={"If-None-Match": f'"{digest}"'})
            assert page.status_code == 200 and page.headers["etag"] == f'"{updated}"'
            digest = updated
    await app.state.container.llm_service.close()


async def test_edge_apk_health_and_invalid_metadata(box):
    app, c, client = box
    releases = c.settings.releases_path
    releases.mkdir(parents=True, exist_ok=True)
    assert (await client.get("/health")).json()["latest_apk_code"] == 0
    for invalid in ("{", "[]", "{}", '{"version_code":true}', '{"version_code":"10"}', '{"version_code":-1}'):
        (releases / "latest.json").write_text(invalid, encoding="utf-8")
        assert get_latest_apk_code(releases) == 0
    c.settings.echobox_edge = True
    (releases / "latest.json").write_text('{"version_code":10}', encoding="utf-8")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as public:
        assert set((await public.get("/health")).json()) == {"status", "version", "ui_hash"}
    code = (await client.get("/health")).json()["latest_apk_code"]
    assert type(code) is int and code == 10


async def test_apk_stream_handshake_and_atomic_publication(box):
    app, c, client = box
    releases = c.settings.releases_path
    releases.mkdir(parents=True, exist_ok=True)
    (releases / "latest.json").write_text('{"version_code":9}', encoding="utf-8")
    response = await stream_events(Request({"type": "http", "app": app}), c)
    frames = response.body_iterator
    try:
        hello = await anext(frames)
        assert hello.startswith("event: hello\n")
        assert json.loads(hello.split("data: ")[1])["latest_apk_code"] == 9
        data = {"version_code": 10, "version_name": "4.4.3"}
        url = "/api/v1/app/release"
        bad = await client.post(url, data=data, files={"file": ("test.apk", b"bad")})
        assert bad.status_code == 400
        good = await client.post(url, data=data, files={"file": ("test.apk", b"PK\x03\x04test")})
        assert good.status_code == 201
        event = await asyncio.wait_for(anext(frames), timeout=2)
        assert "event: app_update_available\n" in event
        assert json.loads(event.split("data: ")[1]) == data
        assert (await client.get("/health")).json()["latest_apk_code"] == 10
        assert (await client.get("/api/v1/app/version?current_version_code=9")).json()["has_update"] is True
    finally:
        await frames.aclose()
        await response.subscription.aclose()
    assert c.event_bus.subscriber_count == 0
