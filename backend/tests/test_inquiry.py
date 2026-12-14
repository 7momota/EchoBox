from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app

BASE = "/api/v1/inquiries"
KEY = "board-production-test-01"
URL = BASE + "/" + KEY
QUESTION = {"id": KEY, "question": "主动回忆是否有效？", "terms": ["主动回忆", "RECALL", "recall"]}


@pytest.fixture
async def box(tmp_path):
    app = create_app(Settings(_env_file=None, access_token="inquiry-token", app_secret="local-secret",
                              enable_playwright=False, data_dir=str(tmp_path), default_llm_api_key=""))
    c = app.state.container
    c.db.enable_pool()
    await c.db.init()
    c.inquiries._now = lambda: datetime(2026, 10, 15, 11, tzinfo=c.inquiries.tz)
    try:
        async with c.db.connect() as con:
            for i in range(9):
                day = f"2026-10-0{i+1}T05:00:00Z"
                await con.execute("""INSERT INTO items(id,connector,source_type,status,parsed_title,
                    summary_tldr,parsed_content,tags_json,quality_level,created_at,updated_at,
                    canonical_url,is_archived,user_note)
                    VALUES (?,'app_manual','web',?,?,?,?,?,?,?,?,?,?,'private comment')""", (
                    f"a{i}", "failed" if i == 5 else "completed",
                    f"材料{i}" + ("主动回忆" if i <= 6 else ""),
                    f"材料{i}需要在同样条件下复查效果。",
                    None if i == 1 else f"原始材料{i}指出一周之后应采用同一测验。 https://my.test/secret",
                    json.dumps(["recall"] if i == 7 else []),
                    "low" if i == 3 else "caution" if i == 4 else "high", day, day,
                    "https://test/same" if i in (0, 2) else None, int(i == 6)))
            await con.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": "Bearer inquiry-token"}) as client:
            yield c, client
    finally:
        await c.db.close()


async def new(client):
    response = await client.post(BASE, json=QUESTION)
    assert response.status_code == 201, response.text
    return (await client.get(URL)).json()


async def mark(client, data, source="a2", side="support", expected=200):
    response = await client.put(URL + "/sources/" + source, json={"revision": data["revision"], "side": side})
    assert response.status_code == expected, response.text
    return (await client.get(URL)).json()


def context(data):
    return {"revision": data["revision"], "fingerprint": data["fingerprint"]}


def opinion(data):
    return {**context(data), "attempt": "attempt-retry-proof-003", "judgment": "一周后再测可能更有效。",
            "reversal": "若相同时间内复读效果更好。", "action": "找两篇长度相近的文章", "days": 7}


async def test_auth_scope_canonical_dedupe_and_restoration(box):
    c, client = box
    denied = {"Authorization": "Bearer invalid"}
    for path in [BASE, URL, URL + "/judgments"]:
        assert (await client.get(path, headers=denied)).status_code == 401
    for method, path in [("POST", BASE), ("POST", URL + "/challenge"), ("POST", URL + "/judgments"),
                         ("PUT", URL + "/sources/a1"), ("DELETE", URL), ("PATCH", URL)]:
        assert (await client.request(method, path, headers=denied, json={})).status_code == 401
    assert (await client.post(BASE, json={**QUESTION, "terms": [" "]})).status_code == 422
    data = await new(client)
    assert data == await new(client)
    assert (await client.post(BASE, json={**QUESTION, "question": "换一个问题？"})).status_code == 409
    assert "no-store" in (await client.get(BASE)).headers["cache-control"]
    assert len(data["terms"]) == 2
    assert {s["id"] for s in data["candidates"]} == {"a2", "a1", "a7"}
    assert "private comment" not in json.dumps(data)
    await mark(client, data, "a3", expected=404)
    await mark(client, data, "a5", expected=404)
    data = await mark(client, data, side="dismissed")
    assert len(data["dismissed"]) == 1 and {x["id"] for x in data["candidates"]} == {"a1", "a7"}
    data = await mark(client, data, side="remove")
    data = await mark(client, data)
    assert (await mark(client, data))["revision"] == data["revision"]
    await mark(client, data, "a0", expected=409)
    data = await mark(client, data, "a1", "against")
    assert len(data["marked"]) == 2
    assert (await client.get(BASE)).json()[0]["marked"] == 2
    assert (await client.delete(URL, params={"revision": data["revision"]})).status_code == 409


async def test_idempotent_judgments_and_multi_device_changes(box):
    c, client = box
    start = await new(client)
    assert (await client.post(URL + "/judgments", json=opinion(start))).status_code == 422
    data = await mark(client, start)
    await mark(client, start, "a1", expected=409)
    body = opinion(data)
    first, again = await asyncio.gather(*(client.post(URL + "/judgments", json=body) for _ in range(2)))
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    assert (await client.post(URL + "/judgments", json={**body, "judgment": "不同判断"})).status_code == 409
    old = (await client.get(URL)).json()
    assert len(old["history"]) == 1 and old["changes"] == {} and old["removed"] == 0
    assert old["history"][0]["sources"][0]["title"] == "材料2主动回忆"
    async with c.db.connect() as con:
        assert (await (await con.execute("SELECT count(*) FROM todos WHERE is_manual=1")).fetchone())[0] == 1
        await con.execute("UPDATE items SET parsed_content='修改的内容会影响判断依据，先检查。' WHERE id='a2'")
        await con.commit()
    stale = {**opinion(old), "attempt": "another-valid-attempt"}
    assert (await client.post(URL + "/judgments", json=stale)).status_code == 409
    changed = (await client.get(URL)).json()
    assert changed["changes"] == {"a2": "摘录已变"}
    changed = await mark(client, changed, side="pending")
    assert changed["changes"] == {"a2": "已改分类"}
    async with c.db.connect() as con:
        await con.execute("UPDATE items SET is_archived=1 WHERE id='a2'")
        await con.execute("UPDATE items SET created_at='2026-10-16T08:00:00Z' WHERE id='a1'")
        await con.commit()
    c.inquiries._now = lambda: datetime(2026, 10, 25, 11, tzinfo=c.inquiries.tz)
    item = (await client.get(BASE)).json()[0]
    assert item["due"] and item["fresh"] == 1 and item["marked"] == 0
    page = (await client.get(URL)).json()
    assert page["removed"] == 1 and page["history"][0]["sources"][0]["title"] is None
    assert (await client.patch(URL, json={"revision": page["revision"], "paused": True})).status_code == 204
    page = (await client.get(URL)).json()
    assert page["paused"] and not page["due"] and not page["candidates"]
    await mark(client, page, "a1", expected=409)
    assert (await client.delete(URL, params={"revision": page["revision"]})).status_code == 204
    async with c.db.connect() as con:
        for table, expected in (("inquiries", 0), ("inquiry_sources", 0), ("inquiry_judgments", 0),
                                ("todos", 1), ("items", 9)):
            assert (await (await con.execute(f"SELECT count(*) FROM {table}")).fetchone())[0] == expected
        assert not await (await con.execute("PRAGMA foreign_key_check")).fetchall()


async def test_explicit_selection_and_grounded_counterargument(box):
    c, client = box
    proposed = {"question": "是否控制了两组的练习总时间？", "test": "对照复读和测验的每分钟得分",
                "quotes": ["一周之后应采用同一测验", "材料1需要在同样条件下复查效果"]}
    mock = c.llm_service.inquiry_challenge = AsyncMock(return_value=proposed)
    data = await mark(client, await new(client))
    data = await mark(client, data, "a1", "against")
    data = await mark(client, data, "a7", "pending")
    for selection in [[], ["a2", "a2"], ["a8"], ["a3"], ["a2"] * 7]:
        result = await client.post(URL + "/challenge", json={**context(data), "item_ids": selection})
        assert result.status_code == 422
    mock.assert_not_called()
    request = {**context(data), "item_ids": ["a2", "a1"]}
    answer = (await client.post(URL + "/challenge", json=request)).json()
    assert answer["mode"] == "ai" and [v["kind"] for v in answer["references"]] == ["原文节选", "已有摘要"]
    prompt = json.dumps(mock.call_args.args, ensure_ascii=False)
    assert all(k not in prompt for k in ("a2", "a1", "private comment", "my.test", "材料7", "secret"))
    for value in [{**proposed, "quotes": proposed["quotes"][::-1]}, {**proposed, "quotes": ["捏造了一段引文"]}, None]:
        mock.return_value = value
        assert (await client.post(URL + "/challenge", json=request)).json()["mode"] == "local"
    mock.side_effect = TimeoutError()
    assert (await client.post(URL + "/challenge", json=request)).json()["mode"] == "local"
    assert not (await client.get(URL)).json()["history"]


async def test_topic_uses_indexed_matches_beyond_recent_limit(box):
    c, client = box
    async with c.db.connect() as con:
        await con.executemany("""INSERT INTO items(id,connector,source_type,status,parsed_title,
            summary_tldr,created_at,updated_at) VALUES (?,'app_manual','text','completed',
            'else','材料','2026-10-12T05:00:00Z','2026-10-12T05:00:00Z')""", [(f"x{i}",) for i in range(450)])
        await con.execute("""INSERT INTO item_entities(item_id,entity_name,entity_key,created_at)
                           VALUES('a8','主动回忆','主动回忆','2026-10-12T05:00:00Z')""")
        await con.commit()
    data = await new(client)
    assert {s["id"] for s in data["candidates"]} == {"a7", "a8"}


async def test_escaped_tags_changes_and_unavailable_slot(box):
    c, client = box
    data = await new(client)
    async with c.db.connect() as con:
        await con.execute("UPDATE items SET tags_json=?,created_at='2026-10-18T01:00:00Z' WHERE id='a8'",
                          (json.dumps(["主动回忆"], ensure_ascii=True),))
        await con.commit()
    board = (await client.get(URL)).json()
    assert next(s for s in board["candidates"] if s["id"] == "a8")["fresh"]
    assert (await client.get(BASE)).json()[0]["fresh"] == 1
    data = await mark(client, data, "a8", "against")
    async with c.db.connect() as con:
        await con.execute("UPDATE items SET is_archived=1,parsed_title='NOT-FOR-DISPLAY' WHERE id='a8'")
        await con.commit()
    data = (await client.get(URL)).json()
    assert not data["marked"]
    assert data["unavailable"] == [{"id": "a8", "side": "against"}]
    assert "NOT-FOR-DISPLAY" not in str(data)
    assert not (await mark(client, data, "a8", "remove"))["unavailable"]
    async with c.db.connect() as con:
        assert (await (await con.execute("SELECT is_archived FROM items WHERE id='a8'")).fetchone())[0] == 1


async def test_shared_passages_flag_opposing_readings_without_merging_or_ai(box):
    c, client = box
    mock = c.llm_service.inquiry_challenge = AsyncMock()
    sentence = "同一批参与者在第三周进行延迟测验之前每天练习主动回忆十分钟，每次使用相同的试题和完全相同的时间限制"
    async with c.db.connect() as con:
        await con.execute("UPDATE items SET parsed_content=? WHERE id='a1'", (sentence + "。",))
        await con.execute("UPDATE items SET parsed_content=? WHERE id='a2'", (sentence.replace("每天", "每日") + "！",))
        await con.commit()
    data = await mark(client, await new(client))
    data = await mark(client, data, "a1", "against")
    assert len(data["marked"]) == 2 and len(data["overlaps"]) == 1
    pair = data["overlaps"][0]
    assert {pair["left"], pair["right"]} == {"a1", "a2"} and pair["opposite"]
    updated = await mark(client, data, "a1", "support")
    assert updated["overlaps"][0]["opposite"] is False
    async with c.db.connect() as con:
        await con.execute("UPDATE items SET parsed_content='阅读需要采用不同的评估指标' WHERE id='a1'")
        await con.commit()
    updated = (await client.get(URL)).json()
    assert not updated["overlaps"] and len(updated["marked"]) == 2
    mock.assert_not_called()
