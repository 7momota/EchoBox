"""Run with python -m pytest -qs tests/benchmark_phase2.py on each revision.
Cold means no Python result cache. SQLite pages may stay resident.
"""
import secrets
import sqlite3
from contextlib import closing
from statistics import median
from time import perf_counter_ns

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.services.radar_service import parse_feed_xml


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [30000, 100000])
async def test_hot_paths(tmp_path, size):
    cfg = Settings(_env_file=None, data_dir=str(tmp_path), access_token=secrets.token_urlsafe(32),
                   app_secret=secrets.token_hex(32), default_llm_api_key="", enable_playwright=False)
    app = create_app(cfg)
    c = app.state.container
    db = c.db
    db.enable_pool()
    await db.init()

    async def measure(label, call, repeats=11, cold=False):
        samples = []
        for _ in range(repeats + 1):
            if cold:
                db.read_cache.clear()
            start = perf_counter_ns()
            await call()
            samples.append((perf_counter_ns() - start) / 1000)
        print(f"{label}: {median(samples[1:]):.2f} us")

    try:
        print("SQLite", sqlite3.sqlite_version, size, "items,", size * 3, "tags and entity links each")
        with closing(sqlite3.connect(db.db_path)) as conn:
            conn.execute("""
                WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?)
                INSERT INTO items(id,connector,source_type,status,category,tags_json,parsed_title,created_at,updated_at)
                SELECT printf('%06d',i),'app_manual','web','completed','cat'||(i%30),
                       json_array('tag'||(i%100),'common','example'),'title '||i,
                       '2024-01-01T00:00:00Z','2024-01-01T00:00:00Z' FROM n
            """, (size,))
            conn.execute("""
                INSERT INTO item_entities(item_id, entity_key, entity_name, created_at)
                SELECT item_id, tag, tag, created_at FROM item_tags
            """)
            conn.commit()
            print("Database bytes", conn.execute("PRAGMA page_count").fetchone()[0] *
                  conn.execute("PRAGMA page_size").fetchone()[0])
            sql = """SELECT entity_key, entity_name, entity_type, {} AS cnt FROM {}
                WHERE entity_key LIKE ? OR LOWER(entity_name) LIKE ? {} ORDER BY cnt DESC, entity_key LIMIT 10"""
            stats = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='entity_stats'").fetchone())
            lookup = (sql.format("item_count", "entity_stats", "") if stats else
                      sql.format("COUNT(DISTINCT item_id)", "item_entities", "GROUP BY entity_key"))

            async def dictionary():
                assert conn.execute(lookup, ("%tag99%", "%tag99%")).fetchone()[3] == size // 100

            await measure("dictionary SQL", dictionary)

        intel = c.intelligence_service
        await intel.backfill_entities_if_needed()
        await measure("stamp", db.read_stamp, 1000)
        await measure("cold facets", c.item_service.get_facets, cold=True)
        await measure("cold neighbors", lambda: intel.get_entity_neighbors("tag99"), cold=True)
        await measure("warm neighbors", lambda: intel.get_entity_neighbors("tag99"))
        await measure("cold analytics", intel.get_telemetry_analytics, cold=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": f"Bearer {cfg.access_token}"}) as client:
            url = "/api/v1/items?page_size=100"
            tag = (await client.get(url)).headers["etag"]

            async def conditional():
                assert (await client.get(url, headers={"If-None-Match": tag})).status_code == 304

            await measure("ASGI 304", conditional, 100)

        rss = ("<rss><channel>" + "".join(
            f"<item><title>News {i}</title><link>https://example.org/{i}</link>"
            f"<description><![CDATA[<p>News <b>{i}</b></p>]]></description></item>"
            for i in range(100)) + "</channel></rss>").encode()

        async def feed():
            assert len(parse_feed_xml(rss)) == 100

        await measure("RSS 100", feed, 30)
    finally:
        await c.queue_worker.stop()
        await db.close()
        await c.llm_service.close()
