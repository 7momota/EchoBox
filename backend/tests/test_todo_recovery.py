"""Private recovery for superseded AI suggestions, with no real web or model calls."""
import asyncio

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.models.schemas import ExtractedTodo
from app.services.todo_service import reconcile_suggestions

API = "/api/v1/todos"
HISTORY = API + "/replacements"


@pytest.fixture
async def tasks(tmp_path):
    app = create_app(Settings(_env_file=None, access_token="local-only-token", app_secret="local-only",
                              data_dir=str(tmp_path), default_llm_api_key="", enable_playwright=False))
    c = app.state.container
    c.db.enable_pool()
    await c.db.init()
    try:
        async with c.db.connect() as conn:
            await conn.execute("""INSERT INTO items(id,connector,source_type,status,parsed_title,quality_level,
                created_at,updated_at) VALUES ('book','app_manual','text','completed','读书笔记','high','t','t')""")
            await conn.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": "Bearer local-only-token"}) as client:
            yield c, client
    finally:
        await c.db.close()


async def run(c, *titles, low=False, fallback=False):
    async with c.db.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        await reconcile_suggestions(conn, "book", [ExtractedTodo(title=t) for t in titles],
                                    "2026-12-14T10:00:00Z", quarantined=low, fallback=fallback)
        await conn.commit()


@pytest.mark.parametrize("edit", [
    {"priority": "high"}, {"due_hint": "周六"}, {"due_date": "2026-12-21"},
    {"title": "新的计划"}, {"keep": True}, {"is_completed": True},
])
async def test_human_edit_protected(tasks, edit):
    c, h = tasks
    await run(c, "做对照")
    task = (await h.get(API)).json()[0]
    saved = await h.patch(API+"/"+task["id"], json=edit)
    assert saved.status_code == 200 and saved.json()["is_manual"]
    if edit.get("is_completed"):
        assert (await h.patch(API+"/"+task["id"], json={"is_completed": False})).status_code == 200
    await run(c, "做对照" if "title" not in edit else "新的计划")
    entries = (await h.get(API)).json()
    assert len(entries) == 1 and entries[0]["id"] == task["id"]
    await run(c, low=True)
    assert (await h.get(API)).json() == entries
    assert not (await h.get(HISTORY)).json()


async def test_replacement_and_concurrent_restore(tasks):
    c, h = tasks
    await run(c, "原建议", "  原建议 ", "第二条")
    old = {t["title"]: t for t in (await h.get(API)).json()}
    assert len(old) == 2
    await run(c, fallback=True)
    assert {t["title"]: t for t in (await h.get(API)).json()} == old
    await run(c, "第二条", "新建议")
    new = {t["title"]: t for t in (await h.get(API)).json()}
    assert new["第二条"]["id"] == old["第二条"]["id"]
    assert "原建议" not in new
    archived = (await h.get(HISTORY)).json()
    assert len(archived) == 1 and archived[0]["title"] == "原建议" and archived[0]["item_title"] == "读书笔记"
    key = archived[0]["id"]
    url = f"{HISTORY}/{key}/restore"
    wrong = {"Authorization": "Bearer wrong"}
    assert (await h.get(HISTORY, headers=wrong)).status_code == 401
    assert (await h.delete(f"{HISTORY}/{key}", headers=wrong)).status_code == 401
    assert (await h.post(url, headers=wrong)).status_code == 401
    attempts = await asyncio.gather(h.post(url), h.post(url))
    assert all(a.status_code == 200 and a.json()["id"] == key for a in attempts)
    records = (await h.get(API)).json()
    assert len(records) == 3 and [r["is_manual"] for r in records if r["id"] == key] == [True]
    assert not (await h.get(HISTORY)).json()
    assert (await h.delete(API + "/" + key)).status_code == 204
    assert not (await h.get(HISTORY)).json()
    assert (await h.post(url)).status_code == 404


async def test_repeated_title_on_distinct_dates(tasks):
    c, h = tasks
    dates = ["2026-12-15", "2026-12-22"]
    meetings = [ExtractedTodo(title="复查结论", due_date=d) for d in dates]

    async def suggest(entries):
        async with c.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await reconcile_suggestions(conn, "book", entries, "2026-12-14T10:00:00Z",
                                        quarantined=False, fallback=False)
            await conn.commit()

    await suggest(meetings)
    original = {t["due_date"]: t["id"] for t in (await h.get(API)).json()}
    assert set(original) == set(dates)
    await suggest(meetings[1:])
    old, = (await h.get(HISTORY)).json()
    assert old["id"] == original[dates[0]] and old["due_date"] == dates[0]
    assert (await h.post(f"{HISTORY}/{old['id']}/restore")).status_code == 200
    await suggest(meetings)
    assert {t["due_date"]: t["id"] for t in (await h.get(API)).json()} == original
    assert not (await h.get(HISTORY)).json()


async def test_quarantine_and_discard(tasks):
    c, h = tasks
    await run(c, "原始任务")
    await run(c)
    key = (await h.get(HISTORY)).json()[0]["id"]
    url = HISTORY + "/" + key
    async with c.db.connect() as db:
        await db.execute("UPDATE items SET quality_level='low'")
        await db.commit()
    assert not (await h.get(HISTORY)).json()
    assert (await h.post(url + "/restore")).status_code == 404
    assert (await h.delete(url)).status_code == 204
    async with c.db.connect() as db:
        await db.execute("UPDATE items SET quality_level='normal'")
        await db.commit()
    assert not (await h.get(HISTORY)).json()
    await run(c, "删除测试")
    task = (await h.get(API)).json()[0]
    assert (await h.delete(API + "/" + task["id"])).status_code == 204
    assert not (await h.get(HISTORY)).json()


async def test_history_bounded_duplicate_and_cascade(tasks):
    c, h = tasks
    await run(c, *(f"old {n}" for n in range(105)))
    await run(c)
    items = (await h.get(HISTORY)).json()
    assert len(items) == 100
    await run(c, items[0]["title"])
    assert len((await h.get(HISTORY)).json()) == 99
    await h.post(API, json={"title": items[1]["title"], "item_id": "book"})
    assert (await h.post(HISTORY + "/" + items[1]["id"] + "/restore")).status_code == 409
    async with c.db.connect() as db:
        await db.execute("DELETE FROM items WHERE id='book'")
        await db.commit()
        assert not (await (await db.execute("SELECT count(*) FROM todo_replacements")).fetchone())[0]
    assert not (await h.get(HISTORY)).json()
