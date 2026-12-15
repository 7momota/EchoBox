"""Regression tests use ephemeral databases, synthetic credentials and offline transports."""
import asyncio
import ipaddress
import secrets

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app


@pytest.fixture
async def box(tmp_path):
    cfg = Settings(_env_file=None, data_dir=str(tmp_path), access_token=secrets.token_urlsafe(32),
                   app_secret=secrets.token_hex(32), default_llm_api_key="", enable_playwright=False)
    app = create_app(cfg)
    c = app.state.container
    c.db.enable_pool()
    await c.db.init()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                     headers={"Authorization": "Bearer " + cfg.access_token}) as client:
            yield c, client
    finally:
        await c.queue_worker.stop()
        await c.db.close()
        await c.llm_service.close()


async def test_atomic_ingest(box):
    c, client = box
    url = "https://example.org/reading"
    async def post(n, **extra):
        payload = dict(connector="app_manual", raw_url=url, user_note=f"thought-{n}",
                       append_note_on_duplicate=True, **extra)
        return (await client.post("/api/v1/ingest", json=payload)).raise_for_status().json()

    replies = await asyncio.gather(*(post(i) for i in range(12)))
    assert len({r["item_id"] for r in replies}) == 1
    assert sum(not r["deduplicated"] for r in replies) == c.queue_worker.pending_count == 1
    async with c.db.connect() as db:
        row = await (await db.execute("SELECT user_note FROM items")).fetchone()
        assert sorted(row[0].split("\n---\n")) == sorted(f"thought-{i}" for i in range(12))
        assert (await (await db.execute("SELECT COUNT(*) FROM items_fts")).fetchone())[0] == 1
    assert not (await post(13, force_duplicate=True))["deduplicated"]
    await c.db.init()
    assert (await post(14))["deduplicated"]


async def test_delivery_replay_once(box):
    c, client = box
    data = dict(connector="app_manual", raw_url="https://example.org/archive", append_note_on_duplicate=True)
    first = (await client.post("/api/v1/ingest", json=data)).raise_for_status().json()
    data.update(user_note="once", external_msg_id="delivery-3")
    replies = await asyncio.gather(*(client.post("/api/v1/ingest", json=data) for _ in range(5)))
    assert all(r.raise_for_status().json()["item_id"] == first["item_id"] for r in replies)
    async with c.db.connect() as db:
        assert (await (await db.execute("SELECT user_note FROM items")).fetchone())[0] == "once"


async def test_retry_persists_and_resets(box, monkeypatch):
    c, client = box
    w = c.queue_worker
    response = await client.post("/api/v1/ingest", json=dict(connector="app_manual", raw_text="test"))
    iid = response.raise_for_status().json()["item_id"]
    marker = secrets.token_hex(16)

    async def offline(*args, **kwargs):
        raise httpx.ReadTimeout(marker)

    monkeypatch.setattr(w.llm_service, "summarize_item", offline)
    await w.start()
    await asyncio.wait_for(w._queue.join(), 10)
    assert iid in w._delayed
    await w.stop()
    assert not w._delayed
    assert await w.recover_pending() == 1
    assert iid in w._delayed and not w._queued_jobs[iid].reparse
    async with c.db.connect() as db:
        row = await (await db.execute("SELECT * FROM items")).fetchone()
        assert row["status"] == "pending" and row["retry_count"] == 1
        assert marker not in row["error_message"]
        assert row["retry_at"] and row["parsed_content"]
    assert await c.item_service.retry_item(iid)
    assert not w._delayed and w._queued_jobs[iid].reparse
    async with c.db.connect() as db:
        row = await (await db.execute("SELECT * FROM items")).fetchone()
        assert not row["retry_count"] and not row["retry_at"]
        await db.execute("UPDATE items SET retry_count=3")
        await db.commit()
    await w.start()
    await asyncio.wait_for(w._queue.join(), 10)
    async with c.db.connect() as db:
        row = await (await db.execute("SELECT * FROM items")).fetchone()
        assert row["status"] == "failed" and row["retry_at"] is None
    assert not w.pending_count and w.is_running


async def test_retry_classification(box):
    w = box[0].queue_worker
    req = httpx.Request("GET", "https://example.org")
    def error(code):
        return httpx.HTTPStatusError("failure", request=req, response=httpx.Response(code, headers={"retry-after": "999"}))
    assert w._retry_delay(error(429), 0) == 300
    assert w._retry_delay(error(401), 0) is None
    assert [w._retry_delay(TimeoutError(), i) for i in range(4)] == [5, 20, 80, None]


async def test_device_lifecycle(box):
    c, client = box
    base = "/api/v1/settings"
    async def pair():
        code = (await client.post(base + "/pair", json={"action": "issue"})).raise_for_status().json()["code"]
        response = await client.post(base + "/pair/claim", json={"code": code, "label": "Laptop"})
        device = response.raise_for_status().json()
        return device["device_id"], {"Authorization": "Bearer " + device["access_token"]}

    first, one = await pair()
    second, two = await pair()
    assert first != second
    assert (await client.get(base, headers=one)).status_code == 200
    assert (await client.post(base + "/pair", headers=one, json={"action": "issue"})).status_code == 403
    assert (await client.post(base + "/backup", headers=one)).status_code == 403
    assert (await client.get(base + "/devices", headers=two)).status_code == 403
    devices = (await client.get(base + "/devices")).raise_for_status()
    assert {d["id"] for d in devices.json()} == {first, second}
    assert "digest" not in devices.text
    assert (await client.post(base + "/session", headers=one)).status_code == 200
    async def media():
        req = client.build_request("GET", "/api/v1/media/nothing.png")
        del req.headers["authorization"]
        return (await client.send(req)).status_code
    assert await media() == 404
    assert (await client.delete(base + "/devices/" + first, headers=two)).status_code == 403
    assert (await client.delete(base + "/devices/" + first)).status_code == 200
    assert await media() == 401
    assert (await client.get(base, headers=one)).status_code == 401
    assert (await client.get(base, headers=two)).status_code == 200
    c.settings.access_token = secrets.token_urlsafe(32)
    assert (await client.get(base, headers=two)).status_code == 401


async def test_pair_throttled(box):
    _, client = box
    url = "/api/v1/settings/pair"
    await client.post(url, json={"action": "issue"})
    for i in range(12):
        res = await client.post(url + "/claim", json={"code": "汉" * 8}, headers={"X-Forwarded-For": str(i)})
        assert res.status_code == 401
    res = await client.post(url + "/claim", json={"code": "bad-code"})
    assert res.status_code == 429 and res.headers["retry-after"]


async def test_public_socket_rechecks_and_dials_only_verified_addresses(monkeypatch):
    import socket
    import httpcore
    from app.core.http_client import PublicBackend
    from app.core.net_guard import UnsafeUrlError, validate_public_url

    public = str(ipaddress.IPv4Address(bytes([8, 8, 8, 8])))
    host = "fixture.example.org"
    answers = [public]
    dialed = []

    async def dns(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in answers]

    async def connect(self, host, port, **kwargs):
        dialed.append((host, port))

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    await validate_public_url("https://" + host)
    backend = PublicBackend()
    await backend.connect_tcp(host, 443)
    assert dialed == [(public, 443)]
    for answers in ([], [public, "127.0.0.1"], ["::1"]):
        with pytest.raises(UnsafeUrlError):
            await backend.connect_tcp(host, 443)
    assert len(dialed) == 1
    with pytest.raises(UnsafeUrlError):
        await validate_public_url("https://user@example.org")
    async def missing(*args, **kwargs):
        raise socket.gaierror()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", missing)
    with pytest.raises(UnsafeUrlError):
        await validate_public_url("https://offline.example.org")


async def test_redirect_strips_credentials_permanently(respx_mock):
    from app.core.net_guard import safe_http_get
    from app.core.http_client import close_shared_http_client
    first = "https://example.org/start"
    second = "http://example.org/welcome"
    third = "https://example.org/end"
    respx_mock.get(first).mock(return_value=httpx.Response(
        302, headers={"Location": second, "Set-Cookie": "sid=invalid; Path=/"}))
    redirect = respx_mock.get(second).mock(return_value=httpx.Response(302, headers={"Location": third}))
    last = respx_mock.get(third).mock(return_value=httpx.Response(200, content=b"ok"))
    try:
        resp = await safe_http_get(None, first, max_bytes=64, headers={"Authorization": secrets.token_hex()})
        assert resp.content == b"ok"
        for route in (redirect, last):
            assert {"authorization", "cookie"}.isdisjoint(route.calls.last.request.headers)
    finally:
        await close_shared_http_client()


async def test_browser_route_guard():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.parsers.heybox_parser import _guard_request
    route = SimpleNamespace(request=SimpleNamespace(url="http://localhost/"), abort=AsyncMock(), continue_=AsyncMock())
    await _guard_request(route)
    route.abort.assert_awaited_once()
    route.continue_.assert_not_awaited()


async def test_legacy_duplicates_survive_repeated_migration(box):
    c, client = box
    url = "https://example.org/legacy"
    async with c.db.connect() as conn:
        await conn.execute("DROP INDEX idx_ingest_primary")
        for column in ("dedup_primary", "retry_count", "retry_at", "retry_reparse"):
            await conn.execute(f"ALTER TABLE items DROP COLUMN {column}")
        await conn.executemany(
            """INSERT INTO items (id,connector,source_type,raw_url,canonical_url,user_note,created_at,updated_at)
               VALUES (?, 'app_manual', 'web', ?, ?, ?, '2025-01-01', '2025-01-01')""",
            [(f"legacy-{n}", url, url, f"note-{n}") for n in (1, 2)],
        )
        await conn.commit()
    await c.db.init()
    await c.db.init()
    resp = await client.post("/api/v1/ingest", json=dict(connector="app_manual", raw_url=url))
    assert resp.raise_for_status().json()["deduplicated"]
    async with c.db.connect() as conn:
        rows = await (await conn.execute("SELECT user_note,dedup_primary FROM items ORDER BY id")).fetchall()
        assert [tuple(r) for r in rows] == [("note-1", 0), ("note-2", 1)]
        assert not await (await conn.execute("PRAGMA foreign_key_check")).fetchall()


async def test_previous_gallery_survives_failed_commit(box, monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.models.domain import ParsedContent

    c, client = box
    response = await client.post("/api/v1/ingest", json=dict(connector="app_manual", raw_text="read"))
    iid = response.raise_for_status().json()["item_id"]
    media = c.settings.media_path
    media.mkdir(parents=True, exist_ok=True)
    old = media / f"{iid}_img1.webp"
    old.write_bytes(b"previous")
    foreign = media / "another_img1.webp"
    foreign.write_bytes(b"unrelated")
    async with c.db.connect() as conn:
        await conn.execute("UPDATE items SET parsed_meta_json=?",
                           (json.dumps({"gallery": [old.name, foreign.name]}),))
        await conn.execute("""CREATE TRIGGER simulate_failure BEFORE UPDATE OF parsed_content ON items
                              BEGIN SELECT RAISE(ABORT, 'simulated'); END""")
        await conn.commit()
    parsed = ParsedContent(source_type="text", title="Updated", content="OK")
    parser = SimpleNamespace(parse=AsyncMock(return_value=parsed))
    monkeypatch.setattr(c.queue_worker.parser_registry, "resolve", lambda *a, **kw: parser)
    await c.queue_worker.start()
    await asyncio.wait_for(c.queue_worker._queue.join(), 10)
    assert old.read_bytes() == b"previous"
    async with c.db.connect() as conn:
        assert (await (await conn.execute("SELECT status FROM items")).fetchone())[0] == "failed"
        await conn.execute("DROP TRIGGER simulate_failure")
        await conn.commit()
    assert await c.item_service.retry_item(iid)
    await asyncio.wait_for(c.queue_worker._queue.join(), 10)
    assert not old.exists()
    assert foreign.read_bytes() == b"unrelated"


async def test_transient_failure_then_success(box, monkeypatch):
    c, client = box
    worker = c.queue_worker
    from app.models.schemas import SummaryOutput
    from openai import APIConnectionError
    from unittest.mock import AsyncMock
    default_delay = worker._retry_delay
    calls = 0

    async def intermittent(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise APIConnectionError(request=httpx.Request("POST", "https://example.org"))
        return SummaryOutput(title="OK", tldr="Test"), False

    monkeypatch.setattr(worker.llm_service, "summarize_item", intermittent)
    monkeypatch.setattr(worker.llm_service, "audit_item_quality", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_retry_delay", lambda *args: 0.02 if default_delay(*args) else None)
    await client.post("/api/v1/ingest", json=dict(connector="app_manual", raw_text="news"))
    await worker.start()
    async with asyncio.timeout(10):
        while calls < 2:
            await asyncio.sleep(0.02)
        await worker._queue.join()
    async with c.db.connect() as conn:
        row = await (await conn.execute("SELECT status,retry_at,error_message FROM items")).fetchone()
        assert row["status"] in {"completed", "degraded"} and not row["retry_at"] and not row["error_message"]
    assert calls == 2 and not worker.pending_count

async def test_api_rate_limit_and_request_correlation(box):
    import time
    _, client = box
    path = "/api/v1/settings"
    response = await client.get(path)
    assert response.is_success and response.headers["x-request-id"]
    buckets = client._transport.app.state.rate_buckets
    key = next(k for k in buckets if k[0] == "api")
    buckets[key] = (-100.0, time.monotonic())
    limited = await client.get(path)
    assert limited.status_code == 429 and "no-store" in limited.headers["cache-control"]
    assert limited.headers["x-request-id"] != response.headers["x-request-id"]
