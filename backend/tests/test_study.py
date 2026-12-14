from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.models.study import ReviewRequest
from app.services.study_service import ReviewConflict


@pytest.fixture
async def library(tmp_path):
    app = create_app(Settings(_env_file=None, access_token="test-study-only", data_dir=str(tmp_path),
                              app_secret="study-test-secret", enable_playwright=False, default_llm_api_key=""))
    c = app.state.container
    c.db.enable_pool()
    await c.db.init()
    try:
        async with c.db.connect() as conn:
            for i, (tag, level, archive) in enumerate([
                ("延迟", "high", 0), ("延迟", "normal", 0), ("延迟", "caution", 0),
                ("延迟", "low", 0), ("延迟", "high", 1), ("检索", "high", 0),
            ]):
                date = f"2026-10-1{i}T12:00:00Z"
                await conn.execute("""
                    INSERT INTO items (id, connector, source_type, status, parsed_title, summary_tldr,
                        parsed_content, tags_json, created_at, updated_at, is_archived, quality_level,
                        summary_blocks_json, user_note, remind_at)
                    VALUES (?, 'app_manual', ?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'private', ?)
                """, (f"i{i}", "github" if i == 1 else "web", f"文章 {i}", f"要点 {i} 来自实验",
                      f"第 {i} 条慢查询需要测量延迟，保持原本的检索语义。", json.dumps([tag]), date, date,
                      archive, level, json.dumps({"blocks": [{"type": "key_points", "items": ["先收集测量数据"]}]}),
                      date))
            await conn.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": "Bearer test-study-only"}) as client:
            yield c, client
    finally:
        await c.db.close()


def review(iid="i0", **kw):
    result = dict(id="test-attempt-number-01", item_id=iid, rating="clear", reflection="测量后再优化")
    result.update(kw)
    return result


async def test_plan_is_private_deterministic_and_safe(library):
    c, client = library
    denied = {"Authorization": "Bearer invalid"}
    for endpoint in ("today", "history", "cards/i0"):
        assert (await client.get("/api/v1/study/" + endpoint, headers=denied)).status_code == 401
    for endpoint in ("reviews", "coach"):
        assert (await client.post("/api/v1/study/" + endpoint, headers=denied, json={})).status_code == 401
    response = await client.get("/api/v1/study/today")
    assert "no-store" in response.headers["cache-control"]
    assert response.json() == (await client.get("/api/v1/study/today")).json()
    assert {x["source"]["id"] for x in response.json()["cards"]} == {"i0", "i1", "i5"}
    assert "private" not in response.text
    assert response.json()["week"] == [0] * 7
    assert (await client.get("/api/v1/study/cards/i2")).status_code == 404
    assert (await client.get("/api/v1/study/cards/i4")).status_code == 404
    paired = (await client.get("/api/v1/study/cards/i0")).json()
    assert paired["shared"] == ["延迟"] and paired["peer"]["id"] == "i1"
    assert paired["source"]["points"] == ["先收集测量数据"]
    assert (await c.study_service.card("i5")).peer is None


async def test_schedule_idempotency_and_undo(library, monkeypatch):
    c, client = library
    service = c.study_service
    now = datetime(2026, 12, 10, 23, 55, tzinfo=service.tz)
    monkeypatch.setattr(service, "_now", lambda: now)
    path = "/api/v1/study/reviews"
    payload = review(action="做一个实验", peer_id="i1")
    first = await client.post(path, json=payload)
    assert first.status_code == 200 and first.json()["due_at"] == "2026-12-13T16:00:00Z"
    assert (await client.post(path, json=payload)).json() == first.json()
    assert (await client.post(path, json=review(id="other-attempt-00001"))).status_code == 409
    assert (await client.post(path, json=review("i2", id="blocked-attempt-001"))).status_code == 404
    assert (await client.post(path, json=review("i1", id="invalid-attempt-001", rating="unknown"))).status_code == 422
    tasks = (await client.get("/api/v1/todos")).json()
    assert len(tasks) == 1 and tasks[0]["item_id"] == "i0" and tasks[0]["title"] == "做一个实验"
    plan = await service.today()
    assert plan.completed == 1 and plan.saved_notes == 1 and plan.week[-1] == 1
    assert all(card.source.id != "i0" for card in plan.cards)
    now += timedelta(days=4)
    plan = await service.today()
    assert plan.due == 1 and plan.cards[0].source.id == "i0"
    assert plan.cards[0].previous_reflection == payload["reflection"]
    assert plan.cards[0].intervals["clear"] == 8 and plan.completed == 0
    second = await client.post(path, json=review(id="new-attempt-000002", previous_id=payload["id"], rating="again"))
    assert second.json()["interval_days"] == 1
    assert (await client.delete(path + "/" + payload["id"])).status_code == 409
    items = (await client.get("/api/v1/study/history", params={"q": "实验"})).json()
    assert len(items) == 1 and not items[0]["latest"]
    assert (await client.delete(path + "/" + second.json()["id"])).status_code == 204
    assert (await service.today()).due == 1
    assert (await client.delete(path + "/" + payload["id"])).status_code == 204
    assert len((await client.get("/api/v1/todos")).json()) == 1
    async with c.db.connect() as conn:
        row = await (await conn.execute("SELECT is_read, user_note, remind_at FROM items WHERE id='i0'")).fetchone()
        assert tuple(row) == (0, "private", "2026-10-10T12:00:00Z")


async def test_parallel_reviews_do_not_duplicate_tasks(library):
    c, _ = library
    results = await asyncio.gather(*[
        c.study_service.record(ReviewRequest(**review(id=f"id-unique-review-{i}", action="只留一次")))
        for i in range(2)
    ], return_exceptions=True)
    assert sum(isinstance(r, ReviewConflict) for r in results) == 1
    assert len(await c.study_service.history("", None, 10)) == 1
    assert len(await c.todo_service.list_todos()) == 1


async def test_verbatim_coach_evidence_and_local_fallback(library, monkeypatch):
    c, client = library
    answer = {"feedback": "区分延迟和总耗时", "challenge": "多用户会怎样？", "action": "测并发",
              "quote_1": "第 0 条慢查询需要测量延迟", "quote_2": "第 1 条慢查询需要测量延迟"}
    coach = AsyncMock(return_value=answer)
    monkeypatch.setattr(c.llm_service, "study_coach", coach)
    data = {"item_id": "i0", "peer_id": "i1", "reflection": "需要测量延迟"}
    await c.study_service.today()
    coach.assert_not_awaited()
    path = "/api/v1/study/coach"
    result = (await client.post(path, json=data)).json()
    assert result["mode"] == "ai" and [e["source_id"] for e in result["evidence"]] == ["i0", "i1"]
    assert "private" not in str(coach.call_args)
    answer["quote_1"] = "这是一个杜撰的引文"
    result = (await client.post(path, json=data)).json()
    assert result["mode"] == "local" and "杜撰" not in str(result)
    coach.side_effect = RuntimeError("secret upstream token")
    fallback = await client.post(path, json=data)
    assert fallback.json()["mode"] == "local" and "secret" not in fallback.text
    assert (await client.post(path, json={**data, "peer_id": "i3"})).status_code == 404


async def test_deleting_one_source_preserves_other_reviews(library):
    c, client = library
    path = "/api/v1/study/reviews"
    assert (await client.post(path, json=review(peer_id="i1"))).status_code == 200
    async with c.db.connect() as conn:
        await conn.execute("DELETE FROM items WHERE id='i1'")
        await conn.commit()
    assert (await c.study_service.history("", None, 10))[0].peer_id is None
    async with c.db.connect() as conn:
        await conn.execute("DELETE FROM items")
        await conn.commit()
    assert (await c.study_service.today()).cards == []
    assert not await c.study_service.history("", None, 10)


async def test_user_picks_the_two_sources_and_retries_consistently(library):
    _, client = library
    path = "/api/v1/study/cards/i0"
    card = (await client.get(path, params={"peer_id": "i5"})).json()
    assert card["reason"] == "自选对读" and card["peer"]["id"] == "i5" and card["shared"] == []
    assert (await client.get(path, params={"peer_id": "i0"})).status_code == 422
    assert (await client.get(path, params={"peer_id": "i2"})).status_code == 404
    assert (await client.get(path, params={"peer_id": "i4"})).status_code == 404
    payload = review(peer_id="i5", action="先复测")
    assert (await client.post("/api/v1/study/reviews", json=payload)).status_code == 200
    payload["action"] = "改成另一项"
    assert (await client.post("/api/v1/study/reviews", json=payload)).status_code == 409
    assert [t["title"] for t in (await client.get("/api/v1/todos")).json()] == ["先复测"]


async def test_new_evidence_revisits_a_prior_thought_with_an_item_timeline(library, monkeypatch):
    c, client = library
    service = c.study_service
    now = datetime(2026, 12, 10, 14, tzinfo=service.tz)
    monkeypatch.setattr(service, "_now", lambda: now)
    original = review(reflection="个人想法 1：要先检查慢查询。")
    path = "/api/v1/study/"
    assert (await client.post(path + "reviews", json=original)).status_code == 200
    assert not any(card.revisit for card in (await service.today()).cards)
    async with c.db.connect() as conn:
        await conn.execute("UPDATE items SET created_at='2026-12-10T07:00:00Z' WHERE id='i1'")
        await conn.commit()
    card = (await service.today()).cards[0]
    assert card.source.id == "i1" and card.peer.id == "i0"
    assert card.shared == ["延迟"] and card.revisit.reflection == original["reflection"]
    assert card.reason == "观点回访"
    coach = AsyncMock(return_value={})
    monkeypatch.setattr(c.llm_service, "study_coach", coach)
    resp = await client.post(path + "coach", json={"item_id":"i1", "peer_id":"i0", "reflection":"新想法"})
    assert resp.status_code == 200 and "个人想法" not in str(coach.call_args)
    now += timedelta(hours=2)
    revised = review("i1", peer_id="i0", reflection="个人想法 2：先区分负载。", id="new-observation-0001")
    assert (await client.post(path + "reviews", json=revised)).status_code == 200
    assert not any(card.revisit for card in (await service.today()).cards)
    assert (await client.post(path + "reviews", json=review("i5", id="not-related-000001"))).status_code == 200
    timeline = (await client.get(path + "history", params={"anchor_id": "i0"})).json()
    assert [r["id"] for r in timeline] == [revised["id"], original["id"]]
    page = (await client.get(path + "history", params={"anchor_id": "i0", "before": timeline[0]["seq"]})).json()
    assert page == timeline[1:]
    matches = (await client.get(path + "history", params={"anchor_id": "i0", "q": "区分"})).json()
    assert matches == timeline[:1]
    assert (await client.delete(path + "reviews/" + revised["id"])).status_code == 204
    now += timedelta(days=4)
    plan = await service.today()
    assert plan.cards[0].source.id == "i0" and not any(card.revisit for card in plan.cards)


async def test_revisit_ignores_umbrella_topics_and_same_url(library, monkeypatch):
    c, _ = library
    service = c.study_service
    now = datetime(2026, 12, 10, 14, tzinfo=service.tz)
    monkeypatch.setattr(service, "_now", lambda: now)
    await service.record(ReviewRequest(**review()))
    async with c.db.connect() as conn:
        await conn.execute("UPDATE items SET created_at='2026-12-10T07:00:00Z' WHERE id='i1'")
        await conn.execute("UPDATE items SET canonical_url='https://example.test/ref' WHERE id IN ('i0','i1')")
        await conn.commit()
    assert not any(card.revisit for card in (await service.today()).cards)
    async with c.db.connect() as conn:
        await conn.execute("UPDATE items SET canonical_url=NULL, tags_json='[\"AI\"]' WHERE id IN ('i0','i1')")
        await conn.commit()
    assert not any(card.revisit for card in (await service.today()).cards)


async def test_coach_uses_openai_protocol_and_verifies_both_quotes(library, monkeypatch):
    from openai import AsyncOpenAI
    c, client = library
    sent = []

    async def endpoint(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        sent.append(body)
        if len(sent) == 1:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: response_format"}})
        answer = {"feedback": "还漏了一个前提", "challenge": "负载增长会改变结论吗？", "action": "比较不同负载",
                  "quote_1": "第 0 条慢查询需要测量延迟", "quote_2": "第 1 条慢查询需要测量延迟"}
        if len(sent) > 2:
            answer["quote_2"] = answer["quote_1"]
        return httpx.Response(200, json={
            "id": "chatcmpl-demo", "object": "chat.completion", "created": 1777000000, "model": "mock-text",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(answer)},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        })

    cfg = {"text": {"base_url": "https://model.test/v1", "model": "mock-text", "api_key": "dummy"}}
    monkeypatch.setattr(c.llm_service.settings_service, "get_llm_config", AsyncMock(return_value=cfg))
    async with AsyncOpenAI(api_key="dummy", base_url=cfg["text"]["base_url"],
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(endpoint))) as fake:
        monkeypatch.setattr(c.llm_service, "_get_client", lambda *a: fake)
        data = {"item_id": "i0", "peer_id": "i1", "reflection": "先测量延迟"}
        result = (await client.post("/api/v1/study/coach", json=data)).json()
        assert result["mode"] == "ai" and result["action"] == "比较不同负载"
        assert "response_format" in sent[0] and "response_format" not in sent[1]
        prompt = json.loads(sent[1]["messages"][1]["content"])
        assert set(prompt) == {"reflection", "sources"} and len(prompt["sources"]) == 2
        assert all(set(row) == {"title","texts"} for row in prompt["sources"])
        assert "private" not in str(sent)
        second = (await client.post("/api/v1/study/coach", json=data)).json()
        assert second["mode"] == "local" and len(sent) == 3
    async with c.db.connect() as conn:
        count = await (await conn.execute("SELECT COUNT(*) FROM token_usage WHERE operation='study_coach'")).fetchone()
        assert count[0] == 2
