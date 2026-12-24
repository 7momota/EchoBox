from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite

from app.core.config import Settings
from app.core.read_cache import cached_read
from app.core.db import (
    Database,
    build_fts_match_query,
    build_fts_or_query_from_terms,
    build_fts_relaxed_query,
    extract_search_terms,
    segment_for_fts,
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
    IngestReceiptResponse,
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
    ReviewResponse,
    SemanticSearchHit,
    SemanticSearchResponse,
    SummaryOutput,
    TodoResponse,
)
from app.parsers.media_utils import load_gallery_attachments
from app.parsers.registry import ParserRegistry, extract_first_url
from app.parsers.snapshot_utils import load_offline_snapshot_sync
from app.services.ai_directives import _normalize_directive_dict
from app.services.llm_service import LLMService, summary_to_search_text
from app.services.queue_worker import QueueWorker
from app.services.settings_service import _sanitize_error_detail
from app.services.temporal_resolver import resolve_relative_date, resolve_timezone

from app.services.item_helpers import (
    _apply_quality_scope_filter as _apply_quality_scope_filter,
    _BM25_WEIGHTED as _BM25_WEIGHTED,
    _call_with_optional_kwargs as _call_with_optional_kwargs,
    _escape_like as _escape_like,
    _extract_item_media_paths as _extract_item_media_paths,
    _item_search_text as _item_search_text,
    _item_tags as _item_tags,
    _LIST_ITEM_COLS as _LIST_ITEM_COLS,
    _load_primary_image_b64_sync as _load_primary_image_b64_sync,
    _parse_audit_summary_fast as _parse_audit_summary_fast,
    _parse_quality_audit as _parse_quality_audit,
    _row_to_list_item as _row_to_list_item,
    _stage_uploaded_bytes_sync as _stage_uploaded_bytes_sync,
    _unlink_media_paths_sync as _unlink_media_paths_sync,
)

logger = logging.getLogger(__name__)

_DETAIL_LIGHT_COLS = (
    "id, group_id, connector, source_type, status, degraded_reason, error_message, "
    "raw_url, canonical_url, user_note, media_path, thumb_path, parsed_title, "
    "parsed_meta_json, summary_tldr, summary_blocks_json, category, tags_json, "
    "is_read, is_starred, is_archived, remind_at, last_reviewed_at, quality_level, "
    "signal_score, quality_audit_json, quality_override, completed_at, has_snapshot, "
    "review_count, external_msg_id, created_at, updated_at"
)


def _prepare_search_queries_sync(q: str) -> tuple[list[str], str, str]:
    """Tokenize query off-thread for FTS5 AND / OR + LIKE fallback."""
    return extract_search_terms(q), build_fts_match_query(q), build_fts_relaxed_query(q)


def _coerce_directive_dict(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if hasattr(raw, "model_dump"):
        return _normalize_directive_dict(raw.model_dump())
    if isinstance(raw, dict):
        return _normalize_directive_dict(raw)
    return None


def _resolve_remind_at_from_directive(directive: dict[str, Any] | None, tz_name: str) -> str | None:
    if not directive:
        return None
    hint = str(directive.get("remind_hint") or "").strip()
    if not hint:
        return None
    tz = resolve_timezone(tz_name)
    anchor_date = datetime.now(tz).date()
    resolved = resolve_relative_date(hint, anchor_date)
    if not resolved:
        return None
    try:
        local_dt = datetime.fromisoformat(f"{resolved}T09:00:00").replace(tzinfo=tz)
        return local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None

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
        self._page_cursors: OrderedDict[tuple, tuple[str, str]] = OrderedDict()
        self._inbox_total: tuple[int, int] | None = None
        self._entity_sync_hook: Any = None
        self._batch_entity_sync_hook: Any = None

    def set_entity_sync_hook(self, hook: Any, batch_hook: Any = None) -> None:
        self._batch_entity_sync_hook = batch_hook
        self._entity_sync_hook = hook

    @staticmethod
    async def _lookup_receipt_conn(conn: aiosqlite.Connection, ext_msg_id: str) -> Any:
        cur = await conn.execute(
            """
            SELECT id, status, source_type FROM items WHERE external_msg_id = ?
            UNION ALL
            SELECT i.id, i.status, i.source_type FROM ingest_receipts r
            JOIN items i ON i.id = r.item_id WHERE r.external_msg_id = ?
            LIMIT 1
            """,
            (ext_msg_id, ext_msg_id),
        )
        return await cur.fetchone()

    async def _lookup_receipt_row(self, ext_msg_id: str) -> Any:
        async with self.db.connect() as conn:
            return await self._lookup_receipt_conn(conn, ext_msg_id)

    async def get_receipt(self, external_msg_id: str) -> IngestReceiptResponse:
        """Check whether an external_msg_id has already been recorded."""
        clean_id = (external_msg_id or "").strip()
        if not clean_id:
            return IngestReceiptResponse(found=False, external_msg_id="")
        row = await self._lookup_receipt_row(clean_id)
        if row is None:
            return IngestReceiptResponse(found=False, external_msg_id=clean_id)
        return IngestReceiptResponse(
            found=True,
            external_msg_id=clean_id,
            item_id=row["id"],
            status=row["status"],
            source_type=row["source_type"],
        )

    @staticmethod
    async def _resolve_collection_id(
        conn: aiosqlite.Connection,
        collection_id: str | None,
        directive: dict[str, Any] | None,
    ) -> str | None:
        cid_clean = (collection_id or "").strip()
        if cid_clean:
            c_ok = await conn.execute("SELECT id FROM collections WHERE id = ?", (cid_clean,))
            return cid_clean if await c_ok.fetchone() else None
        hint = str((directive or {}).get("collection_hint") or "").strip()
        if hint:
            c_name = await conn.execute("SELECT id FROM collections WHERE name = ?", (hint,))
            row = await c_name.fetchone()
            if row:
                return str(row["id"])
        return None

    async def _merge_duplicate_in_tx(
        self,
        conn: aiosqlite.Connection,
        payload: IngestPayload,
        canonical_url: str,
        ext_msg_id: str | None,
        *,
        note_seg: str | None = None,
        directive: dict[str, Any] | None = None,
    ) -> tuple[IngestResponse, bool] | None:
        """Called with the writer reservation held; concurrent note appends cannot be lost."""
        dup_cur = await conn.execute(
            """
            SELECT rowid, id, status, source_type, parsed_title, user_note, created_at,
                   summary_tldr, summary_blocks_json, raw_text, category, tags_json
            FROM items
            WHERE canonical_url = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (canonical_url,),
        )
        dup_row = await dup_cur.fetchone()
        if not dup_row:
            return None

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
            dup_rowid = int(dup_row["rowid"])
            fts_cur = await conn.execute(
                "SELECT title_seg, summary_seg, tags_seg FROM items_fts WHERE rowid = ?",
                (dup_rowid,),
            )
            fts_row = await fts_cur.fetchone()
            if fts_row is not None and note_seg is not None:
                merged_sum_seg = f"{fts_row['summary_seg'] or ''} {note_seg}".strip()
                await self.db.write_item_fts(
                    conn,
                    item_id=dup_row["id"],
                    title_seg=fts_row["title_seg"] or "",
                    summary_seg=merged_sum_seg,
                    tags_seg=fts_row["tags_seg"] or "",
                    item_rowid=dup_rowid,
                )
            else:
                tags_list = _item_tags(dup_row["tags_json"])
                await self.db.sync_item_fts(
                    conn,
                    item_id=dup_row["id"],
                    title=dup_row["parsed_title"] or "",
                    summary_text=_item_search_text(dup_row, merged_note),
                    tags_text=" ".join([dup_row["category"] or "", *tags_list]),
                )
            note_appended = True

        resolved_cid = await self._resolve_collection_id(conn, payload.collection_id, directive)
        if resolved_cid:
            await conn.execute(
                "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                (resolved_cid, dup_row["id"], now_dup),
            )
            await conn.execute(
                "UPDATE collections SET updated_at = ? WHERE id = ?",
                (now_dup, resolved_cid),
            )
        if ext_msg_id:
            await conn.execute(
                "INSERT INTO ingest_receipts(external_msg_id, item_id) VALUES (?, ?)",
                (ext_msg_id, dup_row["id"]),
            )
        mutated = bool(note_appended or resolved_cid or ext_msg_id)
        return (
            IngestResponse(
                item_id=dup_row["id"],
                status=dup_row["status"],
                source_type=dup_row["source_type"],
                deduplicated=True,
                existing_title=dup_row["parsed_title"],
                existing_created_at=dup_row["created_at"],
                note_appended=note_appended,
            ),
            mutated,
        )

    async def _merge_duplicate(
        self,
        conn: aiosqlite.Connection,
        payload: IngestPayload,
        canonical_url: str,
        ext_msg_id: str | None,
        *,
        note_seg: str | None = None,
        directive: dict[str, Any] | None = None,
    ) -> IngestResponse | None:
        merged = await self._merge_duplicate_in_tx(
            conn,
            payload,
            canonical_url,
            ext_msg_id,
            note_seg=note_seg,
            directive=directive,
        )
        if merged is None:
            return None
        resp, mutated = merged
        if mutated:
            await conn.commit()
            self.db.bump_version()
        return resp

    def _publish_item_created(
        self,
        *,
        item_id: str,
        source_type: str,
        title: str,
        created_at: str,
        connector: str,
        raw_url: str | None,
    ) -> None:
        if self.event_bus is not None:
            self.event_bus.publish(
                "item_created",
                {
                    "item_id": item_id,
                    "source_type": source_type,
                    "title": title,
                    "created_at": created_at,
                    "connector": connector,
                    "raw_url": raw_url,
                },
            )

    async def ingest(self, payload: IngestPayload, *, priority: int = 0) -> IngestResponse:
        ext_msg_id = (payload.external_msg_id or "").strip() or None
        # Fast replay path BEFORE staging uploaded bytes or running jieba tokenization.
        if ext_msg_id:
            early = await self._lookup_receipt_row(ext_msg_id)
            if early is not None:
                return IngestResponse(
                    item_id=early["id"],
                    status=early["status"],
                    source_type=early["source_type"],
                    deduplicated=True,
                )

        effective_url = payload.raw_url or extract_first_url(payload.raw_text)
        canonical_url = normalize_url(effective_url) if effective_url else None
        source_type = self.parser_registry.detect_source_type(
            url=effective_url,
            raw_text=payload.raw_text,
            explicit_source_type=payload.source_type,
        )

        dedup = bool(canonical_url and not payload.force_duplicate and not payload.media_bytes)
        directive = _coerce_directive_dict(payload.ai_directive)
        remind_at = _resolve_remind_at_from_directive(directive, self.settings.tz)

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

        incoming_note = (payload.user_note or "").strip()
        try:
            # Pre-tokenize FTS fields off-thread BEFORE opening the SQLite write transaction
            title_seg, summary_seg, tags_seg = await self.db.prepare_fts_segments(
                initial_title,
                "\n".join(filter(None, (payload.raw_text, payload.user_note))),
                source_type,
            )
            note_seg: str | None = None
            if dedup and payload.append_note_on_duplicate and incoming_note:
                note_seg = await asyncio.to_thread(segment_for_fts, incoming_note)

            duplicate_resp: IngestResponse | None = None
            replay_resp: IngestResponse | None = None
            async with self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                if ext_msg_id:
                    existing = await self._lookup_receipt_conn(conn, ext_msg_id)
                    if existing:
                        await conn.rollback()
                        replay_resp = IngestResponse(
                            item_id=existing["id"],
                            status=existing["status"],
                            source_type=existing["source_type"],
                            deduplicated=True,
                        )
                if replay_resp is None and dedup and canonical_url:
                    duplicate_resp = await self._merge_duplicate(
                        conn,
                        payload,
                        canonical_url,
                        ext_msg_id,
                        note_seg=note_seg,
                        directive=directive,
                    )
                if replay_resp is None and duplicate_resp is None:
                    ins_cur = await conn.execute(
                        """
                        INSERT INTO items (
                            id, connector, source_type, status, raw_url, canonical_url, raw_text,
                            user_note, media_path, parsed_title, parsed_meta_json, remind_at,
                            external_msg_id, created_at, updated_at, dedup_primary
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            remind_at,
                            ext_msg_id,
                            now,
                            now,
                            int(dedup),
                        ),
                    )
                    resolved_cid = await self._resolve_collection_id(
                        conn, payload.collection_id, directive
                    )
                    if resolved_cid:
                        await conn.execute(
                            "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) "
                            "VALUES (?, ?, ?)",
                            (resolved_cid, item_id, now),
                        )
                        await conn.execute(
                            "UPDATE collections SET updated_at = ? WHERE id = ?",
                            (now, resolved_cid),
                        )
                    if directive is not None:
                        await conn.execute(
                            """
                            INSERT OR REPLACE INTO item_ai_directives
                                (item_id, directive_json, created_at, updated_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (item_id, json.dumps(directive, ensure_ascii=False), now, now),
                        )
                    await self.db.write_item_fts(
                        conn,
                        item_id=item_id,
                        title_seg=title_seg,
                        summary_seg=summary_seg,
                        tags_seg=tags_seg,
                        item_rowid=ins_cur.lastrowid,
                    )
                    await conn.commit()

            if replay_resp is not None:
                if staged_rel:
                    await asyncio.to_thread(
                        _unlink_media_paths_sync, self.settings.media_path, [staged_rel], logger
                    )
                return replay_resp
            if duplicate_resp is not None:
                return duplicate_resp
            self.db.bump_version()
        except Exception:
            if staged_rel:
                await asyncio.to_thread(
                    _unlink_media_paths_sync, self.settings.media_path, [staged_rel], logger
                )
            raise

        await self.queue_worker.enqueue(
            item_id=item_id,
            reparse=True,
            media_bytes=None if staged_rel else payload.media_bytes,
            priority=priority,
        )
        self._publish_item_created(
            item_id=item_id,
            source_type=source_type,
            title=initial_title,
            created_at=now,
            connector=payload.connector,
            raw_url=canonical_url or effective_url,
        )
        return IngestResponse(item_id=item_id, status=ItemStatus.PENDING, source_type=source_type)

    async def ingest_batch(
        self,
        payloads: list[IngestPayload],
        priority: int = 0,
    ) -> list[IngestResponse]:
        """Atomically ingest 1..10 payloads in a single BEGIN IMMEDIATE transaction."""
        if not payloads:
            return []
        if len(payloads) == 1:
            return [await self.ingest(payloads[0], priority=priority)]

        ext_ids = [((p.external_msg_id or "").strip() or None) for p in payloads]
        uniq_ext = list(dict.fromkeys(eid for eid in ext_ids if eid))
        early_hits: dict[str, dict[str, str]] = {}
        if uniq_ext:
            ph = ",".join("?" for _ in uniq_ext)
            async with self.db.connect() as conn:
                r1 = await conn.execute_fetchall(
                    f"SELECT external_msg_id, id, status, source_type FROM items "
                    f"WHERE external_msg_id IN ({ph})",
                    uniq_ext,
                )
                for r in r1:
                    early_hits[r["external_msg_id"]] = {
                        "id": r["id"],
                        "status": r["status"],
                        "source_type": r["source_type"],
                    }
                missing_ext = [eid for eid in uniq_ext if eid not in early_hits]
                if missing_ext:
                    mph = ",".join("?" for _ in missing_ext)
                    r2 = await conn.execute_fetchall(
                        f"""
                        SELECT r.external_msg_id, i.id, i.status, i.source_type
                        FROM ingest_receipts r
                        JOIN items i ON i.id = r.item_id
                        WHERE r.external_msg_id IN ({mph})
                        """,
                        missing_ext,
                    )
                    for r in r2:
                        early_hits[r["external_msg_id"]] = {
                            "id": r["id"],
                            "status": r["status"],
                            "source_type": r["source_type"],
                        }

        results: list[IngestResponse | None] = [None] * len(payloads)
        work_items: list[dict[str, Any]] = []
        staged_all: list[str] = []

        try:
            for idx, payload in enumerate(payloads):
                ext_msg_id = ext_ids[idx]
                if ext_msg_id and ext_msg_id in early_hits:
                    hit = early_hits[ext_msg_id]
                    results[idx] = IngestResponse(
                        item_id=hit["id"],
                        status=hit["status"],
                        source_type=hit["source_type"],
                        deduplicated=True,
                    )
                    continue

                effective_url = payload.raw_url or extract_first_url(payload.raw_text)
                canonical_url = normalize_url(effective_url) if effective_url else None
                source_type = self.parser_registry.detect_source_type(
                    url=effective_url,
                    raw_text=payload.raw_text,
                    explicit_source_type=payload.source_type,
                )
                dedup = bool(canonical_url and not payload.force_duplicate and not payload.media_bytes)
                directive = _coerce_directive_dict(payload.ai_directive)
                remind_at = _resolve_remind_at_from_directive(directive, self.settings.tz)
                item_id = new_id()
                now = utc_now_iso()
                initial_title = (
                    (payload.extra_meta or {}).get("card_title")
                    or (payload.user_note[:36] if payload.user_note else None)
                    or (payload.raw_text.splitlines()[0][:36] if payload.raw_text else None)
                    or effective_url
                    or "处理中..."
                )
                staged_rel: str | None = None
                if payload.media_bytes:
                    staged_rel = await asyncio.to_thread(
                        _stage_uploaded_bytes_sync,
                        self.settings.media_path,
                        item_id,
                        payload.media_bytes,
                        payload.media_filename or (payload.extra_meta or {}).get("filename"),
                    )
                    staged_all.append(staged_rel)

                work_items.append(
                    {
                        "idx": idx,
                        "payload": payload,
                        "ext_msg_id": ext_msg_id,
                        "effective_url": effective_url,
                        "canonical_url": canonical_url,
                        "source_type": source_type,
                        "dedup": dedup,
                        "directive": directive,
                        "remind_at": remind_at,
                        "item_id": item_id,
                        "now": now,
                        "initial_title": initial_title,
                        "staged_rel": staged_rel,
                    }
                )

            if work_items:
                def _prep_batch_fts() -> list[tuple[str, str, str, str | None]]:
                    out: list[tuple[str, str, str, str | None]] = []
                    for w in work_items:
                        p = w["payload"]
                        t_seg = segment_for_fts(w["initial_title"])
                        s_seg = segment_for_fts("\n".join(filter(None, (p.raw_text, p.user_note))))
                        g_seg = segment_for_fts(w["source_type"])
                        inc_note = (p.user_note or "").strip()
                        n_seg = (
                            segment_for_fts(inc_note)
                            if (w["dedup"] and p.append_note_on_duplicate and inc_note)
                            else None
                        )
                        out.append((t_seg, s_seg, g_seg, n_seg))
                    return out

                fts_prepared = await asyncio.to_thread(_prep_batch_fts)
                mutated = False
                cleanup_staged: list[str] = []
                to_enqueue: list[dict[str, Any]] = []

                async with self.db.connect() as conn:
                    await conn.execute("BEGIN IMMEDIATE")
                    for w, (t_seg, s_seg, g_seg, n_seg) in zip(work_items, fts_prepared, strict=True):
                        idx = w["idx"]
                        ext_msg_id = w["ext_msg_id"]
                        if ext_msg_id:
                            existing = await self._lookup_receipt_conn(conn, ext_msg_id)
                            if existing:
                                results[idx] = IngestResponse(
                                    item_id=existing["id"],
                                    status=existing["status"],
                                    source_type=existing["source_type"],
                                    deduplicated=True,
                                )
                                if w["staged_rel"]:
                                    cleanup_staged.append(w["staged_rel"])
                                continue
                        if w["dedup"] and w["canonical_url"]:
                            merged = await self._merge_duplicate_in_tx(
                                conn,
                                w["payload"],
                                w["canonical_url"],
                                ext_msg_id,
                                note_seg=n_seg,
                                directive=w["directive"],
                            )
                            if merged is not None:
                                dup_resp, did_mut = merged
                                results[idx] = dup_resp
                                if did_mut:
                                    mutated = True
                                if w["staged_rel"]:
                                    cleanup_staged.append(w["staged_rel"])
                                continue

                        p = w["payload"]
                        now = w["now"]
                        item_id = w["item_id"]
                        ins_cur = await conn.execute(
                            """
                            INSERT INTO items (
                                id, connector, source_type, status, raw_url, canonical_url, raw_text,
                                user_note, media_path, parsed_title, parsed_meta_json, remind_at,
                                external_msg_id, created_at, updated_at, dedup_primary
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                item_id,
                                p.connector,
                                w["source_type"],
                                ItemStatus.PENDING,
                                w["effective_url"],
                                w["canonical_url"],
                                p.raw_text,
                                p.user_note,
                                w["staged_rel"],
                                w["initial_title"],
                                json.dumps(p.extra_meta or {}, ensure_ascii=False),
                                w["remind_at"],
                                ext_msg_id,
                                now,
                                now,
                                int(w["dedup"]),
                            ),
                        )
                        resolved_cid = await self._resolve_collection_id(
                            conn, p.collection_id, w["directive"]
                        )
                        if resolved_cid:
                            await conn.execute(
                                "INSERT OR IGNORE INTO collection_items "
                                "(collection_id, item_id, added_at) VALUES (?, ?, ?)",
                                (resolved_cid, item_id, now),
                            )
                            await conn.execute(
                                "UPDATE collections SET updated_at = ? WHERE id = ?",
                                (now, resolved_cid),
                            )
                        if w["directive"] is not None:
                            await conn.execute(
                                """
                                INSERT OR REPLACE INTO item_ai_directives
                                    (item_id, directive_json, created_at, updated_at)
                                VALUES (?, ?, ?, ?)
                                """,
                                (item_id, json.dumps(w["directive"], ensure_ascii=False), now, now),
                            )
                        await self.db.write_item_fts(
                            conn,
                            item_id=item_id,
                            title_seg=t_seg,
                            summary_seg=s_seg,
                            tags_seg=g_seg,
                            item_rowid=ins_cur.lastrowid,
                        )
                        mutated = True
                        results[idx] = IngestResponse(
                            item_id=item_id,
                            status=ItemStatus.PENDING,
                            source_type=w["source_type"],
                        )
                        to_enqueue.append(w)

                    if mutated:
                        await conn.commit()
                    else:
                        await conn.rollback()

                if cleanup_staged:
                    await asyncio.to_thread(
                        _unlink_media_paths_sync, self.settings.media_path, cleanup_staged, logger
                    )
                if mutated:
                    self.db.bump_version()
                for w in to_enqueue:
                    p = w["payload"]
                    await self.queue_worker.enqueue(
                        item_id=w["item_id"],
                        reparse=True,
                        media_bytes=None if w["staged_rel"] else p.media_bytes,
                        priority=priority,
                    )
                    self._publish_item_created(
                        item_id=w["item_id"],
                        source_type=w["source_type"],
                        title=w["initial_title"],
                        created_at=w["now"],
                        connector=p.connector,
                        raw_url=w["canonical_url"] or w["effective_url"],
                    )
        except Exception:
            if staged_all:
                await asyncio.to_thread(
                    _unlink_media_paths_sync, self.settings.media_path, staged_all, logger
                )
            raise

        return [r for r in results if r is not None]

    @cached_read(48, http_route="list_items")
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
        use_tag_order = bool(clean_tag and not query and is_archived is not None)
        order_by = "t.created_at DESC, t.item_id DESC" if use_tag_order else "i.created_at DESC, i.id DESC"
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
        if collection_id:
            from_join += " INNER JOIN collection_items ci ON ci.item_id = i.id"
            where.append("ci.collection_id = ?")
            params.append(collection_id)

        async with self.db.connect() as conn:
            if query:
                return await self._search_page(conn, from_join, where, params, query, page, page_size)

            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            total = await self._count_items_fast(
                conn,
                from_join=from_join,
                where_sql=where_sql,
                params=params,
                source_type=source_type,
                category=category,
                clean_tag=clean_tag,
                status=status,
                is_archived=is_archived,
                is_starred=is_starred,
                is_read=is_read,
                collection_id=collection_id,
                quality_scope=quality_scope,
                tag_count_only=bool(tag_count_only),
            )
            stamp = self.db.read_stamp_sync()
            scope = (stamp, from_join, where_sql, tuple(params), page_size)
            seek = self._page_cursors.get((scope, page - 1)) if stamp else None
            if seek:
                seek_expr = (
                    "(t.created_at, t.item_id) < (?, ?)"
                    if use_tag_order
                    else "(i.created_at, i.id) < (?, ?)"
                )
                where_sql += (" AND " if where_sql else "WHERE ") + seek_expr
                params.extend(seek)
            rows = await conn.execute_fetchall(
                f"SELECT {_LIST_ITEM_COLS} {from_join} {where_sql} ORDER BY {order_by} LIMIT ?"
                + ("" if seek else " OFFSET ?"),
                [*params, page_size] if seek else [*params, page_size, offset],
            )
            if (
                stamp
                and len(rows) == page_size
                and stamp == self.db.read_stamp_sync()
                and len(str(scope)) <= 2048
            ):
                key = (scope, page)
                self._page_cursors[key] = (rows[-1]["created_at"], rows[-1]["id"])
                self._page_cursors.move_to_end(key)
                if len(self._page_cursors) > 256:
                    self._page_cursors.popitem(last=False)

        return ItemListResponse(
            items=[_row_to_list_item(r) for r in rows], total=total, page=page, page_size=page_size
        )

    async def _count_items_fast(
        self,
        conn: aiosqlite.Connection,
        *,
        from_join: str,
        where_sql: str,
        params: list[Any],
        source_type: str | None,
        category: str | None,
        clean_tag: str,
        status: str | None,
        is_archived: bool | None,
        is_starred: bool | None,
        is_read: bool | None,
        collection_id: str | None,
        quality_scope: str | None,
        tag_count_only: bool,
    ) -> int:
        """O(1) counts from materialized summary tables for inbox & single-facet active filters."""
        norm_scope = (quality_scope or "").strip().lower()
        has_source = bool(source_type and source_type != "all")
        no_extra = (
            status is None
            and is_starred is None
            and is_read is None
            and not collection_id
        )
        if is_archived is False and no_extra:
            if not has_source and not category and not clean_tag:
                if norm_scope in ("", "all"):
                    cur = await conn.execute("SELECT COALESCE(SUM(total), 0) FROM platform_counts")
                    return int((await cur.fetchone())[0])
                if norm_scope == "trusted":
                    cur = await conn.execute(
                        "SELECT COALESCE(SUM(total - low_c - caution_c), 0) FROM platform_counts"
                    )
                    return int((await cur.fetchone())[0])
                if norm_scope == "quarantine":
                    cur = await conn.execute(
                        "SELECT low_cnt + caution_cnt FROM facet_quality_counts WHERE id = 1"
                    )
                    row = await cur.fetchone()
                    return int(row[0]) if row else 0
                if norm_scope == "low":
                    cur = await conn.execute("SELECT low_cnt FROM facet_quality_counts WHERE id = 1")
                    row = await cur.fetchone()
                    return int(row[0]) if row else 0
                if norm_scope == "caution":
                    cur = await conn.execute("SELECT caution_cnt FROM facet_quality_counts WHERE id = 1")
                    row = await cur.fetchone()
                    return int(row[0]) if row else 0
                if norm_scope == "high":
                    cur = await conn.execute("SELECT COALESCE(SUM(high_c), 0) FROM platform_counts")
                    return int((await cur.fetchone())[0])
                if norm_scope == "normal":
                    cur = await conn.execute("SELECT COALESCE(SUM(normal_c), 0) FROM platform_counts")
                    return int((await cur.fetchone())[0])
            elif has_source and not category and not clean_tag:
                cur = await conn.execute(
                    "SELECT total, high_c, normal_c, low_c, caution_c FROM platform_counts WHERE st = ?",
                    (source_type,),
                )
                row = await cur.fetchone()
                if not row:
                    return 0
                if norm_scope in ("", "all"):
                    return int(row["total"])
                if norm_scope == "trusted":
                    return int(row["total"] - row["low_c"] - row["caution_c"])
                if norm_scope == "quarantine":
                    return int(row["low_c"] + row["caution_c"])
                if norm_scope == "high":
                    return int(row["high_c"])
                if norm_scope == "normal":
                    return int(row["normal_c"])
                if norm_scope == "low":
                    return int(row["low_c"])
                if norm_scope == "caution":
                    return int(row["caution_c"])
            elif (
                category
                and category == category.strip()
                and category != "未分类"
                and not has_source
                and not clean_tag
                and norm_scope in ("", "all")
            ):
                cur = await conn.execute(
                    "SELECT cnt FROM facet_category_counts WHERE category = ?",
                    (category,),
                )
                row = await cur.fetchone()
                return int(row[0]) if row else 0
            elif clean_tag and not has_source and not category and norm_scope in ("", "all"):
                cur = await conn.execute(
                    "SELECT cnt FROM facet_tag_counts WHERE tag_name = ?",
                    (clean_tag,),
                )
                row = await cur.fetchone()
                return int(row[0]) if row else 0

        if tag_count_only:
            count_cur = await conn.execute(
                "SELECT COUNT(*) FROM item_tags WHERE tag = ? AND is_archived = ?",
                (clean_tag, int(bool(is_archived))),
            )
            return int((await count_cur.fetchone())[0])

        count_cur = await conn.execute(f"SELECT COUNT(*) {from_join} {where_sql}", params)
        return int((await count_cur.fetchone())[0])

    async def _search_page(
        self, conn: aiosqlite.Connection, from_join: str, where: list[str], params: list[Any],
        q: str, page: int, page_size: int,
    ) -> ItemListResponse:
        offset = (page - 1) * page_size
        # Database.init repairs rowids. Joining by rowid lets FTS5 skip reading
        # large stored text columns (including UNINDEXED item_id) for each hit.
        search_terms, fts_query, fts_relaxed = await asyncio.to_thread(_prepare_search_queries_sync, q)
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

                params_or = list(params) + [fts_relaxed]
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
        fts_or_q = await asyncio.to_thread(build_fts_relaxed_query, query)
        cand_cols = (
            "i.id, i.source_type, i.parsed_title, i.category, i.tags_json, "
            "i.summary_tldr, i.user_note, i.created_at, i.signal_score, "
            "SUBSTR(COALESCE(i.raw_text, ''), 1, 200) AS raw_text_preview"
        )

        # Hybrid FTS top-45 + latest-40 pre-filter (capped at 85 high-signal candidates)
        fts_rows: list[Any] = []
        async with self.db.connect() as conn:
            if fts_or_q:
                where_fts_pre = " AND ".join([*where, "items_fts MATCH ?"])
                fts_cur = await conn.execute(
                    f"""
                    SELECT {cand_cols}
                    {from_join}
                    INNER JOIN items_fts ON items_fts.rowid = i.rowid
                    WHERE {where_fts_pre}
                    ORDER BY {_BM25_WEIGHTED}, COALESCE(i.signal_score, 3) DESC, i.created_at DESC
                    LIMIT 45
                    """,
                    [*params, fts_or_q],
                )
                fts_rows = list(await fts_cur.fetchall())

            recent_budget = max(40, 85 - len(fts_rows))
            rec_cur = await conn.execute(
                f"""
                SELECT {cand_cols}
                {from_join}
                {where_sql}
                ORDER BY i.created_at DESC, i.id DESC
                LIMIT ?
                """,
                [*params, recent_budget + 1],
            )
            recent_fetched = list(await rec_cur.fetchall())

        has_more_pool = len(recent_fetched) > recent_budget or len(fts_rows) >= 45
        candidate_rows: list[Any] = []
        cand_id_set: set[str] = set()
        for r in [*fts_rows, *recent_fetched[:recent_budget]]:
            iid = r["id"]
            if iid not in cand_id_set:
                cand_id_set.add(iid)
                candidate_rows.append(r)
            if len(candidate_rows) >= 85:
                break

        if not candidate_rows:
            return SemanticSearchResponse(query=query, used_ai=True, expanded_terms=[], hits=[])

        compact_candidates = [
            {
                "id": r["id"],
                "src": r["source_type"],
                "t": (r["parsed_title"] or "")[:80],
                "c": r["category"] or "未分类",
                "g": _item_tags(r["tags_json"])[:6],
                "s": (r["summary_tldr"] or r["raw_text_preview"] or "")[:140],
                "n": (r["user_note"] or "")[:60],
                "dt": (r["created_at"] or "")[:10],
                "sig": r["signal_score"],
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
            logger.warning(
                "AI semantic search failed (%s), falling back to local generalized search",
                type(exc).__name__,
            )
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
            fb_terms = await asyncio.to_thread(extract_search_terms, query)
            return SemanticSearchResponse(
                query=query,
                used_ai=False,
                expanded_terms=fb_terms,
                hits=[
                    SemanticSearchHit(item=it, score=60, reason="本地泛化关键词命中")
                    for it in local.items
                ],
                fallback_note=(
                    f"AI 语义搜暂不可用，已自动回退为本地泛化搜索（{_sanitize_error_detail(exc)}）"
                ),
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

        # If archive has older items outside the 85-candidate window, rescue via AI-expanded FTS5 OR
        if has_more_pool and len(hits) < limit and expanded_terms:
            fts_or = await asyncio.to_thread(build_fts_or_query_from_terms, [query, *expanded_terms])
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

    @cached_read(24, http_route="get_item")
    async def get_detail(self, item_id: str, include_content: bool = True) -> ItemDetail | None:
        select_cols = "*" if include_content else _DETAIL_LIGHT_COLS
        async with self.db.connect() as conn:
            cur = await conn.execute(f"SELECT {select_cols} FROM items WHERE id = ?", (item_id,))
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

            dir_cur = await conn.execute(
                "SELECT directive_json FROM item_ai_directives WHERE item_id = ?",
                (item_id,),
            )
            dir_row = await dir_cur.fetchone()
            ai_directive: dict[str, Any] | None = None
            if dir_row and dir_row["directive_json"]:
                try:
                    parsed_dir = json.loads(dir_row["directive_json"])
                    if isinstance(parsed_dir, dict):
                        ai_directive = parsed_dir
                except (ValueError, TypeError):
                    ai_directive = None

            lens_cur = await conn.execute(
                """
                SELECT DISTINCT lens FROM item_ai_results
                WHERE item_id = ? AND result_kind IN ('perspective', 'summary')
                  AND status = 'completed'
                ORDER BY lens ASC
                """,
                (item_id,),
            )
            available_lenses = [r["lens"] for r in await lens_cur.fetchall() if r["lens"]]

            # O(log N) related items via materialized item_entities + entity_rank (zero jieba/FTS5)
            tags_list = _item_tags(row["tags_json"])
            related_rows: list[Any] = []
            try:
                rel_cur = await conn.execute(
                    f"""
                    WITH my_ent AS (
                        SELECT entity_key, weight
                        FROM item_entities
                        WHERE item_id = ?
                        ORDER BY weight DESC, entity_key ASC
                        LIMIT 8
                    ),
                    cands AS (
                        SELECT m.weight, j.value AS item_id
                        FROM my_ent m, json_each((
                            SELECT json_group_array(item_id) FROM (
                                SELECT item_id FROM entity_rank
                                WHERE entity_key = m.entity_key AND item_id != ?
                                ORDER BY score DESC, created_at DESC, item_id
                                LIMIT 24
                            )
                        )) j
                    ),
                    ranked AS (
                        SELECT item_id, SUM(weight) AS rel_score, COUNT(*) AS shared_cnt
                        FROM cands
                        GROUP BY item_id
                        ORDER BY rel_score DESC, shared_cnt DESC
                        LIMIT 3
                    )
                    SELECT {_LIST_ITEM_COLS}
                    FROM ranked r
                    JOIN items i ON i.id = r.item_id
                    WHERE i.is_archived = 0
                    ORDER BY r.rel_score DESC, i.created_at DESC, i.id DESC
                    LIMIT 3
                    """,
                    (item_id, item_id),
                )
                related_rows = list(await rel_cur.fetchall())
                if not related_rows and row["category"]:
                    fb_cur = await conn.execute(
                        f"""
                        SELECT {_LIST_ITEM_COLS}
                        FROM items i
                        WHERE i.category = ? AND i.is_archived = 0 AND i.id != ?
                        ORDER BY i.created_at DESC, i.id DESC
                        LIMIT 3
                        """,
                        (row["category"], item_id),
                    )
                    related_rows = list(await fb_cur.fetchall())
            except Exception as exc:
                logger.debug("Related items query skipped for %s: %s", item_id, exc)

        keys = row.keys()
        parsed_meta_dict = json.loads(row["parsed_meta_json"] or "{}")
        snap_path = parsed_meta_dict.get("snapshot_path") if isinstance(parsed_meta_dict, dict) else None
        quality_audit = _parse_quality_audit(
            row["quality_audit_json"] if "quality_audit_json" in keys else None
        )
        todos = [
            TodoResponse(
                id=t["id"],
                is_manual=bool(t["is_manual"]) if "is_manual" in t.keys() else False,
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
            ai_directive=ai_directive,
            available_lenses=available_lenses,
            group_id=row["group_id"],
            raw_text=row["raw_text"] if include_content else None,
            media_path=row["media_path"],
            snapshot_path=snap_path,
            parsed_content=row["parsed_content"] if include_content else None,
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
        self.db.bump_version()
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
            # Only attach row["media_path"] when the item is genuinely an image (never send PDF/DOCX!)
            if source_type == "image" and row["media_path"]:
                try:
                    loaded = await asyncio.to_thread(
                        _load_primary_image_b64_sync,
                        self.settings.media_path,
                        row["media_path"],
                        _IMAGE_MIME_BY_EXT,
                    )
                    if loaded is not None:
                        b64_data, mime = loaded
                        attachments.append(
                            ImageAttachment(
                                base64_data=b64_data,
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

        quality_audit_obj = _parse_quality_audit(
            row["quality_audit_json"] if "quality_audit_json" in row.keys() else None
        )
        quality_audit_dict: dict[str, Any] | None = None
        if quality_audit_obj is not None:
            quality_audit_dict = quality_audit_obj.model_dump()
            if "quality_level" in row.keys() and row["quality_level"]:
                quality_audit_dict["quality_level"] = row["quality_level"]

        history = [{"role": r["role"], "content": r["content"]} for r in hist_rows]
        reply_text, used_vision = await _call_with_optional_kwargs(
            self.llm_service.chat_with_item,
            item_context_text=item_context_text,
            history=history,
            user_message=question,
            images=attachments,
            item_id=item_id,
            quality_audit=quality_audit_dict,
        )

        user_id = new_id()
        user_ts = utc_now_iso()
        asst_id = new_id()
        asst_ts = utc_now_iso()

        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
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
        self.db.bump_version()

        return ItemChatResponse(
            user_message=ItemChatMessage(
                id=user_id, item_id=item_id, role="user", content=question, created_at=user_ts
            ),
            assistant_message=ItemChatMessage(
                id=asst_id, item_id=item_id, role="assistant", content=reply_text, created_at=asst_ts
            ),
            used_vision=used_vision,
        )

    async def _hydrate_cited_items(
        self,
        item_ids: list[str],
        *,
        preserve_deleted: bool = True,
    ) -> list[KbCitedItem]:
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
            elif preserve_deleted:
                cited.append(
                    KbCitedItem(
                        id="",
                        title="（该收藏已删除）",
                        source_type="text",
                        category="已删除",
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

        # Load latest 20 KB messages first so short follow-ups carry prior user context during retrieval
        async with self.db.connect() as conn:
            hist_cur = await conn.execute(
                "SELECT role, content FROM kb_chats ORDER BY created_at DESC, id DESC LIMIT 20"
            )
            history = [
                {"role": r["role"], "content": r["content"]}
                for r in reversed(await hist_cur.fetchall())
            ]

        retrieval_query = question
        if len(question) <= 24 and history:
            prev_user = next(
                (
                    h["content"].strip()
                    for h in reversed(history)
                    if h.get("role") == "user" and h.get("content", "").strip()
                ),
                "",
            )
            if prev_user and prev_user != question:
                retrieval_query = f"{prev_user[:120]} {question}"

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
                q=retrieval_query,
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
                audit_obj = _parse_quality_audit(
                    r["quality_audit_json"] if "quality_audit_json" in r.keys() else None
                )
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
        clean_title: str | None = None
        if payload.parsed_title is not None:
            ct = payload.parsed_title.strip()
            if ct:
                clean_title = ct
                updates.append("parsed_title = ?")
                params.append(clean_title)
        if payload.user_note is not None:
            updates.append("user_note = ?")
            params.append(payload.user_note.strip())
        clean_cat: str | None = None
        if payload.category is not None:
            clean_cat = payload.category.strip() or "未分类"
            updates.append("category = ?")
            params.append(clean_cat)
        clean_tags: list[str] | None = None
        if payload.tags is not None:
            clean_tags = []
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
                x is not None for x in (clean_title, payload.user_note, payload.category, payload.tags)
            )
            needs_entity_sync = any(x is not None for x in (payload.category, payload.tags))
            fts_select_sql = (
                "SELECT rowid, parsed_title, summary_tldr, raw_text, summary_blocks_json, "
                "user_note, category, tags_json, updated_at FROM items WHERE id = ?"
            )
            if needs_fts_sync:
                # Pre-tokenize FTS off-thread OUTSIDE BEGIN IMMEDIATE, verifying CAS inside the lock.
                for attempt in range(5):
                    async with self.db.connect() as conn:
                        pre_cur = await conn.execute(fts_select_sql, (item_id,))
                        pre_row = await pre_cur.fetchone()
                        if not pre_row:
                            return None
                        eff_title = (
                            clean_title if clean_title is not None else (pre_row["parsed_title"] or "")
                        )
                        eff_note = (
                            payload.user_note.strip()
                            if payload.user_note is not None
                            else pre_row["user_note"]
                        )
                        eff_cat = (
                            clean_cat if clean_cat is not None else (pre_row["category"] or "")
                        )
                        eff_tags = (
                            clean_tags
                            if clean_tags is not None
                            else _item_tags(pre_row["tags_json"])
                        )
                        title_seg, summary_seg, tags_seg = await self.db.prepare_fts_segments(
                            eff_title,
                            _item_search_text(pre_row, eff_note),
                            " ".join([eff_cat, *eff_tags]),
                        )
                        await conn.execute("BEGIN IMMEDIATE")
                        chk_cur = await conn.execute(fts_select_sql, (item_id,))
                        chk_row = await chk_cur.fetchone()
                        if not chk_row:
                            await conn.rollback()
                            return None
                        if tuple(chk_row) != tuple(pre_row) and attempt < 4:
                            await conn.rollback()
                            continue
                        if tuple(chk_row) != tuple(pre_row):
                            eff_title = (
                                clean_title if clean_title is not None else (chk_row["parsed_title"] or "")
                            )
                            eff_note = (
                                payload.user_note.strip()
                                if payload.user_note is not None
                                else chk_row["user_note"]
                            )
                            eff_cat = (
                                clean_cat if clean_cat is not None else (chk_row["category"] or "")
                            )
                            eff_tags = (
                                clean_tags
                                if clean_tags is not None
                                else _item_tags(chk_row["tags_json"])
                            )
                            title_seg, summary_seg, tags_seg = await self.db.prepare_fts_segments(
                                eff_title,
                                _item_search_text(chk_row, eff_note),
                                " ".join([eff_cat, *eff_tags]),
                            )
                        await conn.execute(
                            f"UPDATE items SET {', '.join(updates)} WHERE id = ?",
                            params,
                        )
                        if payload.quality_level in ("low", "caution"):
                            await conn.execute(
                                "DELETE FROM todos WHERE item_id = ? AND is_completed = 0 AND is_manual = 0",
                                (item_id,),
                            )
                        await self.db.write_item_fts(
                            conn,
                            item_id=item_id,
                            title_seg=title_seg,
                            summary_seg=summary_seg,
                            tags_seg=tags_seg,
                            item_rowid=int(chk_row["rowid"]),
                        )
                        await conn.commit()
                        break
            else:
                async with self.db.connect() as conn:
                    await conn.execute("BEGIN IMMEDIATE")
                    cur = await conn.execute(
                        f"UPDATE items SET {', '.join(updates)} WHERE id = ?",
                        params,
                    )
                    if cur.rowcount == 0:
                        await conn.rollback()
                        return None
                    if payload.quality_level in ("low", "caution"):
                        await conn.execute(
                            "DELETE FROM todos WHERE item_id = ? AND is_completed = 0 AND is_manual = 0",
                            (item_id,),
                        )
                    await conn.commit()

            if needs_entity_sync and self._entity_sync_hook is not None:
                try:
                    await self._entity_sync_hook(item_id)
                except Exception as exc:
                    logger.debug("Entity sync hook failed on update_item(%s): %s", item_id, exc)
            self.db.bump_version()

        return await self.get_detail(item_id)

    @cached_read(1, http_route="get_item_facets")
    async def get_facets(self) -> ItemFacetsResponse:
        """Aggregate active categories, tags, and quarantine/audit counts in SQL with version cache."""
        async with self.db.connect() as conn:
            # One snapshot and one round trip for the three ranked sets.
            rows = await conn.execute_fetchall("""
                SELECT 0 AS kind, NULL AS name, caution_cnt, low_cnt, unaudited_cnt
                FROM facet_quality_counts WHERE id=1
                UNION ALL
                SELECT 1, category, cnt, 0, 0 FROM (
                    SELECT category, cnt FROM facet_category_counts ORDER BY cnt DESC, category LIMIT 24
                )
                UNION ALL
                SELECT 2, tag_name, cnt, 0, 0 FROM (
                    SELECT tag_name, cnt FROM facet_tag_counts ORDER BY cnt DESC, tag_name LIMIT 40
                )
            """)
            _, _, caution_count, low_count, unaudited_count = rows[0]
            cats, tags = [], []
            for kind, name, count, _, _ in rows[1:]:
                (cats if kind == 1 else tags).append(FacetEntry(name=name, count=count))

        res = ItemFacetsResponse(
            categories=cats,
            tags=tags,
            quarantine_count=caution_count + low_count,
            caution_count=caution_count,
            low_count=low_count,
            unaudited_count=unaudited_count,
        )
        return res

    @cached_read(6, http_route="get_review_items", clock=lambda s: datetime.now(timezone.utc).strftime("%Y%m%d%H%M"),
                 bypass=lambda limit=3, refresh=False: refresh)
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
                """
                SELECT id, created_at, last_reviewed_at, signal_score, review_count, is_starred, is_read
                FROM items i WHERE i.is_archived = 0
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
            picks = await self.get_cards([r["id"] for _, r in scored[:limit]])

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

    @cached_read(16, http_route="get_item_snapshot")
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

    async def _batch_add_tag(self, conn, ids: list[str], tag: str, now: str) -> list[str]:
        ph = ",".join("?" for _ in ids)
        sql = f"""SELECT rowid, id, parsed_title, summary_tldr, raw_text, summary_blocks_json,
                        user_note, category, tags_json FROM items WHERE id IN ({ph}) ORDER BY id"""

        def prepare(rows):
            updates, documents = [], []
            for row in rows:
                tags = _item_tags(row["tags_json"])
                if tag in tags or len(tags) >= 16:
                    continue
                tags.append(tag)
                updates.append((json.dumps(tags, ensure_ascii=False), now, row["id"]))
                documents.append((
                    row["rowid"], row["id"], segment_for_fts(row["parsed_title"]),
                    segment_for_fts(_item_search_text(row, row["user_note"])),
                    segment_for_fts(" ".join([row["category"] or "", *tags])),
                ))
            return updates, documents

        # Check only the affected inputs under the lock. Background writes to
        # unrelated items must not starve the batch.
        while True:
            rows = await conn.execute_fetchall(sql, ids)
            updates, documents = await asyncio.to_thread(prepare, rows)
            if not updates:
                return []
            await conn.execute("BEGIN IMMEDIATE")
            if rows == await conn.execute_fetchall(sql, ids):
                break
            await conn.rollback()
        await conn.executemany("UPDATE items SET tags_json=?, updated_at=? WHERE id=?", updates)
        await conn.executemany("DELETE FROM items_fts WHERE rowid=?", [(r[0],) for r in documents])
        await conn.executemany(
            "INSERT INTO items_fts(rowid,item_id,title_seg,summary_seg,tags_seg) VALUES(?,?,?,?,?)", documents
        )
        return [r[1] for r in documents]

    async def batch_items(self, req: BatchItemsRequest) -> BatchItemsResponse:
        """Atomic batch operations for multi-selected feed items."""
        ids = list(dict.fromkeys(x.strip() for x in req.item_ids if x and x.strip()))[:100]
        if not ids:
            return BatchItemsResponse(action=req.action, affected=0, total_requested=0)
        now = utc_now_iso()
        ph = ",".join("?" for _ in ids)

        if req.action == "delete":
            rel_paths: set[str] = set()
            async with self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                rows = await conn.execute_fetchall(
                    f"SELECT id, media_path, thumb_path, parsed_meta_json FROM items WHERE id IN ({ph})",
                    ids,
                )
                found_ids = [r["id"] for r in rows]
                for r in rows:
                    rel_paths.update(_extract_item_media_paths(r))
                if found_ids:
                    fph = ",".join("?" for _ in found_ids)
                    cur = await conn.execute(f"DELETE FROM items WHERE id IN ({fph})", found_ids)
                    affected = int(cur.rowcount or 0)
                    await conn.commit()
                else:
                    affected = 0
                    await conn.rollback()
            if affected > 0:
                self.db.bump_version()
            if rel_paths:
                await asyncio.to_thread(
                    _unlink_media_paths_sync, self.settings.media_path, rel_paths, logger
                )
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
                tag_synced_ids = await self._batch_add_tag(conn, ids, clean_tag, now)
                affected = len(tag_synced_ids)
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

        if tag_synced_ids and self._batch_entity_sync_hook is not None:
            try:
                await self._batch_entity_sync_hook(tag_synced_ids)
                tag_synced_ids = []
            except Exception as exc:
                logger.warning("Batch entity sync failed (%s), retrying individually", type(exc).__name__)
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
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT media_path, thumb_path, parsed_meta_json FROM items WHERE id = ?", (item_id,)
            )
            row = await cur.fetchone()
            if not row:
                await conn.rollback()
                return False
            await conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            await conn.commit()
        self.db.bump_version()

        rel_paths = _extract_item_media_paths(row)
        if rel_paths:
            await asyncio.to_thread(
                _unlink_media_paths_sync, self.settings.media_path, rel_paths, logger
            )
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
