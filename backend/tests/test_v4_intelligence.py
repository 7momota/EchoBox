from __future__ import annotations

import asyncio
import hashlib
import io
import json
import sqlite3
from contextlib import closing
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.events import EventBus
from app.main import create_app
from app.models.domain import ItemStatus, new_id, utc_now_iso
from app.models.schemas import (
    EntitiesBlock,
    EntityEntry,
    KeyPointsBlock,
    QualityAuditOutput,
    SummaryOutput,
)
from app.services.radar_service import matches_keyword_filters, parse_feed_xml

TOKEN = "v4-test-access-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        access_token=TOKEN,
        app_secret="v4-super-secret-key-for-testing-only",
        data_dir=str(tmp_path),
        enable_playwright=False,
        default_llm_api_key="sk-test-dummy",
        default_llm_base_url="https://api.example.com/v1",
        default_llm_model="deepseek-v4.1-flash",
    )


async def _seed_completed_item(
    app,
    *,
    source_type: str = "github",
    title: str = "DeepSeek MCP Agent 框架",
    tldr: str = "支持 SQLite FTS5 与知识图谱的轻量化 AI Agent 工具",
    category: str = "AI与技术",
    tags: list[str] | None = None,
    entities: list[tuple[str, str]] | None = None,
    quality_level: str = "high",
    signal_score: int = 5,
    verdict_reason: str = "实测干货密度高，代码开源可复现",
    completed_at: str | None = None,
) -> str:
    c = app.state.container
    iid = new_id()
    now = completed_at or utc_now_iso()
    tag_list = tags if tags is not None else ["DeepSeek", "MCP", "Agent"]
    ent_items = [EntityEntry(label=k, value=v) for k, v in (entities or [("框架", "DeepSeek"), ("协议", "MCP")])]
    summary = SummaryOutput(
        title=title,
        category=category,
        tags=tag_list,
        tldr=tldr,
        blocks=[
            KeyPointsBlock(title="核心要点", items=["支持混合检索", "低内存运行"]),
            EntitiesBlock(title="关键实体", items=ent_items),
        ],
        search_keywords=" ".join([title, *tag_list]),
    )
    audit = QualityAuditOutput(
        quality_level=quality_level,  # type: ignore[arg-type]
        signal_score=signal_score,
        verdict_reason=verdict_reason,
        red_flags=["软广带货"] if quality_level == "low" else [],
        critical_counterpoints=["需关注上游 API 限流"],
    )
    async with c.db.connect() as conn:
        await conn.execute(
            """
            INSERT INTO items (
                id, connector, source_type, status, raw_url, canonical_url, raw_text,
                parsed_title, parsed_content, parsed_meta_json, summary_tldr,
                summary_blocks_json, category, tags_json, quality_level, signal_score,
                quality_audit_json, completed_at, created_at, updated_at
            )
            VALUES (?, 'app_manual', ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                iid,
                source_type,
                ItemStatus.COMPLETED,
                f"https://example.com/{iid}",
                f"https://example.com/{iid}",
                tldr,
                title,
                f"{title}\n{tldr}",
                tldr,
                summary.model_dump_json(),
                category,
                json.dumps(tag_list, ensure_ascii=False),
                quality_level,
                signal_score,
                audit.model_dump_json(),
                now,
                now,
                now,
            ),
        )
        await c.db.sync_item_fts(
            conn,
            item_id=iid,
            title=title,
            summary_text=f"{tldr} {' '.join(tag_list)}",
            tags_text=" ".join([category, *tag_list]),
        )
        await conn.commit()
    await c.intelligence_service.sync_item_entities(iid)
    return iid


def test_v4_health_etag_gzip_and_security_headers(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        data = h.json()
        assert data["version"] == "4.4.2"
        assert data["worker_concurrency"] == 3
        assert data["mcp_enabled"] is True
        assert data["radar_enabled"] is True
        assert "X-Process-Time-Ms" in h.headers
        assert h.headers.get("X-Content-Type-Options") == "nosniff"

        r1 = client.get("/")
        assert r1.status_code == 200
        etag = r1.headers.get("etag")
        assert etag
        r2 = client.get("/", headers={"If-None-Match": etag})
        assert r2.status_code == 304


@pytest.mark.asyncio
async def test_v4_settings_cache_completed_at_poll_and_zip_audit(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        c = app.state.container
        # 1. Settings write-through cache populates & invalidates cleanly
        cfg1 = await c.settings_service.get_llm_config()
        assert "llm" in c.settings_service._cache
        assert cfg1["text"]["model"] == "deepseek-v4.1-flash"

        # 2. Seed item completed in the past, then star it now -> poll_events must NOT fire false completion alert!
        iid = await _seed_completed_item(
            app,
            title="RTX 5070 实测报告",
            completed_at="2026-01-01T00:00:00Z",
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            patch_r = await client.patch(f"/api/v1/items/{iid}", headers=AUTH, json={"is_starred": True})
            assert patch_r.status_code == 200
            poll_r = await client.get("/api/v1/events/poll?since=2026-06-01T00:00:00Z", headers=AUTH)
            assert poll_r.status_code == 200
            kinds = [e["kind"] for e in poll_r.json()["events"]]
            assert "item_completed" not in kinds

            # 3. ZIP export must stream cleanly and include V3.1 quality_audit section
            zip_r = await client.get("/api/v1/collections/export/all", headers=AUTH)
            assert zip_r.status_code == 200
            with zipfile.ZipFile(io.BytesIO(zip_r.content), "r") as zf:
                md_files = [n for n in zf.namelist() if n.endswith(".md") and n != "README.md"]
                assert len(md_files) == 1
                md_text = zf.read(md_files[0]).decode("utf-8")
                assert "AI 鉴真与批判审视" in md_text
                assert "实测干货密度高" in md_text


@pytest.mark.asyncio
async def test_v4_event_bus_and_priority_queue_ordering(tmp_path: Path) -> None:
    bus = EventBus(max_queue_size=4)
    gen = bus.subscribe(heartbeat_sec=1.0)
    hello_frame = await anext(gen)
    assert "event: hello" in hello_frame
    bus.set_stage("item_1", "parsing", "正在解析")
    stage_frame = await anext(gen)
    assert "event: item_stage" in stage_frame
    assert "item_1" in stage_frame
    await gen.aclose()

    # Verify PriorityQueue puts interactive priority-0 jobs ahead of backfill priority-3 jobs
    app = create_app(_make_settings(tmp_path))
    worker = app.state.container.queue_worker
    await worker.enqueue("backfill_item", reparse=False, audit_only=True, force_audit=False, priority=3)
    await worker.enqueue("fresh_item", reparse=True, priority=0)
    first_prio, _, first_job = await worker._queue.get()
    second_prio, _, second_job = await worker._queue.get()
    assert first_prio == 0 and first_job.item_id == "fresh_item"
    assert second_prio == 3 and second_job.item_id == "backfill_item"


@pytest.mark.asyncio
async def test_v4_knowledge_graph_and_telemetry_analytics(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        id1 = await _seed_completed_item(
            app,
            source_type="github",
            title="MCP Server 架构指南",
            tags=["MCP", "SQLite", "FastAPI"],
            entities=[("协议", "MCP"), ("数据库", "SQLite")],
            quality_level="high",
            signal_score=5,
        )
        id2 = await _seed_completed_item(
            app,
            source_type="bilibili",
            title="手把手搭 SQLite MCP 知识库",
            tags=["MCP", "SQLite", "B站"],
            entities=[("协议", "MCP"), ("数据库", "SQLite")],
            quality_level="normal",
            signal_score=4,
        )
        await _seed_completed_item(
            app,
            source_type="douyin",
            title="震惊！点击领取割韭菜课程",
            tags=["带货"],
            entities=[],
            quality_level="low",
            signal_score=1,
            verdict_reason="明显软广引流",
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            g = await client.get("/api/v1/intelligence/graph?min_entity_degree=1", headers=AUTH)
            assert g.status_code == 200
            gdata = g.json()
            assert gdata["summary"]["item_nodes"] == 2  # quarantined douyin excluded by default
            assert gdata["summary"]["entity_nodes"] >= 2
            edge_kinds = {e["kind"] for e in gdata["edges"]}
            assert "mentions" in edge_kinds
            assert "co_occurs" in edge_kinds  # id1 & id2 share MCP + SQLite

            nb = await client.get("/api/v1/intelligence/graph/neighbors?q=MCP", headers=AUTH)
            assert nb.status_code == 200
            nb_ids = {it["id"] for it in nb.json()["items"]}
            assert id1 in nb_ids and id2 in nb_ids

            an = await client.get("/api/v1/intelligence/analytics", headers=AUTH)
            assert an.status_code == 200
            adata = an.json()
            assert adata["total_active_items"] == 3
            assert adata["quarantine_count"] == 1
            assert adata["high_signal_count"] == 1
            assert len(adata["activity_30d"]) == 30
            plat_map = {p["source_type"]: p for p in adata["platform_leaderboard"]}
            assert plat_map["github"]["avg_signal_score"] == 5.0
            assert plat_map["douyin"]["quarantine_ratio"] == 100.0


@pytest.mark.asyncio
async def test_v4_decision_dossier_contradiction_radar_and_exports(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        await _seed_completed_item(
            app, source_type="bilibili", title="RTX 5070 评测：性价比极高", tags=["RTX5070", "显卡"], signal_score=4
        )
        await _seed_completed_item(
            app, source_type="heybox", title="小黑盒实测：RTX 5070 12G 显存爆仓避坑", tags=["RTX5070", "显卡"], signal_score=5
        )
        app.state.container.llm_service.generate_dossier = AsyncMock(
            return_value={
                "title": "RTX 5070 选购决策研报",
                "executive_summary": "1080P/2K 游戏性价比良好，但 4K 高纹理场景存在 12GB 显存瓶颈。",
                "confidence_score": 88,
                "consensus_points": [
                    {"claim": "DLSS 4 帧生成提升显著", "evidence": "B站与小黑盒实测一致", "citation_indices": [1, 2, 99]}
                ],
                "contradictions": [
                    {
                        "topic": "12GB 显存是否够用",
                        "position_a": "B站评测认为 2K 足够流畅",
                        "position_b": "小黑盒实测 4K 开光追爆显存掉帧",
                        "citations_a": [1],
                        "citations_b": [2],
                        "verdict": "2K 玩家可入，4K 重度 3A 建议观望 16GB 型号",
                        "severity": "high",
                    }
                ],
                "comparison_matrix": {
                    "columns": ["分辨率", "表现", "建议"],
                    "rows": [["2K", "流畅", "推荐"], ["4K 光追", "爆显存", "避坑"]],
                },
                "action_playbook": [
                    {"step": "确认显示器分辨率后再下单", "priority": "high", "expected_impact": "避免买错显存规格"}
                ],
                "blind_spots": ["缺少夏季满载噪音长期测试"],
            }
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            gen = await client.post(
                "/api/v1/intelligence/dossiers/generate",
                headers=AUTH,
                json={"topic": "RTX 5070 显卡选购"},
            )
            assert gen.status_code == 201
            d = gen.json()
            assert d["conflict_count"] == 1
            assert d["confidence_score"] == 88
            # Out-of-bounds citation 99 must be clamped out
            assert d["content"]["consensus_points"][0]["citation_indices"] == [1, 2]

            lst = await client.get("/api/v1/intelligence/dossiers", headers=AUTH)
            assert lst.status_code == 200 and len(lst.json()) == 1

            exp_html = await client.get(f"/api/v1/intelligence/dossiers/{d['id']}/export?format=html", headers=AUTH)
            assert exp_html.status_code == 200
            assert "ECHOBOX V4.0 // EXECUTIVE DECISION DOSSIER" in exp_html.text
            assert "12GB 显存是否够用" in exp_html.text

            exp_md = await client.get(f"/api/v1/intelligence/dossiers/{d['id']}/export?format=md", headers=AUTH)
            assert exp_md.status_code == 200
            assert "## 三、观点冲突与打假雷达" in exp_md.text

            dl = await client.delete(f"/api/v1/intelligence/dossiers/{d['id']}", headers=AUTH)
            assert dl.status_code == 204


@pytest.mark.asyncio
async def test_v4_signal_radar_rss_atom_xxe_ssrf_and_304(tmp_path: Path) -> None:
    # 1. XML parser handles RSS 2.0, Atom/GitHub Releases, and neutralizes XXE
    xxe_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <rss version="2.0"><channel><title>Tech</title>
      <item><title>DeepSeek V4 &xxe; Release</title><link>https://example.org/ds-v4</link><description>&lt;b&gt;Fast&lt;/b&gt; model</description></item>
      <item><title>Unrelated Cooking Post</title><link>https://example.org/cook</link><description>Soup</description></item>
    </channel></rss>"""
    parsed = parse_feed_xml(xxe_rss)
    assert len(parsed) == 2
    assert "root:" not in parsed[0]["title"]
    assert parsed[0]["summary"] == "Fast model"

    atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry><title>v4.0.0</title><id>tag:gh,2026:1</id><link rel="alternate" href="https://github.com/org/repo/releases/tag/v4.0.0"/><summary>Major release</summary></entry>
    </feed>"""
    atom_entries = parse_feed_xml(atom_xml)
    assert len(atom_entries) == 1 and atom_entries[0]["link"].endswith("/v4.0.0")

    assert matches_keyword_filters("DeepSeek V4 Agent", "deepseek, llm", "ad") is True
    assert matches_keyword_filters("DeepSeek Ad Promo", "deepseek", "promo") is False

    # 2. Full Radar API CRUD + SSRF guard + live poll + 304 conditional cache
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        # Prevent background worker from trying to fetch example.org during test
        app.state.container.queue_worker.enqueue = AsyncMock()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            presets = await client.get("/api/v1/radar/presets", headers=AUTH)
            assert presets.status_code == 200 and len(presets.json()) >= 6

            bad = await client.post(
                "/api/v1/radar/feeds",
                headers=AUTH,
                json={"name": "SSRF", "feed_url": "http://127.0.0.1:8080/rss.xml"},
            )
            assert bad.status_code == 400

            created = await client.post(
                "/api/v1/radar/feeds",
                headers=AUTH,
                json={
                    "name": "AI Radar",
                    "feed_url": "https://feeds.example.org/ai.xml",
                    "feed_type": "rss",
                    "keyword_include": "DeepSeek, Agent",
                },
            )
            assert created.status_code == 201
            fid = created.json()["id"]

            with respx.mock(assert_all_called=False) as mock:
                mock.get("https://feeds.example.org/ai.xml").mock(
                    side_effect=[
                        httpx.Response(200, content=xxe_rss, headers={"ETag": '"etag-v1"'}),
                        httpx.Response(304),
                    ]
                )
                p1 = await client.post(f"/api/v1/radar/feeds/{fid}/poll", headers=AUTH)
                assert p1.status_code == 200
                r1 = p1.json()
                assert r1["ok"] is True
                assert r1["fetched_entries"] == 2
                assert r1["matched_entries"] == 1
                assert r1["ingested_count"] == 1

                p2 = await client.post(f"/api/v1/radar/feeds/{fid}/poll", headers=AUTH)
                assert p2.status_code == 200
                assert p2.json()["not_modified"] is True


@pytest.mark.asyncio
async def test_v4_auto_routing_rules_engine(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            col = await client.post("/api/v1/collections", headers=AUTH, json={"name": "核心AI库"})
            cid = col.json()["id"]

            rule_hi = await client.post(
                "/api/v1/intelligence/rules",
                headers=AUTH,
                json={
                    "name": "高干货MCP自动标星入库",
                    "conditions": {"source_types": ["github"], "quality_levels": ["high"], "keywords": ["MCP"]},
                    "actions": {"add_collection_id": cid, "add_tags": ["必看"], "set_starred": True},
                },
            )
            assert rule_hi.status_code == 201

            rule_low = await client.post(
                "/api/v1/intelligence/rules",
                headers=AUTH,
                json={
                    "name": "软广自动归档",
                    "conditions": {"quality_levels": ["low"]},
                    "actions": {"set_archived": True},
                },
            )
            assert rule_low.status_code == 201

            hi_id = await _seed_completed_item(app, source_type="github", title="MCP 最佳实战", quality_level="high", signal_score=5)
            lo_id = await _seed_completed_item(app, source_type="douyin", title="软广水帖", quality_level="low", signal_score=1)

            matched_hi = await app.state.container.intelligence_service.evaluate_item_rules(hi_id)
            matched_lo = await app.state.container.intelligence_service.evaluate_item_rules(lo_id)
            assert matched_hi == ["高干货MCP自动标星入库"]
            assert matched_lo == ["软广自动归档"]

            hi_detail = (await client.get(f"/api/v1/items/{hi_id}", headers=AUTH)).json()
            assert hi_detail["is_starred"] is True
            assert "必看" in hi_detail["tags"]
            assert cid in hi_detail["collection_ids"]

            lo_detail = (await client.get(f"/api/v1/items/{lo_id}", headers=AUTH)).json()
            assert lo_detail["is_archived"] is True

            rules = (await client.get("/api/v1/intelligence/rules", headers=AUTH)).json()
            assert all(r["hit_count"] == 1 for r in rules)


@pytest.mark.asyncio
async def test_v4_mcp_streamable_http_server(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        app.state.container.queue_worker.enqueue = AsyncMock()
        iid = await _seed_completed_item(
            app,
            source_type="github",
            title="EchoBox MCP 接入文档",
            tags=["MCP", "EchoBox"],
            entities=[("项目", "EchoBox"), ("协议", "MCP")],
            quality_level="high",
            signal_score=5,
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            unauth = await client.get("/mcp")
            assert unauth.status_code == 401

            info = await client.get("/mcp", headers=AUTH)
            assert info.status_code == 200
            assert info.json()["tools_count"] == 7

            init = await client.post(
                "/mcp",
                headers=AUTH,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            )
            assert init.status_code == 200
            assert init.headers.get("mcp-session-id") == "echobox-stateless"
            assert init.json()["result"]["serverInfo"]["version"] == "4.0.0"

            notif = await client.post(
                "/mcp",
                headers=AUTH,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert notif.status_code == 202

            tl = await client.post("/mcp", headers=AUTH, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = {t["name"] for t in tl.json()["result"]["tools"]}
            assert {"echobox_search", "echobox_get_item", "echobox_ingest", "echobox_graph_neighbors", "echobox_ask_kb"}.issubset(names)

            sr = await client.post(
                "/mcp",
                headers=AUTH,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "echobox_search", "arguments": {"query": "EchoBox", "mode": "fts"}},
                },
            )
            sr_res = sr.json()["result"]
            assert sr_res["isError"] is False
            assert iid in sr_res["content"][0]["text"]

            gr = await client.post(
                "/mcp",
                headers=AUTH,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "echobox_graph_neighbors", "arguments": {"query": "MCP"}},
                },
            )
            assert gr.json()["result"]["isError"] is False
            assert iid in gr.json()["result"]["content"][0]["text"]

            res_read = await client.post(
                "/mcp",
                headers=AUTH,
                json={"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "echobox://telemetry"}},
            )
            assert res_read.status_code == 200
            assert "platform_leaderboard" in res_read.json()["result"]["contents"][0]["text"]

            term = await client.delete("/mcp", headers=AUTH)
            assert term.status_code == 204


@pytest.mark.asyncio
async def test_v42_batch_operations_and_cross_index_consistency(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        id1 = await _seed_completed_item(
            app, source_type="github", title="FastAPI 异步连接池实战", tags=["FastAPI"], entities=[("框架", "FastAPI")]
        )
        id2 = await _seed_completed_item(
            app, source_type="bilibili", title="SQLite WAL 调优笔记", tags=["SQLite"], entities=[("数据库", "SQLite")]
        )
        id3 = await _seed_completed_item(
            app, source_type="web", title="临时草稿待删", tags=["草稿"], entities=[]
        )

        # Verify FTS5 rowid is aligned 1:1 with items.rowid (O(log N) seek invariant)
        async with app.state.container.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM items i
                JOIN items_fts f ON f.rowid = i.rowid AND f.item_id = i.id
                """
            )
            assert int((await cur.fetchone())["cnt"]) == 3

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            col = (await client.post("/api/v1/collections", headers=AUTH, json={"name": "性能调优"})).json()
            cid = col["id"]

            r_star = await client.post(
                "/api/v1/items/batch", headers=AUTH, json={"item_ids": [id1, id2], "action": "star"}
            )
            assert r_star.status_code == 200 and r_star.json()["affected"] == 2

            r_col = await client.post(
                "/api/v1/items/batch",
                headers=AUTH,
                json={"item_ids": [id1, id2], "action": "add_collection", "collection_id": cid},
            )
            assert r_col.status_code == 200 and r_col.json()["affected"] == 2

            r_tag = await client.post(
                "/api/v1/items/batch",
                headers=AUTH,
                json={"item_ids": [id1, id2], "action": "add_tag", "tag": "必读精选"},
            )
            assert r_tag.status_code == 200 and r_tag.json()["affected"] == 2

            r_qual = await client.post(
                "/api/v1/items/batch",
                headers=AUTH,
                json={"item_ids": [id2], "action": "set_quality", "quality_level": "high"},
            )
            assert r_qual.status_code == 200 and r_qual.json()["affected"] == 1

            # Verify PATCH updates BOTH FTS5 search and Knowledge Graph entities (cross-index consistency)
            patch_r = await client.patch(
                f"/api/v1/items/{id1}",
                headers=AUTH,
                json={"tags": ["FastAPI", "必读精选", "ZeroCopyTag"], "parsed_title": "FastAPI 零拷贝连接池"},
            )
            assert patch_r.status_code == 200

            search_r = await client.get("/api/v1/items?q=零拷贝", headers=AUTH)
            assert search_r.status_code == 200
            assert [it["id"] for it in search_r.json()["items"]] == [id1]

            nb_r = await client.get("/api/v1/intelligence/graph/neighbors?q=ZeroCopyTag", headers=AUTH)
            assert nb_r.status_code == 200
            assert id1 in {it["id"] for it in nb_r.json()["items"]}

            # Batch archive -> unarchive -> delete
            r_arch = await client.post(
                "/api/v1/items/batch", headers=AUTH, json={"item_ids": [id2], "action": "archive"}
            )
            assert r_arch.status_code == 200 and r_arch.json()["affected"] == 1
            r_unarch = await client.post(
                "/api/v1/items/batch", headers=AUTH, json={"item_ids": [id2], "action": "unarchive"}
            )
            assert r_unarch.status_code == 200 and r_unarch.json()["affected"] == 1

            r_del = await client.post(
                "/api/v1/items/batch", headers=AUTH, json={"item_ids": [id3], "action": "delete"}
            )
            assert r_del.status_code == 200 and r_del.json()["affected"] == 1
            d3 = await client.get(f"/api/v1/items/{id3}", headers=AUTH)
            assert d3.status_code == 404


@pytest.mark.asyncio
async def test_v42_smart_collections_suggest_and_apply(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        for idx in range(3):
            await _seed_completed_item(
                app,
                source_type="github",
                title=f"Rust Tokio 异步实践 #{idx + 1}",
                tags=["Rust", "Tokio"],
                entities=[("语言", "Rust"), ("库", "Tokio")],
            )
        for idx in range(3):
            await _seed_completed_item(
                app,
                source_type="bilibili",
                title=f"黑神话悟空配装攻略 #{idx + 1}",
                category="游戏攻略",
                tags=["黑神话", "配装"],
                entities=[("游戏", "黑神话悟空")],
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sug = await client.get("/api/v1/collections/suggest", headers=AUTH)
            assert sug.status_code == 200
            clusters = sug.json()
            assert len(clusters) >= 2
            top = clusters[0]
            assert top["item_count"] >= 2
            assert top["already_exists"] is False

            applied = await client.post(
                "/api/v1/collections/apply-suggestion",
                headers=AUTH,
                json={
                    "name": top["name"],
                    "description": top["description"],
                    "color": top["color"],
                    "item_ids": top["item_ids"],
                },
            )
            assert applied.status_code == 201
            created = applied.json()
            assert created["item_count"] == len(top["item_ids"])

            # Subsequent suggestion marks it as already_exists
            sug2 = await client.get("/api/v1/collections/suggest", headers=AUTH)
            by_name = {c["name"]: c for c in sug2.json()}
            assert by_name[top["name"]]["already_exists"] is True


@pytest.mark.asyncio
async def test_v42_ebbinghaus_spaced_repetition_and_batch_dossier(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        id1 = await _seed_completed_item(
            app, source_type="github", title="开源向量库评测 A", tags=["VectorDB"], signal_score=5
        )
        id2 = await _seed_completed_item(
            app, source_type="web", title="开源向量库评测 B", tags=["VectorDB"], signal_score=4
        )
        await _seed_completed_item(
            app, source_type="web", title="不相关烘焙菜谱", tags=["烘焙"], signal_score=3
        )

        app.state.container.llm_service.generate_dossier = AsyncMock(
            return_value={
                "title": "批量自选向量库研报",
                "executive_summary": "仅基于选中的 2 条情报交叉分析。",
                "confidence_score": 91,
                "consensus_points": [{"claim": "性能优异", "evidence": "双源印证", "citation_indices": [1, 2]}],
                "contradictions": [],
                "comparison_matrix": {"columns": ["方案", "评价"], "rows": [["A", "快"], ["B", "省内存"]]},
                "action_playbook": [{"step": "按数据量选型", "priority": "high", "expected_impact": "降本"}],
                "blind_spots": [],
            }
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Ebbinghaus progression: 3d -> 7d -> 14d -> 30d
            expected_days = [3, 7, 14, 30]
            for step, exp_d in enumerate(expected_days, start=1):
                r = await client.post(
                    f"/api/v1/items/{id1}/reviewed",
                    headers=AUTH,
                    json={"clear_reminder": True, "spaced_next": True},
                )
                assert r.status_code == 200
                body = r.json()
                assert body["review_count"] == step
                assert body["remind_at"] is not None
                dt = datetime.fromisoformat(body["remind_at"].replace("Z", "+00:00"))
                delta_days = (dt - datetime.now(timezone.utc)).total_seconds() / 86400.0
                assert exp_d - 0.1 <= delta_days <= exp_d + 0.1

            # Explicit batch item_ids dossier synthesis must only include id1 and id2
            gen = await client.post(
                "/api/v1/intelligence/dossiers/generate",
                headers=AUTH,
                json={"topic": "向量库选型对比", "item_ids": [id1, id2]},
            )
            assert gen.status_code == 201
            d = gen.json()
            assert d["item_count"] == 2
            assert {it["id"] for it in d["cited_items"]} == {id1, id2}


@pytest.mark.asyncio
async def test_v42_optimize_db_etag_304_and_binary_gzip_bypass(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        id1 = await _seed_completed_item(
            app, source_type="github", title="GZip 与 ETag 验证条目", tags=["Perf", "HTTP"]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. One-click DB optimize diagnostics
            opt = await client.post("/api/v1/settings/optimize-db", headers=AUTH)
            assert opt.status_code == 200
            od = opt.json()
            assert od["ok"] is True
            assert od["db"]["db_size_bytes"] > 0
            assert od["db"]["items_count"] == 1
            assert od["worker"]["concurrency"] == 3
            assert "http_pool" in od

            # 2. Weak ETag + 304 Not Modified on facets, graph, analytics + auto-invalidation on mutation
            for url in (
                "/api/v1/items/facets",
                "/api/v1/intelligence/graph?min_entity_degree=1",
                "/api/v1/intelligence/analytics",
            ):
                r1 = await client.get(url, headers=AUTH)
                assert r1.status_code == 200
                etag = r1.headers.get("etag")
                assert etag and etag.startswith('W/"')
                r2 = await client.get(url, headers={**AUTH, "If-None-Match": etag})
                assert r2.status_code == 304

            # Mutate item -> data_version bumps -> old facets ETag returns 200 with new ETag
            old_etag = (await client.get("/api/v1/items/facets", headers=AUTH)).headers["etag"]
            await client.patch(f"/api/v1/items/{id1}", headers=AUTH, json={"category": "系统架构"})
            r_after = await client.get("/api/v1/items/facets", headers={**AUTH, "If-None-Match": old_etag})
            assert r_after.status_code == 200
            assert r_after.headers["etag"] != old_etag

            # 3. Binary ZIP export bypasses SmartGZipMiddleware even with Accept-Encoding: gzip
            zip_r = await client.get(
                "/api/v1/collections/export/all",
                headers={**AUTH, "Accept-Encoding": "gzip"},
            )
            assert zip_r.status_code == 200
            assert zip_r.headers.get("content-encoding") != "gzip"
            with zipfile.ZipFile(io.BytesIO(zip_r.content), "r") as zf:
                assert len(zf.namelist()) >= 1


async def test_v42_serializes_retries_for_the_same_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(_make_settings(tmp_path))
    worker = app.state.container.queue_worker
    first_started = asyncio.Event()
    first_release = asyncio.Event()
    other_started = asyncio.Event()
    calls = []

    async def process(job):
        calls.append((job.item_id, job.reparse))
        if job.item_id == "other":
            other_started.set()
        elif job.reparse:
            first_started.set()
            await first_release.wait()

    monkeypatch.setattr(worker, "process_item", process)
    async with app.router.lifespan_context(app):
        try:
            await worker.enqueue("same")
            await asyncio.wait_for(first_started.wait(), timeout=5)
            await worker.enqueue("same", reparse=False)
            await worker.enqueue("other")
            await asyncio.wait_for(other_started.wait(), timeout=5)
            assert calls == [("same", True), ("other", True)]
            assert worker.pending_count == 1

            first_release.set()
            await asyncio.wait_for(worker._queue.join(), timeout=5)
            assert calls == [("same", True), ("other", True), ("same", False)]
        finally:
            first_release.set()


async def test_v42_batch_tags_keep_structured_text_indexed(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        item_id = await _seed_completed_item(app, entities=[("工具", "SearchOnlyTerm")])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=AUTH) as client:
            item_path = f"/api/v1/items/{item_id}"
            assert (await client.patch(item_path, json={"user_note": "我的备注"})).status_code == 200
            batch = {"item_ids": [item_id], "action": "add_tag", "tag": "精选"}
            assert (await client.post("/api/v1/items/batch", json=batch)).json()["affected"] == 1
            async with app.state.container.db.connect() as conn:
                cur = await conn.execute(
                    "SELECT item_id FROM items_fts WHERE items_fts MATCH ?", ("searchonlyterm",)
                )
                assert [row["item_id"] for row in await cur.fetchall()] == [item_id]

            tags = [f"tag-{i}" for i in range(16)]
            assert (await client.patch(item_path, json={"tags": tags})).status_code == 200
            assert (await client.post("/api/v1/items/batch", json=batch)).json()["affected"] == 0
            assert (await client.get(item_path)).json()["tags"] == tags


async def test_v42_item_edit_rolls_back_if_indexing_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        old_title = "修改前标题"
        item_id = await _seed_completed_item(app, title=old_title)
        db = app.state.container.db
        monkeypatch.setattr(db, "write_item_fts", AsyncMock(side_effect=RuntimeError("index write failed")))
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=AUTH) as client:
            item_url = f"/api/v1/items/{item_id}"
            assert (await client.patch(item_url, json={"parsed_title": "修改后标题"})).status_code == 500
            assert (await client.get(item_url)).json()["parsed_title"] == old_title


async def test_v42_ota_same_name_uploads_keep_distinct_files(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        payloads = {1: b"PK\x03\x04first-test-apk", 2: b"PK\x03\x04second-test-apk"}
        filename = "a" * 123 + ".APK"
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=AUTH) as client:
            responses = await asyncio.gather(*(
                client.post(
                    "/api/v1/app/release",
                    data={"version_code": str(version), "version_name": str(version)},
                    files={"file": (filename, payload, "application/vnd.android.package-archive")},
                )
                for version, payload in payloads.items()
            ))
            assert [response.status_code for response in responses] == [201, 201]
            releases = [response.json() for response in responses]
            assert releases[0]["apk_filename"] != releases[1]["apk_filename"]
            for release in releases:
                assert release["download_url"] == f"/api/v1/app/apk/{release['apk_filename']}"
                named = await client.get(release["download_url"])
                payload = payloads[release["version_code"]]
                assert named.content == payload
                assert release["sha256"] == hashlib.sha256(payload).hexdigest()

            latest = (await client.get("/api/v1/app/version")).json()
            apk = await client.get(latest["download_url"])
            assert apk.content == payloads[latest["version_code"]]
            assert latest["sha256"] == hashlib.sha256(apk.content).hexdigest()
            assert (await client.get("/api/v1/app/apk/latest")).content == apk.content
            assert not list(app.state.container.settings.releases_path.glob("*.tmp"))


@pytest.mark.asyncio
async def test_v43_read_queue_cards_and_cache_invalidation(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        service = app.state.container.item_service
        search = dict(q="echotoken", tag="工程", is_read=False)
        assert (await service.list_items(**search)).total == 0
        assert (await service.list_items()).total == 0
        one = await _seed_completed_item(app, title="echotoken v1", tags=["工程", "Java"])
        two = await _seed_completed_item(app, title="echotoken v2", tags=["工程师", "JavaScript"])
        assert (await service.list_items()).total == 2
        first = await service.list_items(**search)
        assert [item.id for item in first.items] == [one]
        first.items.clear()
        assert (await service.list_items(**search)).items[0].id == one
        assert (await service.list_items(q="echotoken")).total == 2
        assert (await service.list_items(tag="Java")).total == 1
        assert (await service.list_items(tag="工程", source_type="web")).total == 0

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            base = "/api/v1/items"
            cards = f"{base}/cards"
            assert (await client.post(cards, json=[one])).status_code in (401, 403)
            for ids in ([], [one] * 101):
                assert (await client.post(cards, headers=AUTH, json=ids)).status_code == 422
            resp = await client.post(cards, headers=AUTH, json=[two, one, two, "missing"])
            assert [card["id"] for card in resp.json()] == [two, one]
            for action, count in [("read", 1), ("read", 0), ("unread", 1), ("unread", 0)]:
                response = await client.post(
                    f"{base}/batch", headers=AUTH, json={"action": action, "item_ids": [one]}
                )
                assert response.json()["affected"] == count
                result = await client.get(base, headers=AUTH, params=search)
                assert result.json()["total"] == int(action == "unread")
                assert (await service.list_items(tag="工程", is_read=True)).total == int(action == "read")

            for action, expected in [("archive", 0), ("unarchive", 1), ("delete", 0)]:
                response = await client.post(
                    f"{base}/batch", headers=AUTH, json={"action": action, "item_ids": [one]}
                )
                assert response.json()["affected"] == 1
                assert (await service.list_items(**search)).total == expected
                assert (await service.list_items(tag="工程")).total == expected
                archived = await service.list_items(tag="工程", is_archived=True)
                assert archived.total == int(action == "archive")
            assert not await service.get_cards([one])
            assert (await service.list_items()).total == 1


@pytest.mark.asyncio
async def test_v43_legacy_tag_backfill_and_fts_repair(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    c = app.state.container
    db = c.db
    await db.init()
    try:
        one = await _seed_completed_item(app, title="legacytoken", tags=["C++", "索引"])
        two = await _seed_completed_item(app, title="otherword", tags=["预留"])
        async with db.connect() as conn:
            await conn.executescript("""
                DROP TRIGGER items_tags_insert;
                DROP TRIGGER items_tags_update;
                DROP TABLE item_tags;
                UPDATE feed_state SET tags_indexed = 0;
                UPDATE items_fts SET rowid = rowid + 500;
                INSERT INTO items_fts(item_id, title_seg) VALUES (NULL, 'orphan');
            """)
            await conn.execute("UPDATE items SET tags_json = 'broken{' WHERE id = ?", (two,))
            await conn.commit()
        for _ in range(2):
            await db.init()
            assert (await c.item_service.get_detail(two)).tags == []
            assert (await c.item_service.list_items()).total == 2
            found = await c.item_service.list_items(tag="C++")
            assert found.total == 1 and found.items[0].id == one
            beyond = await c.item_service.list_items(tag="C++", q="++", page_size=1, page=2)
            assert not beyond.items and beyond.total == 1
            async with db.connect() as conn:
                cur = await conn.execute("SELECT COUNT(*) FROM item_tags")
                assert (await cur.fetchone())[0] == 2
                cur = await conn.execute("""
                    SELECT i.id FROM items i
                    JOIN items_fts ON items_fts.rowid = i.rowid AND items_fts.item_id = i.id
                    WHERE items_fts MATCH 'legacytoken'
                """)
                assert [row[0] for row in await cur.fetchall()] == [one]
        async with db.connect() as conn:
            await conn.execute("UPDATE items SET tags_json = ? WHERE id = ?", ('["新标签", "新标签"]', one))
            await conn.commit()
        assert (await c.item_service.list_items(tag="新标签")).total == 1
        assert (await c.item_service.list_items(tag="C++")).total == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v43_external_writes_refresh_counts_facets_and_search(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        c = app.state.container
        iid = await _seed_completed_item(app, title="facetprobe", tags=["收集"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=AUTH) as client:
            url = "/api/v1/items/facets"
            etag = (await client.get(url)).headers["etag"]
            assert (await c.item_service.list_items()).total == 1
            assert (await c.item_service.list_items(q="facetprobe")).total == 1
            # Simulate a second process committing without a Python bump_version().
            async with c.db.connect() as conn:
                await conn.execute("DELETE FROM items WHERE id = ?", (iid,))
                await conn.commit()
                cur = await conn.execute("SELECT COUNT(*) FROM items_fts WHERE items_fts MATCH 'facetprobe'")
                assert (await cur.fetchone())[0] == 0
            assert (await c.item_service.list_items()).total == 0
            assert (await c.item_service.list_items(q="facetprobe")).total == 0
            changed = await client.get(url, headers={"If-None-Match": etag})
            assert changed.status_code == 200 and changed.json()["tags"] == []


@pytest.mark.asyncio
async def test_hot_reads_follow_independent_wal_commits(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        c = app.state.container
        iid = await _seed_completed_item(app, title="原始收藏", tags=["读书"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers=AUTH) as client:
            paths = ["items", "items/review", f"items/{iid}", "items/facets", "todos", "todos/replacements",
                     "collections", "digests", "settings/usage", "study/today", "inquiries",
                     "intelligence/graph", "intelligence/analytics"]
            tags = {}
            for path in paths:
                url = "/api/v1/" + path
                first = await client.get(url)
                assert first.status_code == 200, path
                tags[path] = first.headers["etag"]
                again = await client.get(url, headers={"If-None-Match": tags[path]})
                assert again.status_code == 304 and not again.content, path

            service = c.item_service
            original = await service.list_items()
            original.items.clear()
            assert (await service.list_items()).items[0].id == iid
            assert not (await service.list_items(collection_id="c")).items
            version = c.db.data_version
            now = utc_now_iso()
            with closing(sqlite3.connect(c.db.db_path)) as external:
                external.execute("INSERT INTO todos(id,item_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
                                 ("t", iid, "外部待办", now, now))
                external.execute("INSERT INTO item_chats VALUES(?,?,?,?,?)", ("m", iid, "user", "问题", now))
                external.execute("INSERT INTO collections(id,name,created_at,updated_at) VALUES(?,?,?,?)",
                                 ("c", "专题", now, now))
                external.execute("INSERT INTO collection_items VALUES(?,?,?)", ("c", iid, now))
                external.execute("""INSERT INTO todo_replacements(id,item_id,title,priority,created_at,replaced_at)
                                    VALUES(?,?,?,?,?,?)""", ("r", iid, "旧建议", "normal", now, now))
                external.commit()
                detail = await service.get_detail(iid)
                assert detail.todos[0].title == "外部待办" and detail.chat_messages[0].content == "问题"
                assert detail.collection_ids == ["c"]
                assert (await service.list_items(collection_id="c")).total == 1
                for path in ("todos", "todos/replacements", "collections", f"items/{iid}"):
                    result = await client.get("/api/v1/" + path, headers={"If-None-Match": tags[path]})
                    assert result.status_code == 200 and result.headers["etag"] != tags[path]
                external.execute("UPDATE todos SET title='修改' WHERE id='t'")
                external.execute("UPDATE item_chats SET content='追问' WHERE id='m'")
                external.commit()
                detail = await service.get_detail(iid)
                assert detail.todos[0].title == "修改" and detail.chat_messages[0].content == "追问"
                external.execute("UPDATE items SET is_archived=1 WHERE id=?", (iid,))
                external.commit()
                assert not (await service.list_items()).items
                for path in ("items", "items/review", "items/facets", "study/today",
                             "intelligence/graph", "intelligence/analytics"):
                    result = await client.get("/api/v1/" + path, headers={"If-None-Match": tags[path]})
                    assert result.status_code == 200 and result.headers["etag"] != tags[path], path
            assert version == c.db.data_version
            assert c.db.read_cache


def test_precompressed_document_and_csp(tmp_path: Path) -> None:
    import base64

    with TestClient(create_app(_make_settings(tmp_path))) as client:
        zipped = client.get("/", headers={"Accept-Encoding": "br, gzip"})
        plain = client.get("/", headers={"Accept-Encoding": "gzip;q=0, identity"})
        assert zipped.headers["content-encoding"] == "gzip" and "content-encoding" not in plain.headers
        assert zipped.headers["vary"] == plain.headers["vary"] == "Accept-Encoding"
        assert zipped.content == plain.content
        assert plain.content.count(b"<script>") == plain.content.count(b"</script>") == 1
        script = plain.content.split(b"<script>")[1].split(b"</script>")[0]
        signature = base64.b64encode(hashlib.sha256(script).digest()).decode()
        assert f"script-src 'sha256-{signature}'" in plain.headers["content-security-policy"]
        assert b"gatePairInput" in plain.content and b"/settings/pair/claim" in script


@pytest.mark.asyncio
async def test_no_model_first_note_is_searchable_and_ready_for_study(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path).model_copy(update={"default_llm_api_key": ""})
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        c = app.state.container
        assert not (await c.item_service.get_review_data()).daily_picks
        assert not (await c.study_service.today()).cards
        note = "先合上书复述一段，再对照原文。" * 100 + " retrievalmarker"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers=AUTH) as client:
            response = await client.post("/api/v1/ingest", json={"raw_text": note})
            assert response.status_code == 202
            iid = response.json()["item_id"]
        await asyncio.wait_for(c.queue_worker._queue.join(), timeout=10)
        item = await c.item_service.get_detail(iid)
        assert item.status == "completed" and not item.error_message
        assert item.quality_level is None and item.parsed_content == note
        assert item.summary_blocks["blocks"][0]["title"] == "原文摘录"
        assert (await c.item_service.list_items(q="retrievalmarker")).items[0].id == iid
        assert (await c.study_service.today()).cards[0].source.id == iid
        assert (await c.item_service.get_review_data()).daily_picks[0].id == iid
