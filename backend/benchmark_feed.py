"""Run python benchmark_feed.py from backend. Uses a temporary database only.

Cold search bypasses the service result cache but keeps SQLite pages warm.
Other measurements include two warmup iterations before timing.
"""
import asyncio
import json
import statistics
import tempfile
import time

from app.core.config import Settings
from app.main import create_app


async def benchmark(size=50000, repeats=15):
    with tempfile.TemporaryDirectory() as folder:
        app = create_app(Settings(_env_file=None, data_dir=folder, enable_playwright=False))
        c = app.state.container
        db = c.db
        db.enable_pool()
        await db.init()
        try:
            async with db.connect() as conn:
                started = time.perf_counter()
                await conn.executemany(
                    """INSERT INTO items (
                        id, connector, source_type, status, parsed_title, summary_tldr,
                        tags_json, created_at, updated_at, parsed_content, is_read
                    ) VALUES (?, 'app_manual', 'web', 'completed', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        (
                            f"item-{i:08}", f"工程实践 {i}", "移动端与全文索引性能分析",
                            json.dumps(["工程", f"主题{i % 2500}", f"系列{i % 20}"], ensure_ascii=False),
                            f"2026-10-{1 + i // 86400:02}T{i // 3600 % 24:02}:{i // 60 % 60:02}:{i % 60:02}Z",
                            "2026-11-01T00:00:00Z", "这是一段模拟收藏正文" * 35, i % 3 == 0,
                        )
                        for i in range(size)
                    ),
                )
                await conn.execute("""
                    INSERT INTO items_fts(rowid, item_id, title_seg, summary_seg, tags_seg)
                    SELECT rowid, id, parsed_title, '移动端 全文 索引 性能 分析', tags_json FROM items
                """)
                await conn.commit()
                print("Seed seconds", round(time.perf_counter() - started, 3), flush=True)
            for label, kwargs in [
                ("feed", {}),
                ("rare tag", {"tag": "主题1703"}),
                ("common tag", {"tag": "系列13"}),
                ("FTS uncached", {"q": "性能"}),
                ("miss uncached", {"q": "unmatchedkeyword"}),
                ("FTS", {"q": "性能"}),
                ("no result", {"q": "unmatchedkeyword"}),
            ]:
                durations = []
                for iteration in range(repeats + 2):
                    if label.endswith("uncached"):
                        db.read_cache.clear()
                    start = time.perf_counter()
                    data = await c.item_service.list_items(page_size=40, **kwargs)
                    elapsed = (time.perf_counter() - start) * 1000
                    if iteration >= 2:
                        durations.append(elapsed)
                print(label, data.total, "median_ms", round(statistics.median(durations), 3),
                      "p95_ms", round(sorted(durations)[int(len(durations)*.95)], 3), flush=True)
            # Give every seeded item a concept so that timed reads never trigger a
            # background entity migration. This step is outside the seed measurement.
            async with db.connect() as conn:
                await conn.execute("""
                    INSERT INTO item_entities(item_id, entity_key, entity_name, created_at)
                    SELECT id, '工程', '工程', created_at FROM items
                """)
                await conn.commit()
            for label, read in [
                ("version", db.read_stamp),
                ("detail", lambda: c.item_service.get_detail("item-00000000")),
                ("facets", c.item_service.get_facets),
                ("review", c.item_service.get_review_data),
                ("study", c.study_service.today),
                ("inquiries", c.inquiries.overview),
                ("todos", c.todo_service.list_todos),
                ("replacements", c.todo_service.replacements),
                ("collections", c.collection_service.list_collections),
                ("digests", c.digest_service.list_digests),
                ("usage", c.usage_service.get_summary),
                ("analytics", c.intelligence_service.get_telemetry_analytics),
                ("graph", c.intelligence_service.get_knowledge_graph),
            ]:
                durations = []
                for iteration in range(repeats + 2):
                    start = time.perf_counter()
                    await read()
                    elapsed = (time.perf_counter() - start) * 1000
                    if iteration >= 2:
                        durations.append(elapsed)
                print(label, "median_ms", round(statistics.median(durations), 3),
                      "p95_ms", round(sorted(durations)[int(len(durations)*.95)], 3), flush=True)
        finally:
            await db.close()


if __name__ == "__main__":
    asyncio.run(benchmark())
