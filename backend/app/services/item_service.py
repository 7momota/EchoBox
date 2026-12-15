from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import re
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from app.core.config import Settings
from app.core.db import (
    Database,
    build_fts_match_query,
    build_fts_or_query_from_terms,
    build_fts_relaxed_query,
    extract_search_terms,
)
from app.core.events import EventBus
from app.core.tz import get_local_tz
from app.core.url_norm import normalize_url
from app.models.domain import ImageAttachment, IngestPayload, ItemStatus, new_id, utc_now_iso
from app.models.schemas import (
    AuditBackfillResponse,
    BatchItemsRequest,
    BatchItemsResponse,
    FacetEntry,
    IngestResponse,
    ItemChatMessage,
    ItemChatResponse,
    ItemDetail,
    ItemFacetsResponse,
    ItemListItem,
    ItemListResponse,
    ItemUpdateRequest,
    KbChatMessage,
    KbChatResponse,
    KbCitedItem,
    PollEventItem,
    PollEventsResponse,
    QualityAuditOutput,
    ReviewResponse,
    SemanticSearchHit,
    SemanticSearchResponse,
    SummaryOutput,
    TodoResponse,
)
from app.parsers.media_utils import load_gallery_attachments
from app.parsers.registry import ParserRegistry, extract_first_url
from app.parsers.snapshot_utils import load_offline_snapshot_sync
from app.services.llm_service import LLMService, summary_to_search_text
from app.services.queue_worker import QueueWorker

logger = logging.getLogger(__name__)

_VISUAL_QUERY_HINTS = (
    "图", "画面", "截图", "界面", "表格", "ppt", "配图", "照片", "看板", "面板", "图标", "左上", "右下", "字", "颜色", "长什么样",
)
_IMAGE_MIME_BY_EXT: dict[str, str] = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _stage_uploaded_bytes_sync(media_root: Path, item_id: str, raw_bytes: bytes, filename: str | None) -> str:
    now = datetime.now(timezone.utc)
    ext = re.sub(r"[^a-z0-9.]", "", Path(filename or "upload.bin").suffix.lower())[:12]
    if not ext or not ext.startswith(".") or ext == ".":
        ext = ".bin"
    rel = f"{now.year:04d}/{now.month:02d}/{item_id}_raw{ext}"
    out = media_root / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(raw_bytes)
    return rel


def _item_search_text(row: Any, user_note: str | None) -> str:
    text = row["summary_tldr"] or row["raw_text"] or ""
    if row["summary_blocks_json"]:
        try:
            summary = SummaryOutput.model_validate_json(row["summary_blocks_json"])
            text = summary_to_search_text(summary)
        except ValueError:
            pass
    return f"{text}\n{user_note}".strip() if user_note else text


def _item_tags(raw: str | None) -> list[str]:
    # A malformed legacy value should not prevent opening the whole feed or detail.
    try:
        tags = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []


def _parse_quality_audit(raw_json: str | None) -> QualityAuditOutput | None:
    if not raw_json:
        return None
    try:
        return QualityAuditOutput.model_validate_json(raw_json)
    except Exception:
        return None


def _apply_quality_scope_filter(where: list[str], params: list[Any], quality_scope: str | None) -> None:
    scope = (quality_scope or "").strip().lower()
    if not scope or scope == "all":
        return
    if scope == "trusted":
        where.append("(i.quality_level IS NULL OR i.quality_level NOT IN ('low', 'caution'))")
    elif scope == "quarantine":
        where.append("i.quality_level IN ('low', 'caution')")
    elif scope in ("high", "normal", "low", "caution"):
        where.append("i.quality_level = ?")
        params.append(scope)


_LIST_ITEM_COLS = """
    i.id, i.connector, i.source_type, i.status, i.degraded_reason, i.error_message,
    i.raw_url, i.canonical_url, i.user_note, i.thumb_path, i.parsed_title,
    i.summary_tldr, i.category, i.tags_json, i.is_read, i.is_starred, i.is_archived,
    i.remind_at, i.last_reviewed_at, i.review_count, i.has_snapshot,
    i.quality_level, i.signal_score, i.quality_audit_json, i.quality_override,
    i.created_at, i.updated_at
""".strip()

_BM25_WEIGHTED = "bm25(items_fts, 0.0, 5.0, 1.5, 3.0)"


def _parse_audit_summary_fast(raw_json: str | None) -> tuple[str | None, list[str]]:
    """Extract only verdict_reason & red_flags via lightweight json.loads (skips full Pydantic validation per card)."""
    if not raw_json:
        return None, []
    try:
        obj = json.loads(raw_json)
        if not isinstance(obj, dict):
            return None, []
        vr = obj.get("verdict_reason")
        rf = obj.get("red_flags")
        flags = [str(x) for x in rf[:6]] if isinstance(rf, list) else []
        return (str(vr) if vr else None), flags
    except Exception:
        return None, []


def _row_to_list_item(row: Any) -> ItemListItem:
    keys = row.keys() if hasattr(row, "keys") else ()
    has_snap = bool(row["has_snapshot"]) if "has_snapshot" in keys else False
    if not has_snap and "parsed_meta_json" in keys and row["parsed_meta_json"]:
        try:
            meta_obj = json.loads(row["parsed_meta_json"])
            has_snap = bool(isinstance(meta_obj, dict) and meta_obj.get("snapshot_path"))
        except Exception:
            has_snap = False
    verdict_reason, red_flags = _parse_audit_summary_fast(
        row["quality_audit_json"] if "quality_audit_json" in keys else None
    )
    return ItemListItem(
        id=row["id"],
        connector=row["connector"],
        source_type=row["source_type"],
        status=row["status"],
        degraded_reason=row["degraded_reason"],
        error_message=row["error_message"],
        raw_url=row["raw_url"],
        canonical_url=row["canonical_url"] if "canonical_url" in keys else None,
        user_note=row["user_note"],
        thumb_path=row["thumb_path"],
        parsed_title=row["parsed_title"],
        summary_tldr=row["summary_tldr"],
        category=row["category"] or "未分类",
        tags=_item_tags(row["tags_json"]),
        is_read=bool(row["is_read"]),
        is_starred=bool(row["is_starred"]),
        is_archived=bool(row["is_archived"]),
        remind_at=row["remind_at"] if "remind_at" in keys else None,
        last_reviewed_at=row["last_reviewed_at"] if "last_reviewed_at" in keys else None,
        review_count=int(row["review_count"] or 0) if "review_count" in keys else 0,
        has_snapshot=has_snap,
        quality_level=row["quality_level"] if "quality_level" in keys else None,
        signal_score=row["signal_score"] if "signal_score" in keys else None,
        verdict_reason=verdict_reason,
        red_flags=red_flags,
        quality_override=bool(row["quality_override"]) if "quality_override" in keys else False,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class ItemService:
    """Handles item ingestion, querying, weighted FTS5/RRF search, updates, retries, and export."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        parser_registry: ParserRegistry,
        queue_worker: QueueWorker,
        llm_service: LLMService | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.parser_registry = parser_registry
        self.queue_worker = queue_worker
        self.llm_service = llm_service or queue_worker.llm_service
        self.event_bus = event_bus or getattr(queue_worker, "event_bus", None)
        self._facets_cache: tuple[int, ItemFacetsResponse] | None = None
        self._inbox_total: tuple[int, int] | None = None
        self._search_pages: OrderedDict[tuple, bytes] = OrderedDict()
        self._entity_sync_hook: Any = None

    def set_entity_sync_hook(self, hook: Any) -> None:
        self._entity_sync_hook = hook

    async def _merge_duplicate(self, conn: aiosqlite.Connection, payload: IngestPayload, canonical_url: str,
                               ext_msg_id: str | None) -> IngestResponse | None:
        """Called with the writer reservation held; concurrent note appends cannot be lost."""
        dup_cur = await conn.execute(
            """
            SELECT id, status, source_type, parsed_title, user_note, created_at,
                   summary_tldr, summary_blocks_json, raw_text, category, tags_json
            FROM items
            WHERE canonical_url = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (canonical_url,),
        )
        dup_row = await dup_cur.fetchone()
        if dup_row:
            note_appended = False
            incoming_note = (payload.user_note or "").strip()
            now_dup = utc_now_iso()
            if payload.append_note_on_duplicate and incoming_note:
                prev_note = (dup_row["user_note"] or "").strip()
                merged_note = f"{prev_note}\n---\n{incoming_note}" if prev_note else incoming_note
                await conn.execute(
                    "UPDATE items SET user_note = ?, updated_at = ? WHERE id = ?",
                    (merged_note, now_dup, dup_row["id"]),
                )
                tags_list = _item_tags(dup_row["tags_json"])
                await self.db.sync_item_fts(
                    conn,
                    item_id=dup_row["id"],
                    title=dup_row["parsed_title"] or "",
                    summary_text=_item_search_text(dup_row, merged_note),
                    tags_text=" ".join([dup_row["category"] or "", *tags_list]),
                )
                note_appended = True
            if payload.collection_id:
                c_ok = await conn.execute(
                    "SELECT 1 FROM collections WHERE id = ?", (payload.collection_id.strip(),)
                )
                if await c_ok.fetchone():
                    await conn.execute(
                        "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                        (payload.collection_id.strip(), dup_row["id"], now_dup),
                    )
                    await conn.execute("UPDATE collections SET updated_at=? WHERE id=?",
                                       (now_dup, payload.collection_id.strip()))
            if ext_msg_id:
                await conn.execute(
                    "INSERT INTO ingest_receipts(external_msg_id,item_id) VALUES(?,?)",
                    (ext_msg_id, dup_row["id"]),
                )
            if note_appended or payload.collection_id or ext_msg_id:
                await conn.commit()
                self.db.bump_version()
            return IngestResponse(
                item_id=dup_row["id"],
                status=dup_row["status"],
                source_type=dup_row["source_type"],
                deduplicated=True,
                existing_title=dup_row["parsed_title"],
                existing_created_at=dup_row["created_at"],
                note_appended=note_appended,
            )
        return None

    async def ingest(self, payload: IngestPayload, *, priority: int = 0) -> IngestResponse:
        ext_msg_id = (payload.external_msg_id or "").strip() or None
        effective_url = payload.raw_url or extract_first_url(payload.raw_text)
        canonical_url = normalize_url(effective_url) if effective_url else None
        source_type = self.parser_registry.detect_source_type(
            url=effective_url,
            raw_text=payload.raw_text,
            explicit_source_type=payload.source_type,
        )

        dedup = bool(canonical_url and not payload.force_duplicate and not payload.media_bytes)

        # If user sent mixed text like "【B站视频】 https://b23.tv/xxx 晚上看", keep text intact
        item_id = new_id()
        now = utc_now_iso()
        initial_title = (
            (payload.extra_meta or {}).get("card_title")
            or (payload.user_note[:36] if payload.user_note else None)
            or (payload.raw_text.splitlines()[0][:36] if payload.raw_text else None)
            or effective_url
            or "处理中..."
        )

        # Persist uploaded bytes to disk BEFORE returning 202 so a crash/restart never loses the file
        staged_rel: str | None = None
        if payload.media_bytes:
            staged_rel = await asyncio.to_thread(
                _stage_uploaded_bytes_sync,
                self.settings.media_path,
                item_id,
                payload.media_bytes,
                payload.media_filename or (payload.extra_meta or {}).get("filename"),
            )

        try:
            # Pre-tokenize FTS fields off-thread BEFORE opening the SQLite write transaction
            title_seg, summary_seg, tags_seg = await self.db.prepare_fts_segments(
                initial_title, "\n".join(filter(None, (payload.raw_text, payload.user_note))), source_type
            )
            async with self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                if ext_msg_id:
                    cur = await conn.execute(
                        """SELECT id,status,source_type FROM items WHERE external_msg_id=?
                           UNION ALL SELECT i.id,i.status,i.source_type FROM ingest_receipts r
                           JOIN items i ON i.id=r.item_id WHERE r.external_msg_id=? LIMIT 1""",
                        (ext_msg_id, ext_msg_id),
                    )
                    existing = await cur.fetchone()
                    if existing:
                        await conn.rollback()
                        if staged_rel:
                            try:
                                (self.settings.media_path / staged_rel).unlink(missing_ok=True)
                            except OSError:
                                logger.warning("Unable to remove duplicate upload for %s", item_id)
                        return IngestResponse(item_id=existing["id"], status=existing["status"],
                                              source_type=existing["source_type"], deduplicated=True)
                if dedup and canonical_url:
                    duplicate = await self._merge_duplicate(conn, payload, canonical_url, ext_msg_id)
                    if duplicate is not None:
                        return duplicate
                ins_cur = await conn.execute(
                    """
                    INSERT INTO items (
                        id, connector, source_type, status, raw_url, canonical_url, raw_text, user_note,
                        media_path, parsed_title, parsed_meta_json, external_msg_id, created_at, updated_at, dedup_primary
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        payload.connector,
                        source_type,
                        ItemStatus.PENDING,
                        effective_url,
                        canonical_url,
                        payload.raw_text,
                        payload.user_note,
                        staged_rel,
                        initial_title,
                        json.dumps(payload.extra_meta or {}, ensure_ascii=False),
                        ext_msg_id,
                        now,
                        now,
                        int(dedup),
                    ),
                )
                if payload.collection_id:
                    cid_clean = payload.collection_id.strip()
                    c_ok = await conn.execute("SELECT 1 FROM collections WHERE id = ?", (cid_clean,))
                    if await c_ok.fetchone():
                        await conn.execute(
                            "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                            (cid_clean, item_id, now),
                        )
                        await conn.execute("UPDATE collections SET updated_at = ? WHERE id = ?", (now, cid_clean))
                await self.db.write_item_fts(
                    conn,
                    item_id=item_id,
                    title_seg=title_seg,
                    summary_seg=summary_seg,
                    tags_seg=tags_seg,
                    item_rowid=ins_cur.lastrowid,
                )
                await conn.commit()
            self.db.bump_version()
        except Exception:
            if staged_rel:
                try:
                    (self.settings.media_path / staged_rel).unlink(missing_ok=True)
                except OSError:
                    logger.warning("Unable to clean up staged upload for %s", item_id)
            raise

        await self.queue_worker.enqueue(
            item_id=item_id,
            reparse=True,
            media_bytes=None if staged_rel else payload.media_bytes,
            priority=priority,
        )
        if self.event_bus is not None:
            self.event_bus.publish(
                "item_created",
                {"item_id": item_id, "source_type": source_type, "title": initial_title},
            )
        return IngestResponse(item_id=item_id, status=ItemStatus.PENDING, source_type=source_type)

    async def list_items(
        self,
        page: int = 1,
        page_size: int = 20,
        source_type: str | None = None,
        category: str | None = None,
        tag: str | None = None,
        status: str | None = None,
        is_archived: bool | None = False,
        is_starred: bool | None = None,
        collection_id: str | None = None,
        quality_scope: str | None = None,
        q: str | None = None,
        is_read: bool | None = None,
    ) -> ItemListResponse:
        page = max(1, page)
        page_size = max(1, min(100, page_size))
        offset = (page - 1) * page_size

        where: list[str] = []
        params: list[Any] = []

        if source_type and source_type != "all":
            where.append("i.source_type = ?")
            params.append(source_type)
        if category:
            where.append("i.category = ?")
            params.append(category)
        clean_tag = (tag or "").strip()
        if is_read is not None:
            where.append("i.is_read = ?")
            params.append(int(is_read))
        if status:
            where.append("i.status = ?")
            params.append(status)
        if is_archived is not None:
            where.append("i.is_archived = ?")
            params.append(1 if is_archived else 0)
        if is_starred is not None:
            where.append("i.is_starred = ?")
            params.append(1 if is_starred else 0)
        query = (q or "").strip()
        from_join = "FROM items i"
        _apply_quality_scope_filter(where, params, quality_scope)
        # The tag index covers the entire count when no additional item filters apply.
        tag_count_only = clean_tag and not collection_id and is_archived is not None and len(where) == 1
        order_by = "i.created_at DESC, i.id DESC"
        if clean_tag:
            if query:
                where.append("i.id IN (SELECT item_id FROM item_tags WHERE tag = ?)")
                params.append(clean_tag)
            else:
                from_join = "FROM item_tags t CROSS JOIN items i ON i.id = t.item_id"
                where.append("t.tag = ?")
                params.append(clean_tag)
                if is_archived is not None:
                    where.append("t.is_archived = ?")
                    params.append(int(is_archived))
                    order_by = "t.created_at DESC, t.item_id DESC"
        if collection_id:
            from_join += " INNER JOIN collection_items ci ON ci.item_id = i.id"
            where.append("ci.collection_id = ?")
            params.append(collection_id)

        async with self.db.connect() as conn:
            if query:
                # Only cache text searches. Membership changes have an independent
                # lifecycle, so collection-scoped queries always go to SQLite.
                cache_key = None
                if not collection_id and len(query) <= 256 and all(len(str(x)) <= 256 for x in params):
                    cur = await conn.execute("SELECT revision FROM feed_state WHERE id = 1")
                    revision = (await cur.fetchone())[0]
                    cache_key = (revision, query, tuple(where), tuple(params), page, page_size)
                    cached = self._search_pages.get(cache_key)
                    if cached is not None:
                        self._search_pages.move_to_end(cache_key)
                        return ItemListResponse.model_validate_json(cached)
                result = await self._search_page(conn, from_join, where, params, query, page, page_size)
                if cache_key is not None:
                    encoded = result.model_dump_json().encode()
                    if len(encoded) <= 192 * 1024:
                        self._search_pages[cache_key] = encoded
                        if len(self._search_pages) > 32:
                            self._search_pages.popitem(last=False)
                return result

            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            # Further pages of the same inbox do not need to recount the whole index.
            if where == ["i.is_archived = ?"] and params == [0]:
                cur = await conn.execute("SELECT revision FROM feed_state WHERE id = 1")
                revision = (await cur.fetchone())[0]
                if self._inbox_total and self._inbox_total[0] == revision:
                    total = self._inbox_total[1]
                else:
                    count_cur = await conn.execute("SELECT COUNT(*) FROM items WHERE is_archived = 0")
                    total = (await count_cur.fetchone())[0]
                    self._inbox_total = (revision, total)
            elif tag_count_only:
                count_cur = await conn.execute(
                    "SELECT COUNT(*) FROM item_tags WHERE tag = ? AND is_archived = ?",
                    (clean_tag, int(is_archived)),
                )
                total = (await count_cur.fetchone())[0]
            else:
                count_cur = await conn.execute(f"SELECT COUNT(*) {from_join} {where_sql}", params)
                total = (await count_cur.fetchone())[0]
            rows_cur = await conn.execute(
                f"""
                SELECT {_LIST_ITEM_COLS}
                {from_join}
                {where_sql}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            )
            rows = await rows_cur.fetchall()

        return ItemListResponse(
            items=[_row_to_list_item(r) for r in rows], total=total, page=page, page_size=page_size
        )

    async def _search_page(
        self, conn: aiosqlite.Connection, from_join: str, where: list[str], params: list[Any],
        q: str, page: int, page_size: int,
    ) -> ItemListResponse:
        offset = (page - 1) * page_size
        # Database.init repairs rowids. Joining by rowid lets FTS5 skip reading
        # large stored text columns (including UNINDEXED item_id) for each hit.
        search_terms = extract_search_terms(q)
        fts_query = build_fts_match_query(q)
        if fts_query:
            where_fts = list(where) + ["items_fts MATCH ?"]
            params_fts = list(params) + [fts_query]
            where_sql = " AND ".join(where_fts)

            count_cur = await conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                {from_join}
                INNER JOIN items_fts ON items_fts.rowid = i.rowid
                WHERE {where_sql}
                """,
                params_fts,
            )
            total = (await count_cur.fetchone())["cnt"]

            if total >= 5 or len(search_terms) <= 1:
                if total > 0:
                    rows_cur = await conn.execute(
                        f"""
                        WITH ranked AS (
                            SELECT i.rowid AS rid, {_BM25_WEIGHTED} AS score
                            {from_join}
                            INNER JOIN items_fts ON items_fts.rowid = i.rowid
                            WHERE {where_sql}
                            ORDER BY score, i.created_at DESC, i.id DESC
                            LIMIT ? OFFSET ?
                        )
                        SELECT {_LIST_ITEM_COLS}
                        FROM ranked JOIN items i ON i.rowid = ranked.rid
                        ORDER BY ranked.score, i.created_at DESC, i.id DESC
                        """,
                        [*params_fts, page_size, offset],
                    )
                    rows = await rows_cur.fetchall()
                    return ItemListResponse(
                        items=[_row_to_list_item(r) for r in rows],
                        total=total,
                        page=page,
                        page_size=page_size,
                    )
            else:
                strict_rows: list[Any] = []
                if total > 0:
                    strict_cur = await conn.execute(
                        f"""
                        SELECT i.id, i.signal_score, i.created_at
                        {from_join}
                        INNER JOIN items_fts ON items_fts.rowid = i.rowid
                        WHERE {where_sql}
                        ORDER BY {_BM25_WEIGHTED}, i.created_at DESC, i.id DESC
                        LIMIT 100
                        """,
                        params_fts,
                    )
                    strict_rows = list(await strict_cur.fetchall())

                params_or = list(params) + [build_fts_relaxed_query(q)]
                or_cur = await conn.execute(
                    f"""
                    SELECT i.id, i.signal_score, i.created_at
                    {from_join}
                    INNER JOIN items_fts ON items_fts.rowid = i.rowid
                    WHERE {where_sql}
                    ORDER BY {_BM25_WEIGHTED}, i.created_at DESC, i.id DESC
                    LIMIT 200
                    """,
                    params_or,
                )
                or_rows = list(await or_cur.fetchall())

                rrf_scores: dict[str, float] = {}
                meta_by_id: dict[str, tuple[int | None, str]] = {}
                for rank, r in enumerate(strict_rows):
                    iid = r["id"]
                    meta_by_id[iid] = (r["signal_score"], r["created_at"] or "")
                    rrf_scores[iid] = rrf_scores.get(iid, 0.0) + 1.5 / (30.0 + rank + 1)
                for rank, r in enumerate(or_rows):
                    iid = r["id"]
                    meta_by_id.setdefault(iid, (r["signal_score"], r["created_at"] or ""))
                    rrf_scores[iid] = rrf_scores.get(iid, 0.0) + 1.0 / (45.0 + rank + 1)
                for iid, (sig, _) in meta_by_id.items():
                    if sig is not None and sig >= 4:
                        rrf_scores[iid] += 0.004

                ranked_ids = [
                    iid
                    for iid, _ in sorted(
                        rrf_scores.items(),
                        key=lambda kv: (kv[1], meta_by_id[kv[0]][1]),
                        reverse=True,
                    )
                ]
                if ranked_ids:
                    sliced_ids = ranked_ids[offset : offset + page_size]
                    if not sliced_ids:
                        return ItemListResponse(items=[], total=len(ranked_ids), page=page, page_size=page_size)
                    ph = ",".join("?" for _ in sliced_ids)
                    hyd_cur = await conn.execute(
                        f"SELECT {_LIST_ITEM_COLS} FROM items i WHERE i.id IN ({ph})",
                        sliced_ids,
                    )
                    hyd_map = {r["id"]: r for r in await hyd_cur.fetchall()}
                    return ItemListResponse(
                        items=[_row_to_list_item(hyd_map[iid]) for iid in sliced_ids if iid in hyd_map],
                        total=len(ranked_ids),
                        page=page,
                        page_size=page_size,
                    )

        # Single-pass window-function LIKE fallback (evaluates each LIKE term once per row)
        like_terms = search_terms[:6] or [q.strip()]
        per_term_clauses: list[str] = []
        like_params: list[str] = []
        columns = ("parsed_title", "summary_tldr", "raw_text", "user_note",
                   "tags_json", "summary_blocks_json", "parsed_content")
        for term in like_terms:
            escaped = _escape_like(term)
            operator = "LIKE ? ESCAPE '\\'" if escaped != term else "LIKE ?"
            clause = " OR ".join(f"i.{column} {operator}" for column in columns)
            per_term_clauses.append(f"({clause})")
            like_params.extend([f"%{escaped}%"] * len(columns))

        score_cols = ", ".join(f"(CASE WHEN {c} THEN 1 ELSE 0 END) AS s{idx}" for idx, c in enumerate(per_term_clauses))
        score_sum = " + ".join(f"s{idx}" for idx in range(len(per_term_clauses)))
        base_where = ("WHERE " + " AND ".join(where)) if where else ""
        rows_cur = await conn.execute(
            f"""
            WITH scored AS (
                SELECT {_LIST_ITEM_COLS}, {score_cols}
                {from_join}
                {base_where}
            ),
            matched AS (
                SELECT *, ({score_sum}) AS match_score
                FROM scored
                WHERE ({score_sum}) > 0
            )
            SELECT *, COUNT(*) OVER() AS _total_cnt
            FROM matched
            ORDER BY match_score DESC, created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            [*like_params, *params, page_size, offset],
        )
        rows = list(await rows_cur.fetchall())
        total = int(rows[0]["_total_cnt"]) if rows else 0
        if not rows and offset:
            # An empty page has no window row from which to read the total.
            matches = " OR ".join(per_term_clauses)
            extra = "AND" if base_where else "WHERE"
            count_cur = await conn.execute(
                f"SELECT COUNT(*) {from_join} {base_where} {extra} ({matches})",
                [*params, *like_params],
            )
            total = (await count_cur.fetchone())[0]
        return ItemListResponse(
            items=[_row_to_list_item(r) for r in rows],
            total=total,
            page=page,
            page_size=page_size,
        )

    async def semantic_search(
        self,
        q: str,
        source_type: str | None = None,
        category: str | None = None,
        is_archived: bool | None = False,
        is_starred: bool | None = None,
        collection_id: str | None = None,
        quality_scope: str | None = None,
        limit: int = 20,
        is_read: bool | None = None,
        tag: str | None = None,
    ) -> SemanticSearchResponse:
        """Natural-language AI semantic search using configured LLM + FTS5 expanded recall."""
        query = (q or "").strip()
        limit = max(1, min(50, limit))
        if not query:
            return SemanticSearchResponse(query="", used_ai=False, expanded_terms=[], hits=[])

        where: list[str] = []
        params: list[Any] = []
        if source_type and source_type != "all":
            where.append("i.source_type = ?")
            params.append(source_type)
        if category:
            where.append("i.category = ?")
            params.append(category)
        if is_archived is not None:
            where.append("i.is_archived = ?")
            params.append(1 if is_archived else 0)
        if is_starred is not None:
            where.append("i.is_starred = ?")
            params.append(1 if is_starred else 0)
        from_join = "FROM items i"
        if collection_id:
            from_join += " INNER JOIN collection_items ci ON ci.item_id = i.id"
            where.append("ci.collection_id = ?")
            params.append(collection_id)
        if is_read is not None:
            where.append("i.is_read = ?")
            params.append(int(is_read))
        if tag and tag.strip():
            where.append("i.id IN (SELECT item_id FROM item_tags WHERE tag = ?)")
            params.append(tag.strip())
        _apply_quality_scope_filter(where, params, quality_scope)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""

        async with self.db.connect() as conn:
            cand_cur = await conn.execute(
                f"""
                SELECT i.id, i.source_type, i.parsed_title, i.category, i.tags_json,
                       i.summary_tldr, i.user_note, SUBSTR(COALESCE(i.raw_text, ''), 1, 200) AS raw_text_preview
                {from_join}
                {where_sql}
                ORDER BY i.created_at DESC
                LIMIT 301
                """,
                params,
            )
            fetched_cands = list(await cand_cur.fetchall())

        if not fetched_cands:
            return SemanticSearchResponse(query=query, used_ai=True, expanded_terms=[], hits=[])

        has_more_pool = len(fetched_cands) > 300
        candidate_rows = fetched_cands[:300]
        cand_id_set = {r["id"] for r in candidate_rows}
        compact_candidates = [
            {
                "id": r["id"],
                "src": r["source_type"],
                "t": (r["parsed_title"] or "")[:80],
                "c": r["category"] or "未分类",
                "g": _item_tags(r["tags_json"])[:6],
                "s": (r["summary_tldr"] or r["raw_text_preview"] or "")[:140],
                "n": (r["user_note"] or "")[:60],
            }
            for r in candidate_rows
        ]

        try:
            expanded_terms, matches = await self.llm_service.semantic_search_items(
                query=query,
                candidates=compact_candidates,
                top_k=limit,
            )
        except Exception as exc:
            logger.warning("AI semantic search failed (%s), falling back to local generalized search", exc)
            local = await self.list_items(
                page=1,
                page_size=limit,
                source_type=source_type,
                category=category,
                is_archived=is_archived,
                is_starred=is_starred,
                collection_id=collection_id,
                quality_scope=quality_scope,
                is_read=is_read,
                tag=tag,
                q=query,
            )
            return SemanticSearchResponse(
                query=query,
                used_ai=False,
                expanded_terms=extract_search_terms(query),
                hits=[
                    SemanticSearchHit(item=it, score=60, reason="本地泛化关键词命中")
                    for it in local.items
                ],
                fallback_note=f"AI 语义搜暂不可用，已自动回退为本地泛化搜索（{exc}）",
            )

        matched_ids = [
            m["item_id"]
            for m in matches
            if isinstance(m, dict) and m.get("item_id") in cand_id_set
        ]
        row_map: dict[str, Any] = {}
        if matched_ids:
            uniq_m = list(dict.fromkeys(matched_ids))
            ph = ",".join("?" for _ in uniq_m)
            async with self.db.connect() as conn:
                hcur = await conn.execute(
                    f"SELECT {_LIST_ITEM_COLS} FROM items i WHERE i.id IN ({ph})",
                    uniq_m,
                )
                row_map = {r["id"]: r for r in await hcur.fetchall()}

        hits: list[SemanticSearchHit] = []
        hit_ids: set[str] = set()
        for m in matches:
            iid = m["item_id"]
            if iid in row_map and iid not in hit_ids:
                hit_ids.add(iid)
                hits.append(
                    SemanticSearchHit(
                        item=_row_to_list_item(row_map[iid]),
                        score=int(m.get("score", 70)),
                        reason=str(m.get("reason") or "与搜索意图语义相关"),
                    )
                )

        # If archive has >300 older items, rescue older items via FTS5 OR with AI-expanded terms
        if has_more_pool and len(hits) < limit and expanded_terms:
            fts_or = build_fts_or_query_from_terms([query, *expanded_terms])
            if fts_or:
                where_fts = list(where) + ["items_fts MATCH ?"]
                where_fts_sql = " AND ".join(where_fts)
                async with self.db.connect() as conn:
                    extra_cur = await conn.execute(
                        f"""
                        SELECT {_LIST_ITEM_COLS}
                        {from_join}
                        INNER JOIN items_fts ON items_fts.rowid = i.rowid
                        WHERE {where_fts_sql}
                        ORDER BY {_BM25_WEIGHTED}, i.created_at DESC, i.id DESC
                        LIMIT 40
                        """,
                        [*params, fts_or],
                    )
                    extra_rows = await extra_cur.fetchall()
                for r in extra_rows:
                    if r["id"] in cand_id_set or r["id"] in hit_ids:
                        continue
                    hit_ids.add(r["id"])
                    hits.append(
                        SemanticSearchHit(
                            item=_row_to_list_item(r),
                            score=55,
                            reason="历史归档由 AI 联想词扩展命中",
                        )
                    )
                    if len(hits) >= limit:
                        break

        return SemanticSearchResponse(
            query=query,
            used_ai=True,
            expanded_terms=expanded_terms,
            hits=hits[:limit],
        )

    async def get_cards(self, item_ids: list[str]) -> list[ItemListItem]:
        ids = list(dict.fromkeys(item_ids))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        async with self.db.connect() as conn:
            cursor = await conn.execute(
                f"SELECT {_LIST_ITEM_COLS} FROM items i WHERE i.id IN ({placeholders})", ids
            )
            cards = {row["id"]: _row_to_list_item(row) for row in await cursor.fetchall()}
        return [cards[iid] for iid in ids if iid in cards]

    async def get_detail(self, item_id: str) -> ItemDetail | None:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            if not row:
                return None

            todo_cur = await conn.execute(
                "SELECT * FROM todos WHERE item_id = ? ORDER BY is_completed ASC, created_at ASC",
                (item_id,),
            )
            todo_rows = await todo_cur.fetchall()

            chat_cur = await conn.execute(
                "SELECT * FROM item_chats WHERE item_id = ? ORDER BY created_at ASC, id ASC",
                (item_id,),
            )
            chat_rows = await chat_cur.fetchall()

            col_cur = await conn.execute(
                "SELECT collection_id FROM collection_items WHERE item_id = ?",
                (item_id,),
            )
            collection_ids = [r["collection_id"] for r in await col_cur.fetchall()]

            # Zero-cost related items via FTS5 BM25 on tags + title
            related_rows: list[Any] = []
            try:
                tags_list = _item_tags(row["tags_json"])
                seed_terms = [*tags_list[:6], *(extract_search_terms(row["parsed_title"] or "")[:6])]
                rel_fts = build_fts_or_query_from_terms(seed_terms)
                if rel_fts:
                    rel_cur = await conn.execute(
                        f"""
                        SELECT {_LIST_ITEM_COLS}
                        FROM items i
                        INNER JOIN items_fts ON items_fts.rowid = i.rowid
                        WHERE i.id != ? AND i.is_archived = 0 AND items_fts MATCH ?
                        ORDER BY {_BM25_WEIGHTED}, i.created_at DESC, i.id DESC
                        LIMIT 3
                        """,
                        (item_id, rel_fts),
                    )
                    related_rows = list(await rel_cur.fetchall())
            except Exception as exc:
                logger.debug("Related items query skipped for %s: %s", item_id, exc)

        keys = row.keys()
        parsed_meta_dict = json.loads(row["parsed_meta_json"] or "{}")
        snap_path = parsed_meta_dict.get("snapshot_path") if isinstance(parsed_meta_dict, dict) else None
        quality_audit = _parse_quality_audit(row["quality_audit_json"] if "quality_audit_json" in keys else None)
        todos = [
            TodoResponse(
                id=t["id"],
                item_id=t["item_id"],
                item_title=row["parsed_title"],
                item_source_type=row["source_type"],
                title=t["title"],
                due_hint=t["due_hint"],
                due_date=t["due_date"],
                priority=t["priority"],
                is_completed=bool(t["is_completed"]),
                completed_at=t["completed_at"],
                created_at=t["created_at"],
                updated_at=t["updated_at"],
            )
            for t in todo_rows
        ]
        chat_messages = [
            ItemChatMessage(
                id=c["id"],
                item_id=c["item_id"],
                role=c["role"],
                content=c["content"],
                created_at=c["created_at"],
            )
            for c in chat_rows
        ]
        return ItemDetail(
            id=row["id"],
            connector=row["connector"],
            source_type=row["source_type"],
            status=row["status"],
            degraded_reason=row["degraded_reason"],
            error_message=row["error_message"],
            raw_url=row["raw_url"],
            canonical_url=row["canonical_url"] if "canonical_url" in keys else None,
            user_note=row["user_note"],
            thumb_path=row["thumb_path"],
            parsed_title=row["parsed_title"],
            summary_tldr=row["summary_tldr"],
            category=row["category"] or "未分类",
            tags=tags_list,
            is_read=bool(row["is_read"]),
            is_starred=bool(row["is_starred"]),
            is_archived=bool(row["is_archived"]),
            remind_at=row["remind_at"] if "remind_at" in keys else None,
            last_reviewed_at=row["last_reviewed_at"] if "last_reviewed_at" in keys else None,
            review_count=int(row["review_count"] or 0) if "review_count" in keys else 0,
            has_snapshot=bool(snap_path) or (bool(row["has_snapshot"]) if "has_snapshot" in keys else False),
            quality_level=row["quality_level"] if "quality_level" in keys else None,
            signal_score=row["signal_score"] if "signal_score" in keys else None,
            verdict_reason=quality_audit.verdict_reason if quality_audit else None,
            red_flags=quality_audit.red_flags if quality_audit else [],
            quality_override=bool(row["quality_override"]) if "quality_override" in keys else False,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            group_id=row["group_id"],
            raw_text=row["raw_text"],
            media_path=row["media_path"],
            snapshot_path=snap_path,
            parsed_content=row["parsed_content"],
            parsed_meta=parsed_meta_dict,
            summary_blocks=json.loads(row["summary_blocks_json"]) if row["summary_blocks_json"] else None,
            quality_audit=quality_audit,
            todos=todos,
            chat_messages=chat_messages,
            related_items=[_row_to_list_item(r) for r in related_rows],
            collection_ids=collection_ids,
        )

    async def list_chat_messages(self, item_id: str) -> list[ItemChatMessage] | None:
        async with self.db.connect() as conn:
            exists_cur = await conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,))
            if not await exists_cur.fetchone():
                return None
            cur = await conn.execute(
                "SELECT * FROM item_chats WHERE item_id = ? ORDER BY created_at ASC, id ASC",
                (item_id,),
            )
            rows = await cur.fetchall()
        return [
            ItemChatMessage(
                id=r["id"],
                item_id=r["item_id"],
                role=r["role"],
                content=r["content"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    async def clear_chat_messages(self, item_id: str) -> bool:
        async with self.db.connect() as conn:
            exists_cur = await conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,))
            if not await exists_cur.fetchone():
                return False
            await conn.execute("DELETE FROM item_chats WHERE item_id = ?", (item_id,))
            await conn.commit()
        return True

    async def chat_with_item(
        self,
        item_id: str,
        message: str,
        include_images: bool | None = None,
    ) -> ItemChatResponse | None:
        """Multi-turn AI follow-up Q&A grounded in one item's full content, summary, and optional images."""
        question = (message or "").strip()
        if not question:
            raise ValueError("追问内容不能为空")

        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            if not row:
                return None
            hist_cur = await conn.execute(
                "SELECT role, content FROM item_chats WHERE item_id = ? ORDER BY created_at ASC, id ASC",
                (item_id,),
            )
            hist_rows = await hist_cur.fetchall()

        meta = json.loads(row["parsed_meta_json"] or "{}")
        source_type = row["source_type"] or "text"

        # Assemble rich context (summary + full parsed content including subtitles/comments)
        ctx_parts = [
            f"【当前情报标题】{row['parsed_title'] or '未命名情报'}",
            f"【来源类型】{source_type}",
        ]
        if row["raw_url"]:
            ctx_parts.append(f"【原链接】{row['raw_url']}")
        if row["user_note"]:
            ctx_parts.append(f"【用户备注】{row['user_note']}")
        if row["summary_tldr"]:
            ctx_parts.append(f"【一句话省流】{row['summary_tldr']}")
        if row["summary_blocks_json"]:
            try:
                sobj = SummaryOutput.model_validate_json(row["summary_blocks_json"])
                ctx_parts.append(f"【已生成结构化总结】\n{summary_to_search_text(sobj)[:4000]}")
            except Exception:
                pass
        raw_body = (row["parsed_content"] or row["raw_text"] or "").strip()
        if raw_body:
            ctx_parts.append(f"【原始抓取内容（含正文/字幕/热评）】\n{raw_body[:18000]}")
        item_context_text = "\n\n".join(ctx_parts)

        # Smart image attachment policy: always for screenshots; opt-in or visual-keyword auto for galleries
        q_low = question.lower()
        wants_visual = (
            include_images
            if include_images is not None
            else (source_type == "image" or any(h in q_low for h in _VISUAL_QUERY_HINTS))
        )
        attachments: list[ImageAttachment] = []
        if wants_visual:
            media_root = self.settings.media_path.resolve()
            # Only attach row["media_path"] when the item is genuinely an image (never send PDF/DOCX as image/jpeg!)
            if source_type == "image" and row["media_path"]:
                try:
                    img_file = (media_root / row["media_path"]).resolve()
                    mime = _IMAGE_MIME_BY_EXT.get(img_file.suffix.lower())
                    if mime and img_file.is_relative_to(media_root) and img_file.is_file():
                        img_bytes = await asyncio.to_thread(img_file.read_bytes)
                        attachments.append(
                            ImageAttachment(
                                base64_data=base64.b64encode(img_bytes).decode("ascii"),
                                mime=mime,
                                caption="原截图",
                                rel_path=row["media_path"],
                            )
                        )
                except Exception as exc:
                    logger.debug("Failed to load primary image for chat: %s", exc)
            if meta.get("gallery"):
                max_imgs = await self.queue_worker.settings_service.get_max_article_images()
                gallery_atts = await asyncio.to_thread(
                    load_gallery_attachments,
                    meta.get("gallery"),
                    media_root=self.settings.media_path,
                    max_images=max(1, min(max_imgs or 4, 6)),
                )
                attachments.extend(gallery_atts)

        history = [{"role": r["role"], "content": r["content"]} for r in hist_rows]
        reply_text, used_vision = await self.llm_service.chat_with_item(
            item_context_text=item_context_text,
            history=history,
            user_message=question,
            images=attachments,
            item_id=item_id,
        )

        user_id = new_id()
        user_ts = utc_now_iso()
        asst_id = new_id()
        asst_ts = utc_now_iso()

        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO item_chats (id, item_id, role, content, created_at)
                VALUES (?, ?, 'user', ?, ?)
                """,
                (user_id, item_id, question, user_ts),
            )
            await conn.execute(
                """
                INSERT INTO item_chats (id, item_id, role, content, created_at)
                VALUES (?, ?, 'assistant', ?, ?)
                """,
                (asst_id, item_id, reply_text, asst_ts),
            )
            await conn.commit()

        return ItemChatResponse(
            user_message=ItemChatMessage(
                id=user_id, item_id=item_id, role="user", content=question, created_at=user_ts
            ),
            assistant_message=ItemChatMessage(
                id=asst_id, item_id=item_id, role="assistant", content=reply_text, created_at=asst_ts
            ),
            used_vision=used_vision,
        )

    async def _hydrate_cited_items(self, item_ids: list[str]) -> list[KbCitedItem]:
        if not item_ids:
            return []
        placeholders = ",".join("?" for _ in item_ids)
        async with self.db.connect() as conn:
            cur = await conn.execute(
                f"SELECT id, parsed_title, source_type, category FROM items WHERE id IN ({placeholders})",
                item_ids,
            )
            rows = {r["id"]: r for r in await cur.fetchall()}
        cited: list[KbCitedItem] = []
        for iid in item_ids:
            r = rows.get(iid)
            if r:
                cited.append(
                    KbCitedItem(
                        id=r["id"],
                        title=r["parsed_title"] or "未命名情报",
                        source_type=r["source_type"],
                        category=r["category"] or "未分类",
                    )
                )
        return cited

    async def list_kb_messages(self) -> list[KbChatMessage]:
        async with self.db.connect() as conn:
            # Fetch the LATEST 60 messages (DESC LIMIT 60), then reverse to chronological order
            cur = await conn.execute("SELECT * FROM kb_chats ORDER BY created_at DESC, id DESC LIMIT 60")
            rows = list(reversed(await cur.fetchall()))

            parsed_ids_list: list[list[str]] = [json.loads(r["cited_item_ids_json"] or "[]") for r in rows]
            all_ids = sorted({iid for ids in parsed_ids_list for iid in ids if iid})
            row_map: dict[str, Any] = {}
            if all_ids:
                ph = ",".join("?" for _ in all_ids)
                ic = await conn.execute(
                    f"SELECT id, parsed_title, source_type, category FROM items WHERE id IN ({ph})",
                    all_ids,
                )
                row_map = {r["id"]: r for r in await ic.fetchall()}

        out: list[KbChatMessage] = []
        for r, cited_ids in zip(rows, parsed_ids_list):
            cited: list[KbCitedItem] = []
            for iid in cited_ids:
                ir = row_map.get(iid)
                if ir:
                    cited.append(
                        KbCitedItem(
                            id=ir["id"],
                            title=ir["parsed_title"] or "未命名情报",
                            source_type=ir["source_type"],
                            category=ir["category"] or "未分类",
                        )
                    )
                else:
                    # Preserve [1]..[N] index alignment even if a cited item was later deleted
                    cited.append(
                        KbCitedItem(
                            id="",
                            title="（该收藏已删除）",
                            source_type="text",
                            category="已删除",
                        )
                    )
            out.append(
                KbChatMessage(
                    id=r["id"],
                    role=r["role"],
                    content=r["content"],
                    cited_items=cited,
                    created_at=r["created_at"],
                )
            )
        return out

    async def clear_kb_messages(self) -> None:
        async with self.db.connect() as conn:
            await conn.execute("DELETE FROM kb_chats")
            await conn.commit()

    async def chat_with_kb(
        self,
        message: str,
        collection_id: str | None = None,
        source_type: str | None = None,
        include_quarantined: bool = False,
    ) -> KbChatResponse:
        """Global Knowledge Base cross-item RAG Q&A across saved items or a specific collection."""
        question = (message or "").strip()
        if not question:
            raise ValueError("提问内容不能为空")

        q_scope = None if include_quarantined else "trusted"

        # Step 1: Retrieve top relevant items (if scoped collection has <=6 items, include all directly;
        # if empty, skip global search; otherwise run collection-aware semantic_search directly!)
        selected_ids: list[str] = []
        collection_is_empty = False
        if collection_id:
            col_items = await self.list_items(
                page=1,
                page_size=7,
                source_type=source_type,
                is_archived=None,
                collection_id=collection_id,
                quality_scope=q_scope,
            )
            if col_items.total == 0:
                collection_is_empty = True
            elif col_items.total <= 6:
                selected_ids = [it.id for it in col_items.items]

        if not selected_ids and not collection_is_empty:
            sem = await self.semantic_search(
                q=question,
                source_type=source_type,
                is_archived=None,
                collection_id=collection_id,
                quality_scope=q_scope,
                limit=6,
            )
            selected_ids = [h.item.id for h in sem.hits[:6]]

        # Fallback to most recent items if recall was empty (within the requested scope)
        if not selected_ids and not collection_is_empty:
            recent = await self.list_items(
                page=1,
                page_size=6,
                source_type=source_type,
                is_archived=None if collection_id else False,
                collection_id=collection_id,
                quality_scope=q_scope,
            )
            selected_ids = [it.id for it in recent.items]

        context_items: list[dict[str, Any]] = []
        cited_items: list[KbCitedItem] = []
        if selected_ids:
            placeholders = ",".join("?" for _ in selected_ids)
            async with self.db.connect() as conn:
                cur = await conn.execute(f"SELECT * FROM items WHERE id IN ({placeholders})", selected_ids)
                row_map = {r["id"]: r for r in await cur.fetchall()}
            for iid in selected_ids[:6]:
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
                audit_obj = _parse_quality_audit(r["quality_audit_json"] if "quality_audit_json" in r.keys() else None)
                context_items.append(
                    {
                        "id": r["id"],
                        "title": r["parsed_title"] or "未命名情报",
                        "source_type": r["source_type"],
                        "category": r["category"] or "未分类",
                        "user_note": r["user_note"] or "",
                        "summary_text": summary_txt,
                        "raw_content": r["parsed_content"] or r["raw_text"] or "",
                        "quality_level": r["quality_level"] if "quality_level" in r.keys() else None,
                        "verdict_reason": audit_obj.verdict_reason if audit_obj else "",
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

        # Load the LATEST 20 KB messages (DESC LIMIT 20) in chronological order!
        async with self.db.connect() as conn:
            hist_cur = await conn.execute("SELECT role, content FROM kb_chats ORDER BY created_at DESC, id DESC LIMIT 20")
            history = [{"role": r["role"], "content": r["content"]} for r in reversed(await hist_cur.fetchall())]

        reply_text = await self.llm_service.chat_with_kb(
            question=question,
            context_items=context_items,
            history=history,
        )

        user_id = new_id()
        user_ts = utc_now_iso()
        asst_id = new_id()
        asst_ts = utc_now_iso()
        cited_ids = [c.id for c in cited_items]

        async with self.db.connect() as conn:
            await conn.execute(
                "INSERT INTO kb_chats (id, role, content, cited_item_ids_json, created_at) VALUES (?, 'user', ?, '[]', ?)",
                (user_id, question, user_ts),
            )
            await conn.execute(
                "INSERT INTO kb_chats (id, role, content, cited_item_ids_json, created_at) VALUES (?, 'assistant', ?, ?, ?)",
                (asst_id, reply_text, json.dumps(cited_ids), asst_ts),
            )
            await conn.commit()

        return KbChatResponse(
            user_message=KbChatMessage(
                id=user_id, role="user", content=question, cited_items=[], created_at=user_ts
            ),
            assistant_message=KbChatMessage(
                id=asst_id, role="assistant", content=reply_text, cited_items=cited_items, created_at=asst_ts
            ),
        )

    async def update_item(self, item_id: str, payload: ItemUpdateRequest) -> ItemDetail | None:
        updates: list[str] = []
        params: list[Any] = []

        if payload.is_read is not None:
            updates.append("is_read = ?")
            params.append(1 if payload.is_read else 0)
        if payload.is_starred is not None:
            updates.append("is_starred = ?")
            params.append(1 if payload.is_starred else 0)
        if payload.is_archived is not None:
            updates.append("is_archived = ?")
            params.append(1 if payload.is_archived else 0)
        if payload.parsed_title is not None:
            clean_title = payload.parsed_title.strip()
            if clean_title:
                updates.append("parsed_title = ?")
                params.append(clean_title)
        if payload.user_note is not None:
            updates.append("user_note = ?")
            params.append(payload.user_note.strip())
        if payload.category is not None:
            updates.append("category = ?")
            params.append(payload.category.strip() or "未分类")
        if payload.tags is not None:
            clean_tags: list[str] = []
            seen_t: set[str] = set()
            for t in payload.tags:
                ts = str(t).strip().lstrip("#")[:32]
                if ts and ts not in seen_t:
                    seen_t.add(ts)
                    clean_tags.append(ts)
                if len(clean_tags) >= 16:
                    break
            updates.append("tags_json = ?")
            params.append(json.dumps(clean_tags, ensure_ascii=False))
        if payload.clear_remind_at:
            updates.append("remind_at = NULL")
        elif payload.remind_at is not None:
            r_clean = payload.remind_at.strip()
            updates.append("remind_at = ?")
            params.append(r_clean or None)
        if payload.quality_level is not None:
            updates.append("quality_level = ?")
            params.append(payload.quality_level)
            override_val = 0 if payload.quality_override is False else 1
            updates.append("quality_override = ?")
            params.append(override_val)
        elif payload.quality_override is not None:
            updates.append("quality_override = ?")
            params.append(1 if payload.quality_override else 0)

        if updates:
            updates.append("updated_at = ?")
            params.append(utc_now_iso())
            params.append(item_id)
            needs_fts_sync = any(
                x is not None for x in (payload.parsed_title, payload.user_note, payload.category, payload.tags)
            )
            needs_entity_sync = any(x is not None for x in (payload.category, payload.tags))
            async with self.db.connect() as conn:
                cur = await conn.execute(
                    f"UPDATE items SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                if cur.rowcount == 0:
                    await conn.commit()
                    return None
                if payload.quality_level in ("low", "caution"):
                    await conn.execute(
                        "DELETE FROM todos WHERE item_id = ? AND is_completed = 0 AND is_manual = 0",
                        (item_id,),
                    )
                if needs_fts_sync:
                    row_cur = await conn.execute(
                        "SELECT parsed_title, summary_tldr, raw_text, summary_blocks_json, user_note, category, tags_json FROM items WHERE id = ?",
                        (item_id,),
                    )
                    row = await row_cur.fetchone()
                    if row:
                        tags_list = _item_tags(row["tags_json"])
                        await self.db.sync_item_fts(
                            conn,
                            item_id=item_id,
                            title=row["parsed_title"] or "",
                            summary_text=_item_search_text(row, row["user_note"]),
                            tags_text=" ".join([row["category"] or "", *tags_list]),
                        )
                await conn.commit()

            if needs_entity_sync and self._entity_sync_hook is not None:
                try:
                    await self._entity_sync_hook(item_id)
                except Exception as exc:
                    logger.debug("Entity sync hook failed on update_item(%s): %s", item_id, exc)
            self.db.bump_version()

        return await self.get_detail(item_id)

    async def get_facets(self) -> ItemFacetsResponse:
        """Aggregate active categories, tags, and quarantine/audit counts in SQL with version cache."""
        async with self.db.connect() as conn:
            # Key by the revision observed before reading, even if a worker commits
            # another update while these aggregates are calculated.
            revision_cur = await conn.execute("SELECT revision FROM feed_state WHERE id = 1")
            revision = (await revision_cur.fetchone())[0]
            if self._facets_cache is not None and self._facets_cache[0] == revision:
                return self._facets_cache[1]
            q_cur = await conn.execute(
                """
                SELECT
                    SUM(CASE WHEN quality_level = 'caution' THEN 1 ELSE 0 END) AS caution_cnt,
                    SUM(CASE WHEN quality_level = 'low' THEN 1 ELSE 0 END) AS low_cnt,
                    SUM(CASE WHEN quality_level IS NULL
                              AND status IN ('completed', 'degraded')
                              AND COALESCE(quality_override, 0) = 0 THEN 1 ELSE 0 END) AS unaudited_cnt
                FROM items
                WHERE is_archived = 0
                """
            )
            q_row = await q_cur.fetchone()
            caution_count = int((q_row["caution_cnt"] if q_row else 0) or 0)
            low_count = int((q_row["low_cnt"] if q_row else 0) or 0)
            unaudited_count = int((q_row["unaudited_cnt"] if q_row else 0) or 0)

            c_cur = await conn.execute(
                """
                SELECT COALESCE(NULLIF(TRIM(category), ''), '未分类') AS cat, COUNT(*) AS cnt
                FROM items
                WHERE is_archived = 0
                GROUP BY cat
                ORDER BY cnt DESC, cat ASC
                LIMIT 24
                """
            )
            cats = [FacetEntry(name=r["cat"], count=int(r["cnt"])) for r in await c_cur.fetchall()]

            t_cur = await conn.execute(
                """
                SELECT TRIM(tag) AS tag_name, COUNT(*) AS cnt
                FROM item_tags
                WHERE is_archived = 0 AND TRIM(tag) != ''
                GROUP BY tag_name
                ORDER BY cnt DESC, tag_name ASC
                LIMIT 40
                """
            )
            tags = [FacetEntry(name=r["tag_name"], count=int(r["cnt"])) for r in await t_cur.fetchall()]

        res = ItemFacetsResponse(
            categories=cats,
            tags=tags,
            quarantine_count=caution_count + low_count,
            caution_count=caution_count,
            low_count=low_count,
            unaudited_count=unaudited_count,
        )
        self._facets_cache = (revision, res)
        return res

    async def get_review_data(self, limit: int = 3, refresh: bool = False) -> ReviewResponse:
        """Anti-dust daily review + due/upcoming 'remind me later' items."""
        limit = max(1, min(6, limit))
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        tz = get_local_tz(self.settings.tz)
        date_key = now_utc.astimezone(tz).strftime("%Y-%m-%d")

        async with self.db.connect() as conn:
            due_cur = await conn.execute(
                f"""
                SELECT {_LIST_ITEM_COLS} FROM items i
                WHERE i.is_archived = 0 AND i.remind_at IS NOT NULL AND i.remind_at != '' AND i.remind_at <= ?
                ORDER BY i.remind_at ASC
                LIMIT 10
                """,
                (now_iso,),
            )
            due_rows = list(await due_cur.fetchall())

            up_cur = await conn.execute(
                f"""
                SELECT {_LIST_ITEM_COLS} FROM items i
                WHERE i.is_archived = 0 AND i.remind_at IS NOT NULL AND i.remind_at > ?
                ORDER BY i.remind_at ASC
                LIMIT 10
                """,
                (now_iso,),
            )
            upcoming_rows = list(await up_cur.fetchall())

            # Historical pool for anti-dust resurfacing (exclude already-due reminders & quarantined items)
            due_ids = {r["id"] for r in due_rows}
            pool_cur = await conn.execute(
                f"""
                SELECT {_LIST_ITEM_COLS} FROM items i
                WHERE i.is_archived = 0
                  AND i.status IN ('completed', 'degraded')
                  AND (i.quality_level IS NULL OR i.quality_level NOT IN ('low', 'caution'))
                ORDER BY i.created_at ASC
                LIMIT 200
                """
            )
            all_pool = [r for r in await pool_cur.fetchall() if r["id"] not in due_ids]

        # Prioritize items older than 24h and not reviewed in last 3 days, with fallback to entire pool
        cutoff_age = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cutoff_rev = (now_utc - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        preferred = [
            r
            for r in all_pool
            if (r["created_at"] or "") <= cutoff_age
            and (not r["last_reviewed_at"] or r["last_reviewed_at"] <= cutoff_rev)
        ]
        candidates = preferred if len(preferred) >= limit else [
            r for r in all_pool if not r["last_reviewed_at"] or r["last_reviewed_at"] <= cutoff_rev
        ] or all_pool

        if not candidates:
            picks: list[ItemListItem] = []
        else:
            if refresh:
                rng = random.Random()
            else:
                seed_int = int(hashlib.sha256(f"echobox-review-{date_key}".encode("utf-8")).hexdigest()[:12], 16)
                rng = random.Random(seed_int)
            # Weighted preference for high-signal, starred, unread, and less-reviewed gems
            scored = []
            for r in candidates:
                sig = int(r["signal_score"] or 3)
                rev_cnt = int(r["review_count"] or 0)
                weight = (
                    rng.random()
                    + (0.35 if r["is_starred"] else 0.0)
                    + (0.2 if not r["is_read"] else 0.0)
                    + (0.25 if sig >= 4 else 0.0)
                    - min(0.3, rev_cnt * 0.06)
                )
                scored.append((weight, r))
            scored.sort(key=lambda x: x[0], reverse=True)
            picks = [_row_to_list_item(r) for _, r in scored[:limit]]

        return ReviewResponse(
            date_key=date_key,
            due_reminders=[_row_to_list_item(r) for r in due_rows],
            upcoming_reminders=[_row_to_list_item(r) for r in upcoming_rows],
            daily_picks=picks,
        )

    async def mark_reviewed(
        self,
        item_id: str,
        clear_reminder: bool = True,
        snooze_hours: int | None = None,
        spaced_next: bool = False,
    ) -> ItemDetail | None:
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        async with self.db.connect() as conn:
            if spaced_next:
                # Ebbinghaus forgetting-curve auto interval: 3d -> 7d -> 14d -> 30d
                rcur = await conn.execute("SELECT review_count FROM items WHERE id = ?", (item_id,))
                rrow = await rcur.fetchone()
                if not rrow:
                    return None
                next_cnt = int(rrow["review_count"] or 0) + 1
                intervals = (3, 7, 14, 30)
                days = intervals[min(next_cnt - 1, len(intervals) - 1)]
                next_remind = (now_utc + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
                cur = await conn.execute(
                    "UPDATE items SET last_reviewed_at = ?, review_count = ?, is_read = 1, remind_at = ?, updated_at = ? WHERE id = ?",
                    (now_iso, next_cnt, next_remind, now_iso, item_id),
                )
            elif snooze_hours is not None:
                next_remind = (now_utc + timedelta(hours=snooze_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
                cur = await conn.execute(
                    "UPDATE items SET last_reviewed_at = ?, remind_at = ?, updated_at = ? WHERE id = ?",
                    (now_iso, next_remind, now_iso, item_id),
                )
            elif clear_reminder:
                cur = await conn.execute(
                    "UPDATE items SET last_reviewed_at = ?, review_count = COALESCE(review_count, 0) + 1, is_read = 1, remind_at = NULL, updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, item_id),
                )
            else:
                cur = await conn.execute(
                    "UPDATE items SET last_reviewed_at = ?, review_count = COALESCE(review_count, 0) + 1, is_read = 1, updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, item_id),
                )
            await conn.commit()
            if cur.rowcount == 0:
                return None
        self.db.bump_version()
        return await self.get_detail(item_id)

    async def get_snapshot(self, item_id: str) -> dict[str, Any] | None:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
        if not row:
            return None
        meta = json.loads(row["parsed_meta_json"] or "{}")
        snap_rel = meta.get("snapshot_path") if isinstance(meta, dict) else None
        if snap_rel:
            loaded = await asyncio.to_thread(load_offline_snapshot_sync, str(snap_rel), self.settings.media_path)
            if loaded is not None:
                return loaded
        # Graceful fallback for older items created before V3 snapshots
        raw_body = (row["parsed_content"] or row["raw_text"] or "").strip()
        return {
            "version": 1,
            "saved_at": row["updated_at"] or row["created_at"],
            "source_type": row["source_type"],
            "original_url": row["raw_url"] or "",
            "title": row["parsed_title"] or "未命名情报",
            "author": str(meta.get("author") or "") if isinstance(meta, dict) else "",
            "body_text": raw_body,
            "paragraphs": [p.strip() for p in raw_body.splitlines() if p.strip()][:500],
            "comments": [],
            "gallery": meta.get("gallery") if isinstance(meta, dict) and isinstance(meta.get("gallery"), list) else [],
            "fallback_from_parsed": True,
        }

    async def poll_events(self, since_iso: str | None = None) -> PollEventsResponse:
        """Lightweight event feed for Android native notifications (reminders, finished parses, new digests)."""
        now_iso = utc_now_iso()
        events: list[PollEventItem] = []
        async with self.db.connect() as conn:
            # 1. Due reminders
            r_cur = await conn.execute(
                """
                SELECT id, parsed_title, summary_tldr, source_type, remind_at
                FROM items
                WHERE is_archived = 0 AND remind_at IS NOT NULL AND remind_at != '' AND remind_at <= ?
                ORDER BY remind_at DESC
                LIMIT 8
                """,
                (now_iso,),
            )
            for r in await r_cur.fetchall():
                events.append(
                    PollEventItem(
                        kind="reminder_due",
                        id=r["id"],
                        title=r["parsed_title"] or "稍后提醒到点了",
                        subtitle=(r["summary_tldr"] or "点击回看这条收藏")[:120],
                        source_type=r["source_type"],
                        timestamp=r["remind_at"] or now_iso,
                    )
                )

            if since_iso and since_iso.strip():
                since = since_iso.strip()
                # 2. Newly completed items since last poll (tracks completed_at so starring/archiving never fires false alerts)
                c_cur = await conn.execute(
                    """
                    SELECT id, parsed_title, summary_tldr, source_type, COALESCE(completed_at, updated_at) AS done_at
                    FROM items
                    WHERE status IN ('completed', 'degraded') AND completed_at IS NOT NULL AND completed_at > ?
                    ORDER BY completed_at DESC
                    LIMIT 5
                    """,
                    (since,),
                )
                for c in await c_cur.fetchall():
                    events.append(
                        PollEventItem(
                            kind="item_completed",
                            id=c["id"],
                            title=c["parsed_title"] or "AI 解析完成",
                            subtitle=(c["summary_tldr"] or "点击查看结构化总结")[:120],
                            source_type=c["source_type"],
                            timestamp=c["done_at"] or now_iso,
                        )
                    )

                # 3. Newly generated digests since last poll
                d_cur = await conn.execute(
                    """
                    SELECT id, digest_type, title, created_at
                    FROM digests
                    WHERE status = 'completed' AND created_at > ?
                    ORDER BY created_at DESC
                    LIMIT 3
                    """,
                    (since,),
                )
                for d in await d_cur.fetchall():
                    events.append(
                        PollEventItem(
                            kind="digest_ready",
                            id=d["id"],
                            title=d["title"] or "新日报已送达",
                            subtitle="点击打开今日/本周情报汇总",
                            source_type=d["digest_type"],
                            timestamp=d["created_at"] or now_iso,
                        )
                    )

            t_cur = await conn.execute("SELECT COUNT(*) AS cnt FROM todos WHERE is_completed = 0")
            open_todos_count = int((await t_cur.fetchone())["cnt"])

        return PollEventsResponse(
            server_time=now_iso,
            events=events,
            open_todos_count=open_todos_count,
        )

    async def retry_item(self, item_id: str, reparse: bool = True) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "UPDATE items SET status = ?, error_message = NULL, retry_at=NULL, retry_count=0, retry_reparse=?, updated_at = ? WHERE id = ?",
                (ItemStatus.PENDING, int(reparse), utc_now_iso(), item_id),
            )
            await conn.commit()
            if cur.rowcount == 0:
                return False

        self.db.bump_version()
        await self.queue_worker.enqueue(item_id=item_id, reparse=reparse)
        return True

    async def audit_item(self, item_id: str) -> bool:
        """Re-run ONLY Stage-2 quality & critical audit on a single item without re-scraping."""
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,))
            if not await cur.fetchone():
                return False
        await self.queue_worker.enqueue(item_id=item_id, reparse=False, audit_only=True, force_audit=True)
        return True

    async def audit_backfill_unaudited(self, limit: int = 200) -> AuditBackfillResponse:
        """Queue Stage-2 quality audit in background for historical completed items lacking an audit."""
        limit = max(1, min(500, limit))
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT id FROM items
                WHERE status IN ('completed', 'degraded')
                  AND quality_level IS NULL
                  AND quality_override = 0
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            todo_ids = [r["id"] for r in await cur.fetchall()]
            done_cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM items WHERE quality_level IS NOT NULL"
            )
            already = int((await done_cur.fetchone())["cnt"])

        for iid in todo_ids:
            await self.queue_worker.enqueue(
                item_id=iid, reparse=False, audit_only=True, force_audit=False, priority=3
            )

        msg = (
            f"已将 {len(todo_ids)} 条历史收藏加入后台鉴真队列（仅执行第 2 阶段审稿，不重抓网页）"
            if todo_ids
            else "当前所有已完成的历史收藏均已完成鉴真评估，无需补全。"
        )
        return AuditBackfillResponse(queued=len(todo_ids), already_audited=already, message=msg)

    async def batch_archive_quarantine(self, level: str = "low") -> int:
        """Archive active items in the quarantine sub-library by level ('low' / 'caution' / 'all')."""
        now = utc_now_iso()
        async with self.db.connect() as conn:
            if level == "caution":
                cur = await conn.execute(
                    "UPDATE items SET is_archived = 1, updated_at = ? WHERE is_archived = 0 AND quality_level = 'caution'",
                    (now,),
                )
            elif level == "all":
                cur = await conn.execute(
                    "UPDATE items SET is_archived = 1, updated_at = ? WHERE is_archived = 0 AND quality_level IN ('low', 'caution')",
                    (now,),
                )
            else:
                cur = await conn.execute(
                    "UPDATE items SET is_archived = 1, updated_at = ? WHERE is_archived = 0 AND quality_level = 'low'",
                    (now,),
                )
            await conn.commit()
            self.db.bump_version()
            return int(cur.rowcount or 0)

    async def batch_items(self, req: BatchItemsRequest) -> BatchItemsResponse:
        """Atomic batch operations for multi-selected feed items."""
        ids = list(dict.fromkeys(x.strip() for x in req.item_ids if x and x.strip()))[:100]
        if not ids:
            return BatchItemsResponse(action=req.action, affected=0, total_requested=0)
        now = utc_now_iso()
        ph = ",".join("?" for _ in ids)

        if req.action == "delete":
            affected = 0
            for iid in ids:
                if await self.delete_item(iid):
                    affected += 1
            return BatchItemsResponse(action=req.action, affected=affected, total_requested=len(ids))

        affected = 0
        tag_synced_ids: list[str] = []
        async with self.db.connect() as conn:
            if req.action in ("read", "unread"):
                val = int(req.action == "read")
                cur = await conn.execute(
                    f"UPDATE items SET is_read = ?, updated_at = ? WHERE id IN ({ph}) AND is_read != ?",
                    [val, now, *ids, val],
                )
                affected = cur.rowcount
            elif req.action in ("star", "unstar"):
                val = 1 if req.action == "star" else 0
                cur = await conn.execute(
                    f"UPDATE items SET is_starred = ?, updated_at = ? WHERE id IN ({ph})",
                    [val, now, *ids],
                )
                affected = int(cur.rowcount or 0)
            elif req.action in ("archive", "unarchive"):
                val = 1 if req.action == "archive" else 0
                cur = await conn.execute(
                    f"UPDATE items SET is_archived = ?, updated_at = ? WHERE id IN ({ph})",
                    [val, now, *ids],
                )
                affected = int(cur.rowcount or 0)
            elif req.action == "add_collection":
                cid = (req.collection_id or "").strip()
                if not cid:
                    raise ValueError("请指定目标专题合集 ID")
                chk = await conn.execute("SELECT 1 FROM collections WHERE id = ?", (cid,))
                if not await chk.fetchone():
                    raise ValueError("目标专题合集不存在")
                vcur = await conn.execute(f"SELECT id FROM items WHERE id IN ({ph})", ids)
                valid_ids = [r["id"] for r in await vcur.fetchall()]
                if valid_ids:
                    await conn.executemany(
                        "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                        [(cid, iid, now) for iid in valid_ids],
                    )
                    await conn.execute("UPDATE collections SET updated_at = ? WHERE id = ?", (now, cid))
                    affected = len(valid_ids)
            elif req.action == "add_tag":
                clean_tag = (req.tag or "").strip().lstrip("#")[:32]
                if not clean_tag:
                    raise ValueError("请填写要批量添加的标签名")
                await conn.execute("BEGIN IMMEDIATE")
                rcur = await conn.execute(
                    f"""
                    SELECT id, parsed_title, summary_tldr, raw_text, summary_blocks_json,
                           user_note, category, tags_json
                    FROM items WHERE id IN ({ph})
                    """,
                    ids,
                )
                rows = list(await rcur.fetchall())
                for r in rows:
                    tags = _item_tags(r["tags_json"])
                    if clean_tag not in tags and len(tags) < 16:
                        merged = [*tags, clean_tag]
                        await conn.execute(
                            "UPDATE items SET tags_json = ?, updated_at = ? WHERE id = ?",
                            (json.dumps(merged, ensure_ascii=False), now, r["id"]),
                        )
                        await self.db.sync_item_fts(
                            conn,
                            item_id=r["id"],
                            title=r["parsed_title"] or "",
                            summary_text=_item_search_text(r, r["user_note"]),
                            tags_text=" ".join([r["category"] or "", *merged]),
                        )
                        tag_synced_ids.append(r["id"])
                        affected += 1
            elif req.action == "set_quality":
                if not req.quality_level:
                    raise ValueError("请指定目标鉴真等级")
                cur = await conn.execute(
                    f"UPDATE items SET quality_level = ?, quality_override = 1, updated_at = ? WHERE id IN ({ph})",
                    [req.quality_level, now, *ids],
                )
                affected = int(cur.rowcount or 0)
                if req.quality_level in ("low", "caution"):
                    await conn.execute(
                        f"DELETE FROM todos WHERE item_id IN ({ph}) AND is_completed = 0 AND is_manual = 0",
                        ids,
                    )
            await conn.commit()

        if tag_synced_ids and self._entity_sync_hook is not None:
            for iid in tag_synced_ids:
                try:
                    await self._entity_sync_hook(iid)
                except Exception:
                    pass
        if affected > 0:
            self.db.bump_version()
        return BatchItemsResponse(action=req.action, affected=affected, total_requested=len(ids))

    async def delete_item(self, item_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT media_path, thumb_path, parsed_meta_json FROM items WHERE id = ?", (item_id,)
            )
            row = await cur.fetchone()
            if not row:
                return False
            await conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            await conn.commit()
        self.db.bump_version()

        rel_paths: set[str] = set()
        for rel in (row["media_path"], row["thumb_path"]):
            if rel:
                rel_paths.add(str(rel))
        try:
            meta = json.loads(row["parsed_meta_json"] or "{}")
            if isinstance(meta, dict) and meta.get("snapshot_path"):
                rel_paths.add(str(meta["snapshot_path"]))
            for g in (meta.get("gallery") or []) if isinstance(meta, dict) else []:
                if isinstance(g, dict) and g.get("path"):
                    rel_paths.add(str(g["path"]))
                elif isinstance(g, str) and g:
                    rel_paths.add(g)
        except Exception:
            pass

        if rel_paths:
            media_root = self.settings.media_path
            def _unlink_many() -> None:
                for rel in rel_paths:
                    try:
                        p: Path = (media_root / rel).resolve()
                        if p.is_relative_to(media_root) and p.is_file():
                            p.unlink()
                    except Exception as exc:
                        logger.warning("Failed to delete media file %s: %s", rel, exc)

            await asyncio.to_thread(_unlink_many)
        return True

    async def export_markdown(self, item_id: str) -> str | None:
        detail = await self.get_detail(item_id)
        if not detail:
            return None

        lines: list[str] = [
            f"# {detail.parsed_title or '未命名情报'}",
            "",
            f"- **来源**：`{detail.source_type}`（via `{detail.connector}`）",
            f"- **分类**：{detail.category}",
            f"- **标签**：{', '.join(f'#{t}' for t in detail.tags) if detail.tags else '无'}",
            f"- **时间**：{detail.created_at}",
        ]
        if detail.raw_url:
            lines.append(f"- **原链接**：{detail.raw_url}")
        if detail.user_note:
            lines.extend(["", f"> **个人批注**：{detail.user_note}"])
        if detail.summary_tldr:
            lines.extend(["", "## 一句话省流", "", detail.summary_tldr])
        if detail.quality_audit:
            qa = detail.quality_audit
            lvl_label = {"high": "高干货", "normal": "一般参考", "low": "低质软广/水帖", "caution": "存疑/高风险"}.get(
                detail.quality_level or qa.quality_level, "一般参考"
            )
            lines.extend(["", "## AI 鉴真与批判审视", "", f"- **评级**：{lvl_label}（信号分 {qa.signal_score}/5）"])
            if qa.verdict_reason:
                lines.append(f"- **核心定性**：{qa.verdict_reason}")
            if qa.red_flags:
                lines.append(f"- **风险标签**：{' / '.join(qa.red_flags)}")
            if qa.safety_warning:
                lines.append(f"- **安全警示**：{qa.safety_warning}")
            if qa.fact_check:
                lines.append(f"- **真伪核查**：{qa.fact_check}")
            for cp in qa.critical_counterpoints:
                lines.append(f"- **批判视角**：{cp}")

        blocks = (detail.summary_blocks or {}).get("blocks") or []
        for blk in blocks:
            btype = blk.get("type")
            btitle = blk.get("title") or "分块详情"
            lines.extend(["", f"## {btitle}", ""])
            if btype == "key_points":
                for pt in blk.get("items") or []:
                    lines.append(f"- {pt}")
            elif btype == "timeline":
                for entry in blk.get("items") or []:
                    lines.append(f"- **[{entry.get('time_label', '00:00')}]** {entry.get('summary', '')}")
            elif btype == "comments_insight":
                if blk.get("sentiment"):
                    lines.append(f"*评论区氛围：{blk['sentiment']}*\n")
                for c in blk.get("items") or []:
                    lines.append(f"- {c}")
            elif btype == "entities":
                for ent in blk.get("items") or []:
                    lines.append(f"- **{ent.get('label', '')}**：{ent.get('value', '')}")
            elif btype == "note_highlight":
                lines.append(blk.get("content", ""))
            elif btype == "markdown_fallback":
                lines.append(blk.get("markdown", ""))

        if detail.todos:
            lines.extend(["", "## 提取待办", ""])
            for td in detail.todos:
                mark = "x" if td.is_completed else " "
                due = f"（{td.due_hint}）" if td.due_hint else ""
                lines.append(f"- [{mark}] {td.title}{due}")

        return "\n".join(lines).strip() + "\n"
