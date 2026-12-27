from __future__ import annotations

import asyncio
import html
import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.config import Settings
from app.core.read_cache import cached_read
from app.core.db import Database
from app.core.events import EventBus
from app.core.tz import get_local_tz
from app.models.domain import new_id, utc_now_iso
from app.models.schemas import (
    AutoRuleActions,
    AutoRuleConditions,
    AutoRuleCreateRequest,
    AutoRuleResponse,
    AutoRuleUpdateRequest,
    DailyActivityPoint,
    DossierContent,
    DossierDetail,
    DossierGenerateRequest,
    DossierListItem,
    FacetEntry,
    GraphEdge,
    GraphNode,
    KbCitedItem,
    KnowledgeGraphResponse,
    KnowledgeGraphSummary,
    PlatformTelemetryStat,
    SummaryOutput,
    TelemetryAnalyticsResponse,
)
from app.services.item_helpers import _call_with_optional_kwargs
from app.services.item_service import ItemService, _item_search_text, _parse_quality_audit
from app.services.llm_service import LLMService, summary_to_search_text

from app.services.dossier_renderer import (
    _normalize_entity_key as _normalize_entity_key,
    extract_entities_from_row as extract_entities_from_row,
    _coerce_dossier_content as _coerce_dossier_content,
    render_dossier_markdown as render_dossier_markdown,
    render_dossier_html as render_dossier_html,
)

logger = logging.getLogger(__name__)


class IntelligenceService:
    """V4.0 Knowledge Graph, Executive Telemetry, Decision Dossiers & Auto-Routing Rules Engine."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        item_service: ItemService,
        llm_service: LLMService,
        event_bus: EventBus,
        wecom_connector: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.item_service = item_service
        self.llm_service = llm_service
        self.event_bus = event_bus
        self.wecom_connector = wecom_connector
        self._backfilled_once = False
        self._enabled_rules_cache: list[AutoRuleResponse] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _invalidate_rules_cache(self) -> None:
        self._enabled_rules_cache = None

    # ==========================================================================
    # 1. Knowledge Graph & Entity Indexing
    # ==========================================================================

    async def sync_item_entities(self, item_id: str) -> int:
        return await self.sync_many_item_entities([item_id])

    async def sync_many_item_entities(self, item_ids: list[str]) -> int:
        uniq_ids = list(dict.fromkeys(item_ids))
        if not uniq_ids:
            return 0
        ph = ",".join("?" for _ in uniq_ids)
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            rows = await conn.execute_fetchall(
                f"""
                SELECT id, category, tags_json, summary_blocks_json, created_at
                FROM items WHERE id IN ({ph})
                """,
                uniq_ids,
            )
            desired: dict[tuple[str, str], tuple[str, str, float, str]] = {}
            for row in rows:
                ts = row["created_at"] or utc_now_iso()
                for key, name, kind, weight in extract_entities_from_row(dict(row)):
                    desired[(row["id"], key)] = (name, kind, float(weight), ts)

            existing_rows = await conn.execute_fetchall(
                f"""
                SELECT item_id, entity_key, entity_name, entity_type, weight
                FROM item_entities
                WHERE item_id IN ({ph})
                """,
                uniq_ids,
            )
            existing: dict[tuple[str, str], tuple[str, str, float]] = {
                (r["item_id"], r["entity_key"]): (r["entity_name"], r["entity_type"], float(r["weight"]))
                for r in existing_rows
            }

            to_delete = [pair for pair in existing if pair not in desired]
            to_update = [
                (name, kind, weight, iid, ek)
                for (iid, ek), (name, kind, weight, _ts) in desired.items()
                if (iid, ek) in existing and existing[(iid, ek)] != (name, kind, weight)
            ]
            to_insert = [
                (iid, ek, name, kind, weight, ts)
                for (iid, ek), (name, kind, weight, ts) in desired.items()
                if (iid, ek) not in existing
            ]

            if to_delete:
                await conn.executemany(
                    "DELETE FROM item_entities WHERE item_id = ? AND entity_key = ?",
                    to_delete,
                )
            if to_update:
                await conn.executemany(
                    """
                    UPDATE item_entities
                    SET entity_name = ?, entity_type = ?, weight = ?
                    WHERE item_id = ? AND entity_key = ?
                    """,
                    to_update,
                )
            if to_insert:
                await conn.executemany(
                    """
                    INSERT INTO item_entities(
                        item_id, entity_key, entity_name, entity_type, weight, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    to_insert,
                )

            if to_delete or to_update or to_insert:
                await conn.commit()
            else:
                await conn.rollback()
            return len(desired)

    async def backfill_entities_if_needed(self, force: bool = False) -> int:
        if self._backfilled_once and not force:
            return 0
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT i.id, i.category, i.tags_json, i.summary_blocks_json, i.created_at
                FROM items i
                WHERE i.status IN ('completed', 'degraded')
                  AND NOT EXISTS (SELECT 1 FROM item_entities ie WHERE ie.item_id = i.id)
                LIMIT 500
                """
            )
            rows = await cur.fetchall()
            if not rows:
                self._backfilled_once = True
                return 0
            inserts: list[tuple[str, str, str, str, float, str]] = []
            for r in rows:
                now = r["created_at"] or utc_now_iso()
                for k, name, etype, weight in extract_entities_from_row(dict(r)):
                    inserts.append((r["id"], k, name, etype, weight, now))
            if inserts:
                await conn.executemany(
                    """
                    INSERT OR IGNORE INTO item_entities (item_id, entity_key, entity_name, entity_type, weight, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    inserts,
                )
                await conn.commit()
            self._backfilled_once = len(rows) < 500
            return len(rows)

    async def on_item_completed(self, item_id: str) -> None:
        # Evaluate auto-routing rules first so any rule-added tags are indexed in a single entity sync.
        await self.evaluate_item_rules(item_id, sync_entities=False)
        await self.sync_item_entities(item_id)

    @cached_read(24, http_route="get_knowledge_graph")
    async def get_knowledge_graph(
        self,
        *,
        max_items: int = 80,
        min_entity_degree: int = 1,
        source_type: str | None = None,
        collection_id: str | None = None,
        include_quarantined: bool = False,
    ) -> KnowledgeGraphResponse:
        await self.backfill_entities_if_needed()
        max_items = max(5, min(150, max_items))
        min_entity_degree = max(1, min(10, min_entity_degree))
        where = ["i.is_archived = 0", "i.status IN ('completed', 'degraded')"]
        params: list[Any] = []
        if source_type and source_type != "all":
            where.append("i.source_type = ?")
            params.append(source_type)
        if collection_id:
            where.append(
                "EXISTS (SELECT 1 FROM collection_items ci WHERE ci.item_id = i.id AND ci.collection_id = ?)"
            )
            params.append(collection_id)
        if not include_quarantined:
            where.append("(i.quality_level IS NULL OR i.quality_level NOT IN ('low', 'caution'))")

        async with self.db.connect() as conn:
            cur = await conn.execute(
                f"""
                SELECT i.id, i.parsed_title, i.source_type, i.category, i.quality_level, i.signal_score
                FROM items i
                WHERE {' AND '.join(where)}
                ORDER BY i.created_at DESC
                LIMIT ?
                """,
                [*params, max_items],
            )
            item_rows = list(await cur.fetchall())
            if not item_rows:
                return KnowledgeGraphResponse()

            item_ids = [r["id"] for r in item_rows]
            ph = ",".join("?" for _ in item_ids)
            ecur = await conn.execute(
                f"""
                SELECT item_id, entity_key, entity_name, entity_type, weight
                FROM item_entities
                WHERE item_id IN ({ph})
                """,
                item_ids,
            )
            ent_rows = list(await ecur.fetchall())

        ent_items: dict[str, set[str]] = defaultdict(set)
        ent_meta: dict[str, tuple[str, str, float]] = {}
        item_ent_keys: dict[str, set[str]] = defaultdict(set)
        for er in ent_rows:
            ek = er["entity_key"]
            iid = er["item_id"]
            ent_items[ek].add(iid)
            item_ent_keys[iid].add(ek)
            prev = ent_meta.get(ek)
            if prev is None or float(er["weight"]) > prev[2]:
                ent_meta[ek] = (er["entity_name"], er["entity_type"], float(er["weight"]))

        # Filter entities by minimum degree, gracefully falling back to degree >= 1 if empty
        kept_keys = [k for k, s in ent_items.items() if len(s) >= min_entity_degree]
        if not kept_keys and min_entity_degree > 1:
            kept_keys = list(ent_items.keys())
        kept_keys.sort(key=lambda k: (-len(ent_items[k]), -ent_meta[k][2], k))
        kept_keys = kept_keys[:55]

        nodes: list[GraphNode] = []
        edges: list[GraphEdge] = []
        item_degree: Counter[str] = Counter()

        for ek in kept_keys:
            name, etype, w = ent_meta[ek]
            deg = len(ent_items[ek])
            nodes.append(
                GraphNode(
                    id=f"ent:{ek}",
                    kind="entity",
                    label=name,
                    entity_type=etype,
                    degree=deg,
                    weight=round(w * deg, 2),
                )
            )
            for iid in ent_items[ek]:
                edges.append(GraphEdge(source=f"item:{iid}", target=f"ent:{ek}", kind="mentions", weight=w))
                item_degree[iid] += 1

        # Inverted-index co-occurrence counting (O(sum deg(e)^2) over actual shared hubs instead of O(N^2) set intersections)
        pair_counts: Counter[tuple[str, str]] = Counter()
        for ek in kept_keys:
            members = sorted(ent_items[ek])
            m_len = len(members)
            if m_len < 2 or m_len > 60:
                continue
            for i in range(m_len):
                a = members[i]
                for j in range(i + 1, m_len):
                    pair_counts[(a, members[j])] += 1
        co_pairs = [(cnt, a, b) for (a, b), cnt in pair_counts.items() if cnt >= 2]
        co_pairs.sort(key=lambda x: -x[0])
        for shared, a, b in co_pairs[:120]:
            edges.append(GraphEdge(source=f"item:{a}", target=f"item:{b}", kind="co_occurs", weight=float(shared)))
            item_degree[a] += 1
            item_degree[b] += 1

        isolated = 0
        for r in item_rows:
            iid = r["id"]
            deg = item_degree.get(iid, 0)
            if deg == 0:
                isolated += 1
            nodes.append(
                GraphNode(
                    id=f"item:{iid}",
                    kind="item",
                    label=(r["parsed_title"] or "未命名情报")[:40],
                    source_type=r["source_type"],
                    category=r["category"] or "未分类",
                    quality_level=r["quality_level"],
                    signal_score=r["signal_score"],
                    degree=deg,
                    weight=float(r["signal_score"] or 3),
                    item_id=iid,
                )
            )

        n_cnt = len(nodes)
        density = round((2.0 * len(edges)) / (n_cnt * (n_cnt - 1)), 4) if n_cnt > 1 else 0.0
        top_hubs = [
            {"key": k, "name": ent_meta[k][0], "type": ent_meta[k][1], "count": len(ent_items[k])}
            for k in kept_keys[:10]
        ]

        res = KnowledgeGraphResponse(
            nodes=nodes,
            edges=edges,
            summary=KnowledgeGraphSummary(
                total_nodes=n_cnt,
                total_edges=len(edges),
                item_nodes=len(item_rows),
                entity_nodes=len(kept_keys),
                top_hubs=top_hubs,
                isolated_items=isolated,
                density=density,
            ),
        )
        return res

    @cached_read(16, http_route="get_graph_neighbors")
    async def get_entity_neighbors(self, query: str, limit: int = 12) -> dict[str, Any]:
        await self.backfill_entities_if_needed()
        q_clean = _normalize_entity_key(query)
        limit = max(1, min(30, limit))
        if not q_clean:
            return {"query": "", "matched_entities": [], "items": [], "related_entities": []}

        like_pat = f"%{q_clean}%"
        async with self.db.connect() as conn:
            # Limit IDs before loading wide item text. All three sets share a WAL snapshot.
            rows = await conn.execute_fetchall("""
                WITH matched AS MATERIALIZED (
                    SELECT entity_key, entity_name, entity_type, item_count
                    FROM entity_stats
                    WHERE entity_key LIKE :pattern OR LOWER(entity_name) LIKE :pattern
                    ORDER BY item_count DESC, entity_key ASC LIMIT 10
                ), candidates AS (
                    -- Only the first N per key can appear in the global top N,
                    -- even when the same item is linked to multiple keys.
                    SELECT m.entity_key, json_each.value AS id
                    FROM matched m, json_each((
                        SELECT json_group_array(item_id) FROM (
                            SELECT item_id FROM entity_rank WHERE entity_key=m.entity_key
                            ORDER BY score DESC, created_at DESC, item_id LIMIT :limit
                        )
                    ))
                ), selected AS MATERIALIZED (
                    SELECT i.id
                    FROM candidates c CROSS JOIN items i ON i.id=c.id
                    GROUP BY i.id
                    ORDER BY COALESCE(i.signal_score,3) DESC, i.created_at DESC,
                             MIN(c.entity_key), i.id LIMIT :limit
                ), related AS (
                    SELECT entity_key, entity_name, entity_type, COUNT(*) AS cnt
                    FROM item_entities
                    WHERE item_id IN (SELECT id FROM selected)
                      AND entity_key NOT IN (SELECT entity_key FROM matched)
                    GROUP BY entity_key ORDER BY cnt DESC LIMIT 12
                )
                SELECT 0 AS kind, entity_key AS id, entity_name AS parsed_title, entity_type AS source_type,
                       item_count AS category, NULL AS summary_tldr, NULL AS quality_level,
                       NULL AS signal_score, NULL AS created_at FROM matched
                UNION ALL
                SELECT 1, i.id, i.parsed_title, i.source_type, i.category, i.summary_tldr,
                       i.quality_level, i.signal_score, i.created_at
                FROM selected s CROSS JOIN items i ON i.id=s.id
                UNION ALL
                SELECT 2, entity_key, entity_name, entity_type, cnt, NULL, NULL, NULL, NULL FROM related
            """, {"pattern": like_pat, "limit": limit})
            matched, item_rows, related_entities = [], [], []
            for row in rows:
                if row["kind"] == 1:
                    item_rows.append(row)
                else:
                    target = matched if row["kind"] == 0 else related_entities
                    target.append({"key": row[1], "name": row[2], "type": row[3], "count": int(row[4])})

        return {
            "query": query,
            "matched_entities": matched,
            "items": [
                {
                    "id": r["id"],
                    "title": r["parsed_title"] or "未命名情报",
                    "source_type": r["source_type"],
                    "category": r["category"] or "未分类",
                    "tldr": r["summary_tldr"] or "",
                    "quality_level": r["quality_level"],
                    "signal_score": r["signal_score"],
                    "created_at": r["created_at"],
                }
                for r in item_rows
            ],
            "related_entities": related_entities,
        }

    # ==========================================================================
    # 2. Executive Telemetry Analytics
    # ==========================================================================

    @cached_read(1, http_route="get_telemetry_analytics", clock=lambda s: datetime.now(get_local_tz(s.settings.tz)).date())
    async def get_telemetry_analytics(self) -> TelemetryAnalyticsResponse:
        await self.backfill_entities_if_needed()
        tz = get_local_tz(self.settings.tz)
        today_local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        start_30d = today_local - timedelta(days=29)
        # Local midnight boundaries preserve 23/25-hour days and use the UTC range index.
        days = [start_30d + timedelta(days=i) for i in range(31)]
        bounds = [d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for d in days]

        async with self.db.connect() as conn:
            # Compute the scalar totals and all bounded lists in the same snapshot.
            # Separate range counts preserve local midnight and DST boundaries.
            rows = await conn.execute_fetchall("""
                WITH days AS (
                    SELECT key AS day, value AS start, LEAD(value) OVER (ORDER BY key) AS stop
                    FROM json_each(?)
                ), totals AS (
                    SELECT (SELECT COUNT(*) FROM items) AS total_all,
                           (SELECT COUNT(*) FROM entity_stats WHERE item_count > 0) AS ent_cnt,
                           (SELECT COUNT(*) FROM dossiers) AS dossier_cnt,
                           (SELECT COUNT(*) FROM radar_feeds WHERE is_enabled=1) AS radar_cnt,
                           (SELECT COUNT(*) FROM auto_rules WHERE is_enabled=1) AS rule_cnt,
                           (SELECT json_group_array(json_array(category, cnt)) FROM (
                               SELECT category, cnt FROM facet_category_counts ORDER BY cnt DESC, category LIMIT 12
                           )) AS cats,
                           (SELECT json_group_array(json_array(entity_name, item_count)) FROM (
                               SELECT entity_name, item_count FROM entity_stats WHERE item_count > 0
                               ORDER BY item_count DESC, entity_name LIMIT 16
                           )) AS entities,
                           (SELECT json_group_array(json_array(day,
                               (SELECT COUNT(*) FROM items WHERE created_at >= start AND created_at < stop),
                               (SELECT COUNT(*) FROM items WHERE created_at >= start AND created_at < stop
                                    AND quality_level='high')
                           )) FROM days WHERE stop IS NOT NULL) AS activity
                )
                SELECT totals.*, p.*, high_c + normal_c + low_c + caution_c AS audited
                FROM totals LEFT JOIN platform_counts p ON TRUE ORDER BY total DESC, st ASC
            """, (json.dumps(bounds),))
            totals = rows[0]
            plat_rows = rows if totals["st"] is not None else []
            total_all = totals["total_all"]
            ent_cnt = totals["ent_cnt"]
            dossier_cnt = totals["dossier_cnt"]
            radar_cnt = totals["radar_cnt"]
            rule_cnt = totals["rule_cnt"]
            top_categories = [FacetEntry(name=k, count=n) for k, n in json.loads(totals["cats"])]
            top_entities = [FacetEntry(name=k, count=n) for k, n in json.loads(totals["entities"])]
            act_rows = sorted(json.loads(totals["activity"]))

        total_active = 0
        total_score = 0
        scored_cnt = 0
        audited_cnt = 0
        high_cnt = 0
        quarantine_cnt = 0
        leaderboard: list[PlatformTelemetryStat] = []
        for r in plat_rows:
            tot = int(r["total"] or 0)
            aud = int(r["audited"] or 0)
            hi = int(r["high_c"] or 0)
            no = int(r["normal_c"] or 0)
            lo = int(r["low_c"] or 0)
            ca = int(r["caution_c"] or 0)
            s_sum = int(r["score_sum"] or 0)
            s_n = int(r["score_n"] or 0)
            total_active += tot
            audited_cnt += aud
            high_cnt += hi
            quarantine_cnt += lo + ca
            total_score += s_sum
            scored_cnt += s_n
            leaderboard.append(
                PlatformTelemetryStat(
                    source_type=r["st"],
                    total_items=tot,
                    audited_items=aud,
                    high_count=hi,
                    normal_count=no,
                    low_count=lo,
                    caution_count=ca,
                    avg_signal_score=round(s_sum / s_n, 2) if s_n else 0.0,
                    high_ratio=round((hi / aud) * 100.0, 1) if aud else 0.0,
                    quarantine_ratio=round(((lo + ca) / aud) * 100.0, 1) if aud else 0.0,
                )
            )

        activity_30d = [
            DailyActivityPoint(date=days[day].date().isoformat(), count=n, high_count=hi)
            for day, n, hi in act_rows
        ]
        snr = round(((audited_cnt - quarantine_cnt) / audited_cnt) * 100.0, 1) if audited_cnt else 100.0
        avg_signal = round(total_score / scored_cnt, 2) if scored_cnt else 0.0

        res = TelemetryAnalyticsResponse(
            total_active_items=total_active,
            total_all_items=total_all,
            audited_items=audited_cnt,
            avg_signal_score=avg_signal,
            signal_to_noise_ratio=snr,
            high_signal_count=high_cnt,
            quarantine_count=quarantine_cnt,
            entity_count=ent_cnt,
            dossier_count=dossier_cnt,
            radar_feed_count=radar_cnt,
            active_rule_count=rule_cnt,
            platform_leaderboard=leaderboard,
            activity_30d=activity_30d,
            top_categories=top_categories,
            top_entities=top_entities,
        )
        return res

    # ==========================================================================
    # 3. Cross-Source Synthesis Decision Dossiers & Contradiction Radar
    # ==========================================================================

    async def generate_dossier(self, req: DossierGenerateRequest) -> DossierDetail:
        topic = req.topic.strip()
        q_scope = None if req.include_quarantined else "trusted"

        # 1. Support explicit batch-selected item_ids OR gather via FTS/collection/tag
        selected_ids: list[str] = []
        if req.item_ids:
            selected_ids = list(dict.fromkeys(x.strip() for x in req.item_ids if x and x.strip()))[: req.max_items]
        else:
            listed = await self.item_service.list_items(
                page=1,
                page_size=req.max_items,
                source_type=req.source_type,
                tag=req.tag,
                is_archived=None if req.collection_id else False,
                collection_id=req.collection_id,
                quality_scope=q_scope,
                q=None if (req.collection_id and topic == "专题综合研报") else topic,
            )
            selected_ids = [it.id for it in listed.items]

        if len(selected_ids) < 2 and req.collection_id:
            # Pull all items in the scoped collection if topic keyword narrowed too tightly
            col_all = await self.item_service.list_items(
                page=1,
                page_size=req.max_items,
                source_type=req.source_type,
                is_archived=None,
                collection_id=req.collection_id,
                quality_scope=q_scope,
            )
            for it in col_all.items:
                if it.id not in selected_ids:
                    selected_ids.append(it.id)
                if len(selected_ids) >= req.max_items:
                    break

        if not selected_ids:
            # Fallback to semantic search across vault
            sem = await self.item_service.semantic_search(
                q=topic,
                source_type=req.source_type,
                is_archived=None if req.collection_id else False,
                collection_id=req.collection_id,
                quality_scope=q_scope,
                limit=req.max_items,
            )
            selected_ids = [h.item.id for h in sem.hits[: req.max_items]]

        if not selected_ids:
            raise ValueError("该主题下暂无匹配的情报条目，请更换关键词、放宽筛选条件或先收藏相关资料。")

        placeholders = ",".join("?" for _ in selected_ids)
        async with self.db.connect() as conn:
            cur = await conn.execute(f"SELECT * FROM items WHERE id IN ({placeholders})", selected_ids)
            row_map = {r["id"]: r for r in await cur.fetchall()}

        context_items: list[dict[str, Any]] = []
        cited_items: list[KbCitedItem] = []
        signal_scores: list[int] = []

        for iid in selected_ids[: req.max_items]:
            r = row_map.get(iid)
            if not r:
                continue
            summary_txt = r["summary_tldr"] or ""
            if r["summary_blocks_json"]:
                try:
                    sobj = SummaryOutput.model_validate_json(r["summary_blocks_json"])
                    summary_txt = summary_to_search_text(sobj)
                except Exception:
                    pass
            audit_obj = _parse_quality_audit(r["quality_audit_json"])
            sc = r["signal_score"]
            if sc is not None:
                signal_scores.append(int(sc))
            context_items.append(
                {
                    "id": r["id"],
                    "title": r["parsed_title"] or "未命名情报",
                    "source_type": r["source_type"],
                    "category": r["category"] or "未分类",
                    "signal_score": sc,
                    "quality_level": r["quality_level"],
                    "verdict_reason": audit_obj.verdict_reason if audit_obj else "",
                    "critical_counterpoints": audit_obj.critical_counterpoints if audit_obj else [],
                    "user_note": r["user_note"] or "",
                    "summary_text": summary_txt,
                    "raw_content": r["parsed_content"] or r["raw_text"] or "",
                    "created_at": r["created_at"],
                }
            )
            cited_items.append(
                KbCitedItem(
                    id=r["id"],
                    title=r["parsed_title"] or "未命名情报",
                    source_type=r["source_type"],
                    category=r["category"] or "未分类",
                )
            )

        raw_dossier = await _call_with_optional_kwargs(
            self.llm_service.generate_dossier,
            topic=topic,
            context_items=context_items,
            dossier_mode=req.dossier_mode,
            custom_criteria=req.custom_criteria,
        )
        content = _coerce_dossier_content(raw_dossier, max_citation=len(cited_items), fallback_topic=topic)
        avg_sig = round(sum(signal_scores) / len(signal_scores), 2) if signal_scores else None
        md_cache = render_dossier_markdown(content, topic, cited_items, avg_sig)

        did = new_id()
        now = utc_now_iso()
        source_ids = [c.id for c in cited_items]
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO dossiers (
                    id, title, topic, collection_id, source_item_ids_json, dossier_json,
                    markdown_cache, item_count, conflict_count, avg_signal_score, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did,
                    content.title,
                    topic,
                    req.collection_id,
                    json.dumps(source_ids),
                    content.model_dump_json(),
                    md_cache,
                    len(source_ids),
                    len(content.contradictions),
                    avg_sig,
                    now,
                    now,
                ),
            )
            await conn.commit()

        self.db.bump_version()
        self.event_bus.publish(
            "dossier_created",
            {"dossier_id": did, "title": content.title, "conflict_count": len(content.contradictions)},
        )

        return DossierDetail(
            id=did,
            title=content.title,
            topic=topic,
            collection_id=req.collection_id,
            item_count=len(source_ids),
            conflict_count=len(content.contradictions),
            avg_signal_score=avg_sig,
            confidence_score=content.confidence_score,
            executive_summary=content.executive_summary,
            cited_items=cited_items,
            content=content,
            markdown_cache=md_cache,
            created_at=now,
            updated_at=now,
        )

    @cached_read(8, http_route="list_dossiers")
    async def list_dossiers(self, limit: int = 30) -> list[DossierListItem]:
        limit = max(1, min(100, limit))
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT id, title, topic, collection_id, item_count, conflict_count, avg_signal_score,
                       COALESCE(CAST(json_extract(dossier_json, '$.confidence_score') AS INTEGER), 75) AS conf_score,
                       COALESCE(json_extract(dossier_json, '$.executive_summary'), '') AS exec_sum,
                       created_at, updated_at
                FROM dossiers
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return [
            DossierListItem(
                id=r["id"],
                title=r["title"],
                topic=r["topic"],
                collection_id=r["collection_id"],
                item_count=int(r["item_count"] or 0),
                conflict_count=int(r["conflict_count"] or 0),
                avg_signal_score=r["avg_signal_score"],
                confidence_score=int(r["conf_score"] or 75),
                executive_summary=str(r["exec_sum"] or ""),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    @cached_read(16, http_route="get_dossier")
    async def get_dossier(self, dossier_id: str) -> DossierDetail | None:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,))
            r = await cur.fetchone()
        if not r:
            return None
        source_ids = json.loads(r["source_item_ids_json"] or "[]")
        cited = await self.item_service._hydrate_cited_items(source_ids, preserve_deleted=True)
        try:
            content = DossierContent.model_validate_json(r["dossier_json"])
        except Exception:
            content = DossierContent(title=r["title"])
        return DossierDetail(
            id=r["id"],
            title=r["title"],
            topic=r["topic"],
            collection_id=r["collection_id"],
            item_count=int(r["item_count"] or len(cited)),
            conflict_count=int(r["conflict_count"] or len(content.contradictions)),
            avg_signal_score=r["avg_signal_score"],
            confidence_score=content.confidence_score,
            executive_summary=content.executive_summary,
            cited_items=cited,
            content=content,
            markdown_cache=r["markdown_cache"] or "",
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    async def delete_dossier(self, dossier_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute("DELETE FROM dossiers WHERE id = ?", (dossier_id,))
            await conn.commit()
            if cur.rowcount > 0:
                self.db.bump_version()
                return True
            return False

    async def export_dossier_html(self, dossier_id: str) -> str | None:
        detail = await self.get_dossier(dossier_id)
        if not detail:
            return None
        return render_dossier_html(detail)

    # ==========================================================================
    # 4. Smart Auto-Routing Rules Engine
    # ==========================================================================

    @staticmethod
    def _row_to_rule(r: Any) -> AutoRuleResponse:
        cond = AutoRuleConditions.model_validate_json(r["conditions_json"] or "{}")
        act = AutoRuleActions.model_validate_json(r["actions_json"] or "{}")
        return AutoRuleResponse(
            id=r["id"],
            name=r["name"],
            is_enabled=bool(r["is_enabled"]),
            priority=int(r["priority"] or 10),
            conditions=cond,
            actions=act,
            hit_count=int(r["hit_count"] or 0),
            last_hit_at=r["last_hit_at"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    @cached_read(4, http_route="list_rules")
    async def list_rules(self) -> list[AutoRuleResponse]:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM auto_rules ORDER BY priority ASC, created_at DESC")
            rows = await cur.fetchall()
        return [self._row_to_rule(r) for r in rows]

    async def create_rule(self, req: AutoRuleCreateRequest) -> AutoRuleResponse:
        rid = new_id()
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO auto_rules (id, name, is_enabled, priority, conditions_json, actions_json, hit_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    rid,
                    req.name.strip(),
                    1 if req.is_enabled else 0,
                    req.priority,
                    req.conditions.model_dump_json(),
                    req.actions.model_dump_json(),
                    now,
                    now,
                ),
            )
            await conn.commit()
            self._invalidate_rules_cache()
            self.db.bump_version()
            cur = await conn.execute("SELECT * FROM auto_rules WHERE id = ?", (rid,))
            row = await cur.fetchone()
        return self._row_to_rule(row)

    async def update_rule(self, rule_id: str, req: AutoRuleUpdateRequest) -> AutoRuleResponse | None:
        updates: list[str] = []
        params: list[Any] = []
        if req.name is not None:
            updates.append("name = ?")
            params.append(req.name.strip())
        if req.is_enabled is not None:
            updates.append("is_enabled = ?")
            params.append(1 if req.is_enabled else 0)
        if req.priority is not None:
            updates.append("priority = ?")
            params.append(req.priority)
        if req.conditions is not None:
            updates.append("conditions_json = ?")
            params.append(req.conditions.model_dump_json())
        if req.actions is not None:
            updates.append("actions_json = ?")
            params.append(req.actions.model_dump_json())
        if updates:
            updates.append("updated_at = ?")
            params.append(utc_now_iso())
            params.append(rule_id)
            async with self.db.connect() as conn:
                cur = await conn.execute(f"UPDATE auto_rules SET {', '.join(updates)} WHERE id = ?", params)
                await conn.commit()
                if cur.rowcount == 0:
                    return None
            self._invalidate_rules_cache()
            self.db.bump_version()
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM auto_rules WHERE id = ?", (rule_id,))
            row = await cur.fetchone()
        return self._row_to_rule(row) if row else None

    async def delete_rule(self, rule_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute("DELETE FROM auto_rules WHERE id = ?", (rule_id,))
            await conn.commit()
            if cur.rowcount > 0:
                self._invalidate_rules_cache()
                self.db.bump_version()
                return True
            return False

    async def evaluate_item_rules(
        self,
        item_id: str,
        *,
        sync_entities: bool = True,
    ) -> list[str]:
        """Run all enabled Auto-Routing rules against a completed item (off-lock FTS + async WeCom alert)."""
        if self._enabled_rules_cache is None:
            self._enabled_rules_cache = [r for r in await self.list_rules() if r.is_enabled]
        rules = self._enabled_rules_cache
        if not rules:
            return []

        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT rowid, id, source_type, category, parsed_title, summary_tldr, user_note,
                       tags_json, quality_level, signal_score, is_starred, is_archived,
                       raw_text, summary_blocks_json
                FROM items WHERE id = ?
                """,
                (item_id,),
            )
            item = await cur.fetchone()
        if not item:
            return []

        existing_tags: list[str] = json.loads(item["tags_json"] or "[]")
        haystack = " ".join(
            [
                item["parsed_title"] or "",
                item["summary_tldr"] or "",
                item["user_note"] or "",
                item["category"] or "",
                " ".join(existing_tags),
            ]
        ).lower()

        candidates: list[AutoRuleResponse] = []
        tags_to_add: list[str] = []
        new_starred: bool | None = None
        new_archived: bool | None = None
        collections_to_add: list[str] = []
        wecom_alerts: list[str] = []
        now = utc_now_iso()

        for rule in rules:
            c = rule.conditions
            if c.source_types and (item["source_type"] or "") not in c.source_types:
                continue
            if c.categories and (item["category"] or "") not in c.categories:
                continue
            if c.quality_levels and (item["quality_level"] or "") not in c.quality_levels:
                continue
            if c.min_signal_score is not None:
                sc = item["signal_score"]
                if sc is None or int(sc) < c.min_signal_score:
                    continue
            if c.keywords:
                kws = [k.strip().lower() for k in c.keywords if k.strip()]
                if kws and not any(k in haystack for k in kws):
                    continue

            candidates.append(rule)
            a = rule.actions
            if a.add_collection_id:
                collections_to_add.append(a.add_collection_id.strip())
            for t in a.add_tags:
                ts = t.strip().lstrip("#")[:32]
                if ts and ts not in existing_tags and ts not in tags_to_add:
                    tags_to_add.append(ts)
            if a.set_starred is not None:
                new_starred = a.set_starred
            if a.set_archived is not None:
                new_archived = a.set_archived
            if a.push_wecom:
                wecom_alerts.append(rule.name)

        if not candidates:
            return []

        merged_tags = [*existing_tags, *tags_to_add][:16] if tags_to_add else existing_tags
        fts_segments: tuple[str, str, str] | None = None
        if tags_to_add:
            summary_text = _item_search_text(item, item["user_note"])
            fts_segments = await self.db.prepare_fts_segments(
                item["parsed_title"] or "",
                summary_text,
                " ".join([item["category"] or "", *merged_tags]),
            )

        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            # Cached rules may still refer to a collection deleted since evaluation began.
            valid_cids = set()
            if collections_to_add:
                rows = await conn.execute_fetchall(
                    "SELECT id FROM collections WHERE id IN (SELECT value FROM json_each(?))",
                    (json.dumps(collections_to_add),),
                )
                valid_cids = {row["id"] for row in rows}
            matched = [
                rule for rule in candidates
                if (rule.actions.add_collection_id or "").strip() in valid_cids
                or rule.actions.has_non_collection_action()
            ]
            if not matched:
                await conn.rollback()
                return []
            matched_names = [rule.name for rule in matched]
            await conn.executemany(
                "UPDATE auto_rules SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                [(now, rule.id) for rule in matched],
            )

            set_parts: list[str] = []
            set_params: list[Any] = []
            if tags_to_add:
                set_parts.append("tags_json = ?")
                set_params.append(json.dumps(merged_tags, ensure_ascii=False))
            if new_starred is not None:
                set_parts.append("is_starred = ?")
                set_params.append(1 if new_starred else 0)
            if new_archived is not None:
                set_parts.append("is_archived = ?")
                set_params.append(1 if new_archived else 0)
            if set_parts:
                set_parts.append("updated_at = ?")
                set_params.append(now)
                set_params.append(item_id)
                await conn.execute(f"UPDATE items SET {', '.join(set_parts)} WHERE id = ?", set_params)

            if valid_cids:
                await conn.executemany(
                    "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) "
                    "VALUES (?, ?, ?)",
                    [(cid, item_id, now) for cid in valid_cids],
                )
                await conn.executemany(
                    "UPDATE collections SET updated_at = ? WHERE id = ?",
                    [(now, cid) for cid in valid_cids],
                )

            if fts_segments is not None:
                await self.db.write_item_fts(
                    conn,
                    item_id=item_id,
                    title_seg=fts_segments[0],
                    summary_seg=fts_segments[1],
                    tags_seg=fts_segments[2],
                    item_rowid=int(item["rowid"]),
                )
            await conn.commit()
            self.db.bump_version()

        if tags_to_add and sync_entities:
            await self.sync_item_entities(item_id)

        if wecom_alerts and self.wecom_connector is not None and self.wecom_connector.is_enabled():
            title = item["parsed_title"] or "高信号情报提醒"
            tldr = (item["summary_tldr"] or "点击查看详情")[:120]
            rule_label = wecom_alerts[0]

            async def _dispatch_wecom_alert() -> None:
                try:
                    await self.wecom_connector.send_textcard(
                        title=f"⚡ 规则命中：{rule_label}",
                        description=(
                            f'<div class="highlight">{html.escape(title)}</div>'
                            f'<div class="normal">{html.escape(tldr)}</div>'
                        ),
                        url=self.settings.card_link(),
                        btntxt="打开情报箱",
                    )
                except Exception as exc:
                    logger.debug("Auto-rule WeCom alert skipped for %s: %s", item_id, exc)

            task = asyncio.create_task(_dispatch_wecom_alert())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        self.event_bus.publish("rule_triggered", {"item_id": item_id, "rules": matched_names})
        return matched_names
