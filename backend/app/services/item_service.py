from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import aiosqlite

from app.core.config import Settings
from app.core.db import (
    Database,
    build_fts_match_query,
    build_fts_or_query_from_terms,
    build_fts_relaxed_query,
    extract_search_terms,
    segment_for_fts,
)
from app.core.events import EventBus
from app.core.read_cache import cached_read
from app.core.tz import get_local_tz
from app.core.url_norm import normalize_url
from app.models.domain import ImageAttachment, IngestPayload, ItemStatus, SourceType, new_id, utc_now_iso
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
)
from app.parsers.media_utils import load_gallery_attachments
from app.parsers.registry import ParserRegistry, extract_first_url
from app.parsers.snapshot_utils import load_offline_snapshot_sync
from app.services.ai_directives import _normalize_directive_dict
from app.services.item_helpers import (
    _BM25_WEIGHTED as _BM25_WEIGHTED,
    _LIST_ITEM_COLS as _LIST_ITEM_COLS,
    _apply_quality_scope_filter as _apply_quality_scope_filter,
    _build_item_chat_context,
    _call_with_optional_kwargs as _call_with_optional_kwargs,
    _chunked,
    _escape_like as _escape_like,
    _extract_item_media_paths as _extract_item_media_paths,
    _item_search_text as _item_search_text,
    _item_tags as _item_tags,
    _load_primary_image_b64_sync as _load_primary_image_b64_sync,
    _normalize_tag,
    _normalize_tags,
    _parse_audit_summary_fast as _parse_audit_summary_fast,
    _parse_json_dict,
    _parse_json_dict_or_none,
    _parse_json_str_list,
    _parse_quality_audit as _parse_quality_audit,
    _row_to_chat_message,
    _row_to_cited_item,
    _row_to_item_detail,
    _row_to_list_item as _row_to_list_item,
    _rows_to_cited_items,
    _stage_uploaded_bytes_sync as _stage_uploaded_bytes_sync,
    _summary_blocks_search_text,
    _unique_nonempty,
    _unlink_media_paths_sync as _unlink_media_paths_sync,
)
from app.services.llm_service import LLMService
from app.services.queue_worker import QueueWorker
from app.services.settings_service import _sanitize_error_detail
from app.services.temporal_resolver import resolve_relative_date, resolve_timezone

logger = logging.getLogger(__name__)

_DETAIL_LIGHT_COLS = (
    "id, group_id, connector, source_type, status, degraded_reason, error_message, "
    "summary_degraded_reason, audit_status, audit_attempts, audit_next_retry_at, "
    "audit_error, audit_input_fingerprint, "
    "raw_url, canonical_url, user_note, media_path, thumb_path, parsed_title, "
    "parsed_meta_json, summary_tldr, summary_blocks_json, category, tags_json, "
    "is_read, is_starred, is_archived, remind_at, last_reviewed_at, quality_level, "
    "signal_score, quality_audit_json, quality_override, completed_at, has_snapshot, "
    "review_count, external_msg_id, created_at, updated_at"
)
_DUP_SELECT_COLS = (
    "rowid, id, status, source_type, parsed_title, user_note, created_at, "
    "summary_tldr, summary_blocks_json, raw_text, parsed_content, parsed_meta_json, "
    "category, tags_json, canonical_url"
)
_KB_CONTEXT_COLS = (
    "id, parsed_title, source_type, category, user_note, summary_tldr, "
    "summary_blocks_json, parsed_content, raw_text, quality_level, quality_audit_json"
)
_SNAPSHOT_COLS = (
    "parsed_meta_json, parsed_content, raw_text, updated_at, created_at, "
    "source_type, raw_url, parsed_title"
)
_ITEM_INSERT_SQL = (
    "INSERT INTO items ("
    "id, connector, source_type, status, raw_url, canonical_url, raw_text, user_note, "
    "media_path, parsed_title, parsed_meta_json, remind_at, external_msg_id, "
    "created_at, updated_at, dedup_primary"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_LIKE_SEARCH_COLS = (
    "parsed_title", "summary_tldr", "raw_text", "user_note",
    "tags_json", "summary_blocks_json", "parsed_content",
)
_GLOBAL_SCOPE_COUNT_SQL: dict[str, str] = {
    "": "SELECT COALESCE(SUM(total), 0) FROM platform_counts",
    "all": "SELECT COALESCE(SUM(total), 0) FROM platform_counts",
    "trusted": "SELECT COALESCE(SUM(total - low_c - caution_c), 0) FROM platform_counts",
    "quarantine": "SELECT low_cnt + caution_cnt FROM facet_quality_counts WHERE id = 1",
    "low": "SELECT low_cnt FROM facet_quality_counts WHERE id = 1",
    "caution": "SELECT caution_cnt FROM facet_quality_counts WHERE id = 1",
    "high": "SELECT COALESCE(SUM(high_c), 0) FROM platform_counts",
    "normal": "SELECT COALESCE(SUM(normal_c), 0) FROM platform_counts",
}
_PLATFORM_SCOPE_EXTRACTORS: dict[str, Callable[[Any], int]] = {
    "": lambda r: int(r["total"]),
    "all": lambda r: int(r["total"]),
    "trusted": lambda r: int(r["total"] - r["low_c"] - r["caution_c"]),
    "quarantine": lambda r: int(r["low_c"] + r["caution_c"]),
    "high": lambda r: int(r["high_c"]),
    "normal": lambda r: int(r["normal_c"]),
    "low": lambda r: int(r["low_c"]),
    "caution": lambda r: int(r["caution_c"]),
}
_VISUAL_QUERY_HINTS = (
    "图", "画面", "截图", "界面", "表格", "ppt", "配图", "照片",
    "看板", "面板", "图标", "左上", "右下", "字", "颜色", "长什么样",
)
_IMAGE_MIME_BY_EXT: dict[str, str] = {
    ".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".gif": "image/gif", ".bmp": "image/bmp",
}
_QUALITY_LEVEL_LABELS: dict[str, str] = {
    "high": "高干货", "normal": "一般参考", "low": "低质软广/水帖", "caution": "存疑/高风险",
}


@dataclass(slots=True)
class _IngestWork:
    idx: int
    payload: IngestPayload
    ext_msg_id: str | None
    effective_url: str | None
    canonical_url: str | None
    source_type: str
    dedup: bool
    directive: dict[str, Any] | None
    remind_at: str | None
    item_id: str
    now: str
    initial_title: str
    staged_rel: str | None = None


def _prepare_search_queries_sync(q: str) -> tuple[list[str], str, str]:
    """Tokenize query off-thread for FTS5 AND / OR + LIKE fallback."""
    return extract_search_terms(q), build_fts_match_query(q), build_fts_relaxed_query(q)


def _coerce_directive_dict(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if hasattr(raw, "model_dump"):
        return _normalize_directive_dict(raw.model_dump())
    return _normalize_directive_dict(raw) if isinstance(raw, dict) else None


def _resolve_remind_at_from_directive(directive: dict[str, Any] | None, tz_name: str) -> str | None:
    hint = str((directive or {}).get("remind_hint") or "").strip()
    if not hint:
        return None
    tz = resolve_timezone(tz_name)
    resolved = resolve_relative_date(hint, datetime.now(tz).date())
    if not resolved:
        return None
    try:
        local_dt = datetime.fromisoformat(f"{resolved}T09:00:00").replace(tzinfo=tz)
        return local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


async def _fetch_one(conn: aiosqlite.Connection, sql: str, params: Any = ()) -> Any:
    return await (await conn.execute(sql, params)).fetchone()


async def _fetch_int(conn: aiosqlite.Connection, sql: str, params: Any = (), default: int = 0) -> int:
    row = await _fetch_one(conn, sql, params)
    return int(row[0]) if row else default


async def _fetch_in_chunks(
    conn: aiosqlite.Connection, sql_template: str, values: Iterable[str | None]
) -> list[Any]:
    """Execute a parameterized `IN ({ph})` query safely in chunks."""
    uniq = _unique_nonempty(values)
    rows: list[Any] = []
    for chunk in _chunked(uniq):
        ph = ",".join("?" for _ in chunk)
        rows.extend(await conn.execute_fetchall(sql_template.format(ph=ph), chunk))
    return rows


class ItemService:
    """Handles item ingestion, querying, weighted FTS5/RRF search, updates, retries, and export."""

    def __init__(
        self, db: Database, settings: Settings, parser_registry: ParserRegistry,
        queue_worker: QueueWorker, llm_service: LLMService | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.parser_registry = parser_registry
        self.queue_worker = queue_worker
        self.llm_service = llm_service or queue_worker.llm_service
        self._kb_chat_epoch: int = 0
        self._kb_chat_lock = asyncio.Lock()
        self.event_bus = event_bus or getattr(queue_worker, "event_bus", None)
        self._page_cursors: OrderedDict[tuple, tuple[str, str]] = OrderedDict()
        self._entity_sync_hook: Any = None
        self._batch_entity_sync_hook: Any = None

    def set_entity_sync_hook(self, hook: Any, batch_hook: Any = None) -> None:
        self._batch_entity_sync_hook = batch_hook
        self._entity_sync_hook = hook

    async def _run_entity_sync(self, item_ids: list[str]) -> None:
        if not item_ids:
            return
        if len(item_ids) > 1 and self._batch_entity_sync_hook is not None:
            try:
                await self._batch_entity_sync_hook(item_ids)
                return
            except Exception as exc:
                logger.warning("Batch entity sync failed (%s), retrying individually", type(exc).__name__)
        if self._entity_sync_hook is not None:
            for iid in item_ids:
                try:
                    await self._entity_sync_hook(iid)
                except Exception as exc:
                    logger.debug("Entity sync hook failed for %s: %s", iid, exc)

    # ------------------------------------------------------------------
    # Receipts, Deduplication & Unified Ingest Pipeline
    # ------------------------------------------------------------------

    @staticmethod
    async def _lookup_receipts_conn(
        conn: aiosqlite.Connection, ext_msg_ids: Iterable[str | None]
    ) -> dict[str, tuple[str, str, str]]:
        """Batch-resolve external_msg_ids across items and ingest_receipts via O(1) IN queries."""
        uniq = _unique_nonempty(ext_msg_ids)
        if not uniq:
            return {}
        hits = {
            r["external_msg_id"]: (r["id"], r["status"], r["source_type"])
            for r in await _fetch_in_chunks(
                conn, "SELECT external_msg_id, id, status, source_type FROM items WHERE external_msg_id IN ({ph})", uniq
            )
        }
        missing = [eid for eid in uniq if eid not in hits]
        if missing:
            for r in await _fetch_in_chunks(
                conn,
                "SELECT r.external_msg_id, i.id, i.status, i.source_type "
                "FROM ingest_receipts r JOIN items i ON i.id = r.item_id WHERE r.external_msg_id IN ({ph})",
                missing,
            ):
                hits[r["external_msg_id"]] = (r["id"], r["status"], r["source_type"])
        return hits

    async def get_receipt(self, external_msg_id: str) -> IngestReceiptResponse:
        """Check whether an external_msg_id has already been recorded."""
        clean_id = (external_msg_id or "").strip()
        if not clean_id:
            return IngestReceiptResponse(found=False, external_msg_id="")
        async with self.db.connect() as conn:
            hit = (await self._lookup_receipts_conn(conn, [clean_id])).get(clean_id)
        if hit is None:
            return IngestReceiptResponse(found=False, external_msg_id=clean_id)
        return IngestReceiptResponse(
            found=True, external_msg_id=clean_id, item_id=hit[0], status=hit[1], source_type=hit[2]
        )

    def _build_ingest_work(self, idx: int, payload: IngestPayload, ext_msg_id: str | None) -> _IngestWork:
        is_chat = payload.source_type == SourceType.TEXT and (payload.extra_meta or {}).get("from_wechat_zip")
        effective_url = payload.raw_url
        if not effective_url and not is_chat:
            effective_url = extract_first_url(payload.raw_text)
        canonical_url = normalize_url(effective_url) if effective_url else None
        source_type = self.parser_registry.detect_source_type(
            url=effective_url, raw_text=payload.raw_text, explicit_source_type=payload.source_type
        )
        dedup = bool(canonical_url and not is_chat and not payload.force_duplicate and not payload.media_bytes)
        directive = _coerce_directive_dict(payload.ai_directive)
        first_line = payload.raw_text[:64].splitlines()[0][:36] if payload.raw_text else None
        initial_title = (
            (payload.extra_meta or {}).get("card_title")
            or (payload.user_note[:36] if payload.user_note else None)
            or first_line or effective_url or "处理中..."
        )
        return _IngestWork(
            idx=idx, payload=payload, ext_msg_id=ext_msg_id, effective_url=effective_url,
            canonical_url=canonical_url, source_type=source_type, dedup=dedup, directive=directive,
            remind_at=_resolve_remind_at_from_directive(directive, self.settings.tz),
            item_id=new_id(), now=utc_now_iso(), initial_title=initial_title,
        )

    async def _prepare_work_fts(self, work_items: list[_IngestWork]) -> list[tuple[str, str, str, str | None]]:
        """Pre-tokenize FTS segments off-thread before acquiring SQLite BEGIN IMMEDIATE."""
        if len(work_items) == 1:
            w, p = work_items[0], work_items[0].payload
            t_seg, s_seg, g_seg = await self.db.prepare_fts_segments(
                w.initial_title, "\n".join(filter(None, (p.raw_text, p.user_note))), w.source_type
            )
            inc_note = (p.user_note or "").strip()
            n_seg = (
                await asyncio.to_thread(segment_for_fts, inc_note)
                if (w.dedup and p.append_note_on_duplicate and inc_note)
                else None
            )
            return [(t_seg, s_seg, g_seg, n_seg)]

        def _prep_batch() -> list[tuple[str, str, str, str | None]]:
            seg = segment_for_fts
            return [
                (
                    seg(w.initial_title),
                    seg("\n".join(filter(None, (w.payload.raw_text, w.payload.user_note)))),
                    seg(w.source_type),
                    seg(note) if (w.dedup and w.payload.append_note_on_duplicate and (note := (w.payload.user_note or "").strip())) else None,
                )
                for w in work_items
            ]

        return await asyncio.to_thread(_prep_batch)

    async def _merge_duplicate_in_tx(
        self, conn: aiosqlite.Connection, dup_row: dict[str, Any], work: _IngestWork,
        note_seg: str | None, resolved_cid: str | None, touched_cols: dict[str, str],
    ) -> tuple[IngestResponse, bool]:
        payload, dup_id, now_dup = work.payload, dup_row["id"], utc_now_iso()
        note_appended = False
        incoming_note = (payload.user_note or "").strip()
        if payload.append_note_on_duplicate and incoming_note:
            prev_note = (dup_row["user_note"] or "").strip()
            merged_note = f"{prev_note}\n---\n{incoming_note}" if prev_note else incoming_note
            await conn.execute("UPDATE items SET user_note = ?, updated_at = ? WHERE id = ?", (merged_note, now_dup, dup_id))
            dup_row["user_note"] = merged_note
            dup_rowid = int(dup_row["rowid"])
            fts_row = await _fetch_one(conn, "SELECT title_seg, summary_seg, tags_seg FROM items_fts WHERE rowid = ?", (dup_rowid,))
            if fts_row is not None and note_seg is not None:
                await self.db.write_item_fts(
                    conn, item_id=dup_id, title_seg=fts_row["title_seg"] or "",
                    summary_seg=f"{fts_row['summary_seg'] or ''} {note_seg}".strip(),
                    tags_seg=fts_row["tags_seg"] or "", item_rowid=dup_rowid,
                )
            else:
                await self.db.sync_item_fts(
                    conn, item_id=dup_id, title=dup_row["parsed_title"] or "",
                    summary_text=_item_search_text(dup_row, merged_note),
                    tags_text=" ".join([dup_row["category"] or "", *_item_tags(dup_row["tags_json"])]),
                )
            note_appended = True

        if resolved_cid:
            await conn.execute(
                "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                (resolved_cid, dup_id, now_dup),
            )
            touched_cols[resolved_cid] = now_dup
        if work.ext_msg_id:
            await conn.execute(
                "INSERT OR IGNORE INTO ingest_receipts(external_msg_id, item_id) VALUES (?, ?)",
                (work.ext_msg_id, dup_id),
            )
        return (
            IngestResponse(
                item_id=dup_id, status=dup_row["status"], source_type=dup_row["source_type"],
                deduplicated=True, existing_title=dup_row["parsed_title"],
                existing_created_at=dup_row["created_at"], note_appended=note_appended,
            ),
            bool(note_appended or resolved_cid or work.ext_msg_id),
        )

    async def _insert_item_in_tx(
        self, conn: aiosqlite.Connection, work: _IngestWork,
        t_seg: str, s_seg: str, g_seg: str, resolved_cid: str | None, touched_cols: dict[str, str],
    ) -> int:
        p = work.payload
        cur = await conn.execute(
            _ITEM_INSERT_SQL,
            (
                work.item_id, p.connector, work.source_type, ItemStatus.PENDING,
                work.effective_url, work.canonical_url, p.raw_text, p.user_note,
                work.staged_rel, work.initial_title, json.dumps(p.extra_meta or {}, ensure_ascii=False),
                work.remind_at, work.ext_msg_id, work.now, work.now, int(work.dedup),
            ),
        )
        if resolved_cid:
            await conn.execute(
                "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                (resolved_cid, work.item_id, work.now),
            )
            touched_cols[resolved_cid] = work.now
        if work.directive is not None:
            await conn.execute(
                "INSERT OR REPLACE INTO item_ai_directives (item_id, directive_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (work.item_id, json.dumps(work.directive, ensure_ascii=False), work.now, work.now),
            )
        await self.db.write_item_fts(
            conn, item_id=work.item_id, title_seg=t_seg, summary_seg=s_seg,
            tags_seg=g_seg, item_rowid=cur.lastrowid,
        )
        return int(cur.lastrowid)

    async def _ingest_many(self, payloads: list[IngestPayload], priority: int = 0) -> list[IngestResponse]:
        """Unified atomic ingestion pipeline for single and batch payloads."""
        if not payloads:
            return []

        ext_ids = [((p.external_msg_id or "").strip() or None) for p in payloads]
        early_hits: dict[str, tuple[str, str, str]] = {}
        if any(ext_ids):
            async with self.db.connect() as conn:
                early_hits = await self._lookup_receipts_conn(conn, ext_ids)

        results: list[IngestResponse | None] = [None] * len(payloads)
        work_items: list[_IngestWork] = []
        staged_all: list[str] = []
        for idx, payload in enumerate(payloads):
            eid = ext_ids[idx]
            if eid and eid in early_hits:
                hid, hst, hsrc = early_hits[eid]
                results[idx] = IngestResponse(item_id=hid, status=hst, source_type=hsrc, deduplicated=True)
            else:
                work_items.append(self._build_ingest_work(idx, payload, eid))
        if not work_items:
            return [r for r in results if r is not None]

        try:
            media_works = [w for w in work_items if w.payload.media_bytes]
            if media_works:
                def _stage_media() -> None:
                    for w in media_works:
                        p = w.payload
                        rel = _stage_uploaded_bytes_sync(
                            self.settings.media_path, w.item_id, p.media_bytes,  # type: ignore[arg-type]
                            p.media_filename or (p.extra_meta or {}).get("filename"),
                        )
                        w.staged_rel = rel
                        staged_all.append(rel)

                await asyncio.to_thread(_stage_media)

            fts_prepared = await self._prepare_work_fts(work_items)
            mutated = False
            cleanup_staged: list[str] = []
            to_enqueue: list[_IngestWork] = []

            async with self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                tx_receipts = await self._lookup_receipts_conn(conn, (w.ext_msg_id for w in work_items))
                dup_by_url: dict[str, dict[str, Any]] = {}
                for r in await _fetch_in_chunks(
                    conn,
                    f"SELECT {_DUP_SELECT_COLS} FROM items WHERE canonical_url IN ({{ph}}) ORDER BY created_at DESC, rowid DESC",
                    (w.canonical_url for w in work_items if w.dedup),
                ):
                    dup_by_url.setdefault(r["canonical_url"], dict(r))

                valid_cids = {
                    str(r["id"])
                    for r in await _fetch_in_chunks(
                        conn, "SELECT id FROM collections WHERE id IN ({ph})",
                        ((w.payload.collection_id or "").strip() for w in work_items),
                    )
                }
                cid_by_name = {
                    str(r["name"]): str(r["id"])
                    for r in await _fetch_in_chunks(
                        conn, "SELECT id, name FROM collections WHERE name IN ({ph})",
                        (
                            str((w.directive or {}).get("collection_hint") or "").strip()
                            for w in work_items if not (w.payload.collection_id or "").strip()
                        ),
                    )
                }
                touched_cols: dict[str, str] = {}

                for w, (t_seg, s_seg, g_seg, n_seg) in zip(work_items, fts_prepared, strict=True):
                    if w.ext_msg_id and w.ext_msg_id in tx_receipts:
                        hid, hst, hsrc = tx_receipts[w.ext_msg_id]
                        results[w.idx] = IngestResponse(item_id=hid, status=hst, source_type=hsrc, deduplicated=True)
                        if w.staged_rel:
                            cleanup_staged.append(w.staged_rel)
                        continue

                    cid_req = (w.payload.collection_id or "").strip()
                    resolved_cid = (
                        (cid_req if cid_req in valid_cids else None)
                        if cid_req
                        else cid_by_name.get(str((w.directive or {}).get("collection_hint") or "").strip())
                    )
                    if w.dedup and w.canonical_url and w.canonical_url in dup_by_url:
                        dup_row = dup_by_url[w.canonical_url]
                        dup_resp, did_mut = await self._merge_duplicate_in_tx(
                            conn, dup_row, w, n_seg, resolved_cid, touched_cols
                        )
                        results[w.idx] = dup_resp
                        mutated |= did_mut
                        if w.ext_msg_id:
                            tx_receipts[w.ext_msg_id] = (dup_row["id"], dup_row["status"], dup_row["source_type"])
                        if w.staged_rel:
                            cleanup_staged.append(w.staged_rel)
                        continue

                    new_rowid = await self._insert_item_in_tx(
                        conn, w, t_seg, s_seg, g_seg, resolved_cid, touched_cols
                    )
                    mutated = True
                    if w.ext_msg_id:
                        tx_receipts[w.ext_msg_id] = (w.item_id, ItemStatus.PENDING, w.source_type)
                    if w.canonical_url and (
                        w.canonical_url not in dup_by_url
                        or w.now >= (dup_by_url[w.canonical_url].get("created_at") or "")
                    ):
                        dup_by_url[w.canonical_url] = {
                            "rowid": new_rowid, "id": w.item_id, "status": ItemStatus.PENDING,
                            "source_type": w.source_type, "parsed_title": w.initial_title,
                            "user_note": w.payload.user_note, "created_at": w.now,
                            "summary_tldr": None, "summary_blocks_json": None,
                            "raw_text": w.payload.raw_text, "category": "未分类",
                            "tags_json": "[]", "canonical_url": w.canonical_url,
                        }
                    results[w.idx] = IngestResponse(
                        item_id=w.item_id, status=ItemStatus.PENDING, source_type=w.source_type
                    )
                    to_enqueue.append(w)

                if touched_cols:
                    await conn.executemany(
                        "UPDATE collections SET updated_at = ? WHERE id = ?",
                        [(ts, cid) for cid, ts in touched_cols.items()],
                    )
                if mutated:
                    await conn.commit()
                    staged_all.clear()  # Committed rows now own their uploads.
                else:
                    await conn.rollback()
        except Exception:
            if staged_all:
                await asyncio.to_thread(_unlink_media_paths_sync, self.settings.media_path, staged_all, logger)
            raise

        if cleanup_staged:
            try:
                await asyncio.to_thread(_unlink_media_paths_sync, self.settings.media_path, cleanup_staged, logger)
            except Exception as exc:
                logger.warning("Discarded upload cleanup failed (%s)", type(exc).__name__)
        if mutated:
            self.db.bump_version()
        for w in to_enqueue:
            try:
                await self.queue_worker.enqueue(
                    item_id=w.item_id, reparse=True,
                    media_bytes=None if w.staged_rel else w.payload.media_bytes, priority=priority,
                )
            except Exception as exc:
                logger.warning("Item %s remains pending after enqueue failure (%s)", w.item_id, type(exc).__name__)
            if self.event_bus is not None:
                try:
                    self.event_bus.publish(
                        "item_created",
                        {
                            "item_id": w.item_id, "source_type": w.source_type,
                            "title": w.initial_title, "created_at": w.now,
                            "connector": w.payload.connector, "raw_url": w.canonical_url or w.effective_url,
                        },
                    )
                except Exception as exc:
                    logger.warning("Item %s creation notification failed (%s)", w.item_id, type(exc).__name__)

        return [r for r in results if r is not None]

    async def ingest(self, payload: IngestPayload, *, priority: int = 0) -> IngestResponse:
        return (await self._ingest_many([payload], priority=priority))[0]

    async def ingest_batch(self, payloads: list[IngestPayload], priority: int = 0) -> list[IngestResponse]:
        """Atomically ingest payloads in a single BEGIN IMMEDIATE transaction."""
        return await self._ingest_many(payloads, priority=priority)

    # ------------------------------------------------------------------
    # Feed Queries, Fast Counts, FTS5/RRF Search & Semantic Search
    # ------------------------------------------------------------------

    @staticmethod
    def _build_item_filters(
        *, source_type: str | None = None, category: str | None = None, tag: str | None = None,
        status: str | None = None, is_archived: bool | None = False, is_starred: bool | None = None,
        collection_id: str | None = None, quality_scope: str | None = None,
        is_read: bool | None = None, use_tag_join: bool = True,
    ) -> tuple[str, list[str], list[Any], bool, bool]:
        where: list[str] = []
        params: list[Any] = []
        if source_type and source_type != "all":
            where.append("i.source_type = ?")
            params.append(source_type)
        if category:
            where.append("i.category = ?")
            params.append(category)
        if is_read is not None:
            where.append("i.is_read = ?")
            params.append(int(is_read))
        if status:
            where.append("i.status = ?")
            params.append(status)
        if is_archived is not None:
            where.append("i.is_archived = ?")
            params.append(int(is_archived))
        if is_starred is not None:
            where.append("i.is_starred = ?")
            params.append(int(is_starred))
        _apply_quality_scope_filter(where, params, quality_scope)

        clean_tag = (tag or "").strip()
        # The tag index covers the entire count when no additional item filters apply.
        tag_count_only = bool(clean_tag and not collection_id and is_archived is not None and len(where) == 1)
        use_tag_order = bool(clean_tag and use_tag_join and is_archived is not None)
        from_join = "FROM items i"
        if clean_tag:
            if use_tag_join:
                from_join = "FROM item_tags t CROSS JOIN items i ON i.id = t.item_id"
                where.append("t.tag = ?")
                params.append(clean_tag)
                if is_archived is not None:
                    where.append("t.is_archived = ?")
                    params.append(int(is_archived))
            else:
                where.append("i.id IN (SELECT item_id FROM item_tags WHERE tag = ?)")
                params.append(clean_tag)
        if collection_id:
            from_join += " INNER JOIN collection_items ci ON ci.item_id = i.id"
            where.append("ci.collection_id = ?")
            params.append(collection_id)
        return from_join, where, params, tag_count_only, use_tag_order

    @staticmethod
    async def _fetch_cards_map(conn: aiosqlite.Connection, item_ids: Iterable[str]) -> dict[str, ItemListItem]:
        rows = await _fetch_in_chunks(conn, f"SELECT {_LIST_ITEM_COLS} FROM items i WHERE i.id IN ({{ph}})", item_ids)
        return {r["id"]: _row_to_list_item(r) for r in rows}

    @cached_read(48, http_route="list_items")
    async def list_items(
        self, page: int = 1, page_size: int = 20, source_type: str | None = None,
        category: str | None = None, tag: str | None = None, status: str | None = None,
        is_archived: bool | None = False, is_starred: bool | None = None,
        collection_id: str | None = None, quality_scope: str | None = None,
        q: str | None = None, is_read: bool | None = None,
    ) -> ItemListResponse:
        page, page_size = max(1, page), max(1, min(100, page_size))
        offset, query, clean_tag = (page - 1) * page_size, (q or "").strip(), (tag or "").strip()
        from_join, where, params, tag_count_only, use_tag_order = self._build_item_filters(
            source_type=source_type, category=category, tag=clean_tag, status=status,
            is_archived=is_archived, is_starred=is_starred, collection_id=collection_id,
            quality_scope=quality_scope, is_read=is_read, use_tag_join=not query,
        )
        order_by = "t.created_at DESC, t.item_id DESC" if use_tag_order else "i.created_at DESC, i.id DESC"

        async with self.db.connect() as conn:
            if query:
                return await self._search_page(conn, from_join, where, params, query, page, page_size)

            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            total = await self._count_items_fast(
                conn, from_join=from_join, where_sql=where_sql, params=params,
                source_type=source_type, category=category, clean_tag=clean_tag, status=status,
                is_archived=is_archived, is_starred=is_starred, is_read=is_read,
                collection_id=collection_id, quality_scope=quality_scope, tag_count_only=tag_count_only,
            )
            stamp = self.db.read_stamp_sync()
            scope = (stamp, from_join, where_sql, tuple(params), page_size)
            seek = self._page_cursors.get((scope, page - 1)) if stamp else None
            if seek:
                seek_expr = "(t.created_at, t.item_id) < (?, ?)" if use_tag_order else "(i.created_at, i.id) < (?, ?)"
                where_sql += (" AND " if where_sql else "WHERE ") + seek_expr
                params.extend(seek)
            rows = await conn.execute_fetchall(
                f"SELECT {_LIST_ITEM_COLS} {from_join} {where_sql} ORDER BY {order_by} LIMIT ?"
                + ("" if seek else " OFFSET ?"),
                [*params, page_size] if seek else [*params, page_size, offset],
            )
            if stamp and len(rows) == page_size and stamp == self.db.read_stamp_sync() and len(str(scope)) <= 2048:
                key = (scope, page)
                self._page_cursors[key] = (rows[-1]["created_at"], rows[-1]["id"])
                self._page_cursors.move_to_end(key)
                if len(self._page_cursors) > 256:
                    self._page_cursors.popitem(last=False)

        return ItemListResponse(items=[_row_to_list_item(r) for r in rows], total=total, page=page, page_size=page_size)

    async def _count_items_fast(
        self, conn: aiosqlite.Connection, *, from_join: str, where_sql: str, params: list[Any],
        source_type: str | None, category: str | None, clean_tag: str, status: str | None,
        is_archived: bool | None, is_starred: bool | None, is_read: bool | None,
        collection_id: str | None, quality_scope: str | None, tag_count_only: bool,
    ) -> int:
        """O(1) counts from materialized summary tables for inbox & single-facet active filters."""
        norm_scope = (quality_scope or "").strip().lower()
        has_source = bool(source_type and source_type != "all")
        if is_archived is False and status is None and is_starred is None and is_read is None and not collection_id:
            if not has_source and not category and not clean_tag:
                if (sql := _GLOBAL_SCOPE_COUNT_SQL.get(norm_scope)) is not None:
                    return await _fetch_int(conn, sql)
            elif has_source and not category and not clean_tag:
                if (extractor := _PLATFORM_SCOPE_EXTRACTORS.get(norm_scope)) is not None:
                    row = await _fetch_one(
                        conn, "SELECT total, high_c, normal_c, low_c, caution_c FROM platform_counts WHERE st = ?",
                        (source_type,),
                    )
                    return extractor(row) if row else 0
            elif (
                category and category == category.strip() and category != "未分类"
                and not has_source and not clean_tag and norm_scope in ("", "all")
            ):
                return await _fetch_int(conn, "SELECT cnt FROM facet_category_counts WHERE category = ?", (category,))
            elif clean_tag and not has_source and not category and norm_scope in ("", "all"):
                return await _fetch_int(conn, "SELECT cnt FROM facet_tag_counts WHERE tag_name = ?", (clean_tag,))

        if tag_count_only:
            return await _fetch_int(
                conn, "SELECT COUNT(*) FROM item_tags WHERE tag = ? AND is_archived = ?",
                (clean_tag, int(bool(is_archived))),
            )
        return await _fetch_int(conn, f"SELECT COUNT(*) {from_join} {where_sql}", params)

    async def _search_page(
        self, conn: aiosqlite.Connection, from_join: str, where: list[str],
        params: list[Any], q: str, page: int, page_size: int,
    ) -> ItemListResponse:
        offset = (page - 1) * page_size
        # Database.init repairs rowids. Joining by rowid lets FTS5 skip reading large stored text columns.
        search_terms, fts_query, fts_relaxed = await asyncio.to_thread(_prepare_search_queries_sync, q)
        if fts_query:
            where_sql = " AND ".join([*where, "items_fts MATCH ?"])
            params_fts = [*params, fts_query]
            total = await _fetch_int(
                conn, f"SELECT COUNT(*) {from_join} INNER JOIN items_fts ON items_fts.rowid = i.rowid WHERE {where_sql}",
                params_fts,
            )
            if total >= 5 or len(search_terms) <= 1:
                if total > 0:
                    rows = await conn.execute_fetchall(
                        f"WITH ranked AS ("
                        f"SELECT i.rowid AS rid, {_BM25_WEIGHTED} AS score {from_join} "
                        f"INNER JOIN items_fts ON items_fts.rowid = i.rowid WHERE {where_sql} "
                        f"ORDER BY score, i.created_at DESC, i.id DESC LIMIT ? OFFSET ?"
                        f") SELECT {_LIST_ITEM_COLS} FROM ranked JOIN items i ON i.rowid = ranked.rid "
                        f"ORDER BY ranked.score, i.created_at DESC, i.id DESC",
                        [*params_fts, page_size, offset],
                    )
                    return ItemListResponse(items=[_row_to_list_item(r) for r in rows], total=total, page=page, page_size=page_size)
            else:
                fts_id_sql = (
                    f"SELECT i.id, i.signal_score, i.created_at {from_join} "
                    f"INNER JOIN items_fts ON items_fts.rowid = i.rowid WHERE {where_sql} "
                    f"ORDER BY {_BM25_WEIGHTED}, i.created_at DESC, i.id DESC LIMIT ?"
                )
                strict_rows = list(await conn.execute_fetchall(fts_id_sql, [*params_fts, 100])) if total > 0 else []
                or_rows = list(await conn.execute_fetchall(fts_id_sql, [*params, fts_relaxed, 200]))

                rrf_scores: dict[str, float] = {}
                meta_by_id: dict[str, tuple[int | None, str]] = {}
                for weight, k, batch in ((1.5, 30.0, strict_rows), (1.0, 45.0, or_rows)):
                    for rank, r in enumerate(batch):
                        iid = r["id"]
                        meta_by_id.setdefault(iid, (r["signal_score"], r["created_at"] or ""))
                        rrf_scores[iid] = rrf_scores.get(iid, 0.0) + weight / (k + rank + 1)
                for iid, (sig, _) in meta_by_id.items():
                    if sig is not None and sig >= 4:
                        rrf_scores[iid] += 0.004

                ranked_ids = [
                    iid for iid, _ in sorted(
                        rrf_scores.items(), key=lambda kv: (kv[1], meta_by_id[kv[0]][1]), reverse=True
                    )
                ]
                if ranked_ids:
                    sliced_ids = ranked_ids[offset : offset + page_size]
                    if not sliced_ids:
                        return ItemListResponse(items=[], total=len(ranked_ids), page=page, page_size=page_size)
                    cards = await self._fetch_cards_map(conn, sliced_ids)
                    return ItemListResponse(
                        items=[cards[iid] for iid in sliced_ids if iid in cards],
                        total=len(ranked_ids), page=page, page_size=page_size,
                    )

        # Single-pass window-function LIKE fallback (evaluates each LIKE term once per row)
        like_terms = search_terms[:6] or [q.strip()]
        per_term_clauses: list[str] = []
        like_params: list[str] = []
        for term in like_terms:
            escaped = _escape_like(term)
            op = "LIKE ? ESCAPE '\\'" if escaped != term else "LIKE ?"
            per_term_clauses.append("(" + " OR ".join(f"i.{col} {op}" for col in _LIKE_SEARCH_COLS) + ")")
            like_params.extend([f"%{escaped}%"] * len(_LIKE_SEARCH_COLS))

        score_cols = ", ".join(f"(CASE WHEN {c} THEN 1 ELSE 0 END) AS s{i}" for i, c in enumerate(per_term_clauses))
        score_sum = " + ".join(f"s{i}" for i in range(len(per_term_clauses)))
        base_where = ("WHERE " + " AND ".join(where)) if where else ""
        rows = list(await conn.execute_fetchall(
            f"WITH scored AS (SELECT {_LIST_ITEM_COLS}, {score_cols} {from_join} {base_where}), "
            f"matched AS (SELECT *, ({score_sum}) AS match_score FROM scored WHERE ({score_sum}) > 0) "
            f"SELECT *, COUNT(*) OVER() AS _total_cnt FROM matched "
            f"ORDER BY match_score DESC, created_at DESC, id DESC LIMIT ? OFFSET ?",
            [*like_params, *params, page_size, offset],
        ))
        total = int(rows[0]["_total_cnt"]) if rows else 0
        if not rows and offset:
            # An empty page has no window row from which to read the total.
            extra = "AND" if base_where else "WHERE"
            total = await _fetch_int(
                conn, f"SELECT COUNT(*) {from_join} {base_where} {extra} ({' OR '.join(per_term_clauses)})",
                [*params, *like_params],
            )
        return ItemListResponse(items=[_row_to_list_item(r) for r in rows], total=total, page=page, page_size=page_size)

    async def semantic_search(
        self, q: str, source_type: str | None = None, category: str | None = None,
        is_archived: bool | None = False, is_starred: bool | None = None,
        collection_id: str | None = None, quality_scope: str | None = None,
        limit: int = 20, is_read: bool | None = None, tag: str | None = None,
    ) -> SemanticSearchResponse:
        """Natural-language AI semantic search using configured LLM + FTS5 expanded recall."""
        query, limit = (q or "").strip(), max(1, min(50, limit))
        if not query:
            return SemanticSearchResponse(query="", used_ai=False, expanded_terms=[], hits=[])

        from_join, where, params, _, _ = self._build_item_filters(
            source_type=source_type, category=category, tag=tag, is_archived=is_archived,
            is_starred=is_starred, collection_id=collection_id, quality_scope=quality_scope,
            is_read=is_read, use_tag_join=False,
        )
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        fts_or_q = await asyncio.to_thread(build_fts_relaxed_query, query)
        cand_cols = (
            "i.id, i.source_type, i.parsed_title, i.category, i.tags_json, i.summary_tldr, "
            "i.user_note, i.created_at, i.signal_score, SUBSTR(COALESCE(i.raw_text, ''), 1, 200) AS raw_text_preview"
        )

        # Hybrid FTS top-45 + latest-40 pre-filter (capped at 85 high-signal candidates)
        fts_rows: list[Any] = []
        async with self.db.connect() as conn:
            if fts_or_q:
                where_fts = " AND ".join([*where, "items_fts MATCH ?"])
                fts_rows = list(await conn.execute_fetchall(
                    f"SELECT {cand_cols} {from_join} INNER JOIN items_fts ON items_fts.rowid = i.rowid "
                    f"WHERE {where_fts} ORDER BY {_BM25_WEIGHTED}, COALESCE(i.signal_score, 3) DESC, i.created_at DESC LIMIT 45",
                    [*params, fts_or_q],
                ))
            recent_budget = max(40, 85 - len(fts_rows))
            recent_fetched = list(await conn.execute_fetchall(
                f"SELECT {cand_cols} {from_join} {where_sql} ORDER BY i.created_at DESC, i.id DESC LIMIT ?",
                [*params, recent_budget + 1],
            ))

        has_more_pool = len(recent_fetched) > recent_budget or len(fts_rows) >= 45
        candidate_rows: list[Any] = []
        cand_id_set: set[str] = set()
        for r in (*fts_rows, *recent_fetched[:recent_budget]):
            if (iid := r["id"]) not in cand_id_set:
                cand_id_set.add(iid)
                candidate_rows.append(r)
                if len(candidate_rows) >= 85:
                    break
        if not candidate_rows:
            return SemanticSearchResponse(query=query, used_ai=True, expanded_terms=[], hits=[])

        compact_candidates = [
            {
                "id": r["id"], "src": r["source_type"], "t": (r["parsed_title"] or "")[:80],
                "c": r["category"] or "未分类", "g": _item_tags(r["tags_json"])[:6],
                "s": (r["summary_tldr"] or r["raw_text_preview"] or "")[:140],
                "n": (r["user_note"] or "")[:60], "dt": (r["created_at"] or "")[:10], "sig": r["signal_score"],
            }
            for r in candidate_rows
        ]
        try:
            expanded_terms, matches = await self.llm_service.semantic_search_items(
                query=query, candidates=compact_candidates, top_k=limit
            )
        except Exception as exc:
            logger.warning("AI semantic search failed (%s), falling back to local generalized search", type(exc).__name__)
            local = await self.list_items(
                page=1, page_size=limit, source_type=source_type, category=category,
                is_archived=is_archived, is_starred=is_starred, collection_id=collection_id,
                quality_scope=quality_scope, is_read=is_read, tag=tag, q=query,
            )
            return SemanticSearchResponse(
                query=query, used_ai=False, expanded_terms=await asyncio.to_thread(extract_search_terms, query),
                hits=[SemanticSearchHit(item=it, score=60, reason="本地泛化关键词命中") for it in local.items],
                fallback_note=f"AI 语义搜暂不可用，已自动回退为本地泛化搜索（{_sanitize_error_detail(exc)}）",
            )

        matched_ids = [m["item_id"] for m in matches if isinstance(m, dict) and m.get("item_id") in cand_id_set]
        cards_map: dict[str, ItemListItem] = {}
        if matched_ids:
            async with self.db.connect() as conn:
                cards_map = await self._fetch_cards_map(conn, matched_ids)

        hits: list[SemanticSearchHit] = []
        hit_ids: set[str] = set()
        for m in matches:
            iid = m["item_id"]
            if iid in cards_map and iid not in hit_ids:
                hit_ids.add(iid)
                hits.append(SemanticSearchHit(
                    item=cards_map[iid], score=int(m.get("score", 70)),
                    reason=str(m.get("reason") or "与搜索意图语义相关"),
                ))

        # Rescue older archive items outside the 85-candidate window via AI-expanded FTS5 OR
        if has_more_pool and len(hits) < limit and expanded_terms:
            fts_or = await asyncio.to_thread(build_fts_or_query_from_terms, [query, *expanded_terms])
            if fts_or:
                where_fts_sql = " AND ".join([*where, "items_fts MATCH ?"])
                async with self.db.connect() as conn:
                    extra_rows = await conn.execute_fetchall(
                        f"SELECT {_LIST_ITEM_COLS} {from_join} INNER JOIN items_fts ON items_fts.rowid = i.rowid "
                        f"WHERE {where_fts_sql} ORDER BY {_BM25_WEIGHTED}, i.created_at DESC, i.id DESC LIMIT 40",
                        [*params, fts_or],
                    )
                for r in extra_rows:
                    if r["id"] in cand_id_set or r["id"] in hit_ids:
                        continue
                    hit_ids.add(r["id"])
                    hits.append(SemanticSearchHit(item=_row_to_list_item(r), score=55, reason="历史归档由 AI 联想词扩展命中"))
                    if len(hits) >= limit:
                        break

        return SemanticSearchResponse(query=query, used_ai=True, expanded_terms=expanded_terms, hits=hits[:limit])

    async def get_cards(self, item_ids: list[str]) -> list[ItemListItem]:
        ids = _unique_nonempty(item_ids)
        if not ids:
            return []
        async with self.db.connect() as conn:
            cards = await self._fetch_cards_map(conn, ids)
        return [cards[iid] for iid in ids if iid in cards]

    @cached_read(24, http_route="get_item")
    async def get_detail(self, item_id: str, include_content: bool = True) -> ItemDetail | None:
        select_cols = "*" if include_content else _DETAIL_LIGHT_COLS
        async with self.db.connect() as conn:
            row = await _fetch_one(conn, f"SELECT {select_cols} FROM items WHERE id = ?", (item_id,))
            if not row:
                return None

            todo_rows = list(await conn.execute_fetchall(
                "SELECT * FROM todos WHERE item_id = ? ORDER BY is_completed ASC, created_at ASC", (item_id,)
            ))
            chat_rows = list(await conn.execute_fetchall(
                "SELECT * FROM item_chats WHERE item_id = ? ORDER BY created_at ASC, id ASC", (item_id,)
            ))
            # Single round-trip for collections, AI directive, and completed lenses.
            meta_rows = await conn.execute_fetchall(
                """
                SELECT 0 AS k, collection_id AS v FROM collection_items WHERE item_id = ?
                UNION ALL
                SELECT 1, directive_json FROM item_ai_directives WHERE item_id = ?
                UNION ALL
                SELECT 2, lens FROM (
                    SELECT DISTINCT lens FROM item_ai_results
                    WHERE item_id = ? AND result_kind IN ('perspective', 'summary')
                      AND status = 'completed' AND lens IS NOT NULL AND lens != ''
                )
                """,
                (item_id, item_id, item_id),
            )
            collection_ids: list[str] = []
            ai_directive: dict[str, Any] | None = None
            available_lenses: list[str] = []
            for k, v in meta_rows:
                if k == 0 and v:
                    collection_ids.append(str(v))
                elif k == 1 and v:
                    ai_directive = _parse_json_dict_or_none(v)
                elif k == 2 and v:
                    available_lenses.append(str(v))
            available_lenses.sort()

            # O(log N) related items via materialized item_entities + entity_rank (zero jieba/FTS5)
            related_rows: list[Any] = []
            try:
                related_rows = list(await conn.execute_fetchall(
                    f"""
                    WITH my_ent AS (
                        SELECT entity_key, weight FROM item_entities
                        WHERE item_id = ? ORDER BY weight DESC, entity_key ASC LIMIT 8
                    ),
                    cands AS (
                        SELECT m.weight, j.value AS item_id FROM my_ent m, json_each((
                            SELECT json_group_array(item_id) FROM (
                                SELECT item_id FROM entity_rank
                                WHERE entity_key = m.entity_key AND item_id != ?
                                ORDER BY score DESC, created_at DESC, item_id LIMIT 24
                            )
                        )) j
                    ),
                    ranked AS (
                        SELECT item_id, SUM(weight) AS rel_score, COUNT(*) AS shared_cnt
                        FROM cands GROUP BY item_id ORDER BY rel_score DESC, shared_cnt DESC LIMIT 3
                    )
                    SELECT {_LIST_ITEM_COLS} FROM ranked r JOIN items i ON i.id = r.item_id
                    WHERE i.is_archived = 0 ORDER BY r.rel_score DESC, i.created_at DESC, i.id DESC LIMIT 3
                    """,
                    (item_id, item_id),
                ))
                if not related_rows and row["category"]:
                    related_rows = list(await conn.execute_fetchall(
                        f"SELECT {_LIST_ITEM_COLS} FROM items i "
                        f"WHERE i.category = ? AND i.is_archived = 0 AND i.id != ? "
                        f"ORDER BY i.created_at DESC, i.id DESC LIMIT 3",
                        (row["category"], item_id),
                    ))
            except Exception as exc:
                logger.debug("Related items query skipped for %s: %s", item_id, exc)

        return _row_to_item_detail(
            row, include_content=include_content, todo_rows=todo_rows, chat_rows=chat_rows,
            related_rows=related_rows, collection_ids=collection_ids,
            ai_directive=ai_directive, available_lenses=available_lenses,
        )

    # ------------------------------------------------------------------
    # Single-Item & Global Knowledge Base Chat
    # ------------------------------------------------------------------

    async def _save_chat_turn(
        self, sql: str, user_row: tuple[Any, ...], asst_row: tuple[Any, ...], *, bump: bool = False
    ) -> None:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.executemany(sql, [user_row, asst_row])
            await conn.commit()
        if bump:
            self.db.bump_version()

    async def list_chat_messages(self, item_id: str) -> list[ItemChatMessage] | None:
        async with self.db.connect() as conn:
            if not await _fetch_one(conn, "SELECT 1 FROM items WHERE id = ?", (item_id,)):
                return None
            rows = await conn.execute_fetchall(
                "SELECT * FROM item_chats WHERE item_id = ? ORDER BY created_at ASC, id ASC", (item_id,)
            )
        return [_row_to_chat_message(r) for r in rows]

    async def clear_chat_messages(self, item_id: str) -> bool:
        async with self.db.connect() as conn:
            if not await _fetch_one(conn, "SELECT 1 FROM items WHERE id = ?", (item_id,)):
                return False
            cur = await conn.execute("DELETE FROM item_chats WHERE item_id = ?", (item_id,))
            await conn.commit()
        if cur.rowcount:
            self.db.bump_version()
        return True

    async def _load_chat_images(
        self, row: Any, meta: dict[str, Any], question: str, include_images: bool | None
    ) -> list[ImageAttachment]:
        source_type = row["source_type"] or "text"
        wants_visual = (
            include_images if include_images is not None
            else (source_type == "image" or any(h in question.lower() for h in _VISUAL_QUERY_HINTS))
        )
        if not wants_visual:
            return []
        attachments: list[ImageAttachment] = []
        # Only attach row["media_path"] when the item is genuinely an image (never send PDF/DOCX!)
        if source_type == "image" and row["media_path"]:
            try:
                loaded = await asyncio.to_thread(
                    _load_primary_image_b64_sync, self.settings.media_path, row["media_path"], _IMAGE_MIME_BY_EXT
                )
                if loaded is not None:
                    attachments.append(ImageAttachment(
                        base64_data=loaded[0], mime=loaded[1], caption="原截图", rel_path=row["media_path"]
                    ))
            except Exception as exc:
                logger.debug("Failed to load primary image for chat: %s", exc)
        if meta.get("gallery"):
            max_imgs = await self.queue_worker.settings_service.get_max_article_images()
            attachments.extend(await asyncio.to_thread(
                load_gallery_attachments, meta.get("gallery"),
                media_root=self.settings.media_path, max_images=max(1, min(max_imgs or 4, 6)),
            ))
        return attachments

    async def chat_with_item(
        self, item_id: str, message: str, include_images: bool | None = None
    ) -> ItemChatResponse | None:
        """Multi-turn AI follow-up Q&A grounded in one item's full content, summary, and optional images."""
        question = (message or "").strip()
        if not question:
            raise ValueError("追问内容不能为空")

        async with self.db.connect() as conn:
            row = await _fetch_one(conn, "SELECT * FROM items WHERE id = ?", (item_id,))
            if not row:
                return None
            hist_rows = await conn.execute_fetchall(
                "SELECT role, content FROM item_chats WHERE item_id = ? ORDER BY created_at DESC, id DESC LIMIT 16",
                (item_id,),
            )

        meta = _parse_json_dict(row["parsed_meta_json"])
        attachments = await self._load_chat_images(row, meta, question, include_images)
        keys = set(row.keys())
        qa_obj = _parse_quality_audit(row["quality_audit_json"] if "quality_audit_json" in keys else None)
        qa_dict = qa_obj.model_dump() if qa_obj is not None else None
        if qa_dict is not None and "quality_level" in keys and row["quality_level"]:
            qa_dict["quality_level"] = row["quality_level"]

        reply_text, used_vision = await _call_with_optional_kwargs(
            self.llm_service.chat_with_item,
            item_context_text=_build_item_chat_context(row),
            history=[{"role": r["role"], "content": r["content"]} for r in reversed(hist_rows)],
            user_message=question, images=attachments, item_id=item_id, quality_audit=qa_dict,
        )
        uid, uts, aid, ats = new_id(), utc_now_iso(), new_id(), utc_now_iso()
        await self._save_chat_turn(
            "INSERT INTO item_chats (id, item_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (uid, item_id, "user", question, uts), (aid, item_id, "assistant", reply_text, ats), bump=True,
        )
        return ItemChatResponse(
            user_message=ItemChatMessage(id=uid, item_id=item_id, role="user", content=question, created_at=uts),
            assistant_message=ItemChatMessage(id=aid, item_id=item_id, role="assistant", content=reply_text, created_at=ats),
            used_vision=used_vision,
        )

    @staticmethod
    async def _fetch_cited_rows_map(conn: aiosqlite.Connection, item_ids: Iterable[str]) -> dict[str, Any]:
        rows = await _fetch_in_chunks(
            conn, "SELECT id, parsed_title, source_type, category FROM items WHERE id IN ({ph})", item_ids
        )
        return {r["id"]: r for r in rows}

    async def _hydrate_cited_items(self, item_ids: list[str], *, preserve_deleted: bool = True) -> list[KbCitedItem]:
        if not item_ids:
            return []
        async with self.db.connect() as conn:
            row_map = await self._fetch_cited_rows_map(conn, item_ids)
        return _rows_to_cited_items(item_ids, row_map, preserve_deleted=preserve_deleted)

    async def list_kb_messages(self) -> list[KbChatMessage]:
        async with self.db.connect() as conn:
            rows = list(reversed(await conn.execute_fetchall(
                "SELECT * FROM kb_chats ORDER BY created_at DESC, id DESC LIMIT 60"
            )))
            parsed_ids = [_parse_json_str_list(r["cited_item_ids_json"]) for r in rows]
            all_ids = [iid for ids in parsed_ids for iid in ids if iid]
            row_map = await self._fetch_cited_rows_map(conn, all_ids) if all_ids else {}
        return [
            KbChatMessage(
                id=r["id"], role=r["role"], content=r["content"],
                cited_items=_rows_to_cited_items(cids, row_map, preserve_deleted=True),
                created_at=r["created_at"],
            )
            for r, cids in zip(rows, parsed_ids)
        ]

    async def clear_kb_messages(self) -> None:
        async with self._kb_chat_lock, self.db.connect() as conn:
            await conn.execute("DELETE FROM kb_chats")
            await conn.commit()
            self._kb_chat_epoch += 1

    async def chat_with_kb(
        self, message: str, collection_id: str | None = None,
        source_type: str | None = None, include_quarantined: bool = False,
    ) -> KbChatResponse:
        """Global Knowledge Base cross-item RAG Q&A across saved items or a specific collection."""
        question = (message or "").strip()
        if not question:
            raise ValueError("提问内容不能为空")

        epoch = self._kb_chat_epoch
        q_scope = None if include_quarantined else "trusted"
        async with self.db.connect() as conn:
            hist_rows = await conn.execute_fetchall(
                "SELECT role, content FROM kb_chats ORDER BY created_at DESC, id DESC LIMIT 20"
            )
        history = [{"role": r["role"], "content": r["content"]} for r in reversed(hist_rows)]

        retrieval_query = question
        if len(question) <= 24 and history:
            prev_user = next(
                (h["content"].strip() for h in reversed(history) if h.get("role") == "user" and h.get("content", "").strip()),
                "",
            )
            if prev_user and prev_user != question:
                retrieval_query = f"{prev_user[:120]} {question}"

        selected_ids: list[str] = []
        collection_is_empty = False
        if collection_id:
            col_items = await self.list_items(
                page=1, page_size=7, source_type=source_type, is_archived=None,
                collection_id=collection_id, quality_scope=q_scope,
            )
            if col_items.total == 0:
                collection_is_empty = True
            elif col_items.total <= 6:
                selected_ids = [it.id for it in col_items.items]

        if not selected_ids and not collection_is_empty:
            sem = await self.semantic_search(
                q=retrieval_query, source_type=source_type, is_archived=None,
                collection_id=collection_id, quality_scope=q_scope, limit=6,
            )
            selected_ids = [h.item.id for h in sem.hits[:6]]

        if not selected_ids and not collection_is_empty:
            recent = await self.list_items(
                page=1, page_size=6, source_type=source_type,
                is_archived=None if collection_id else False,
                collection_id=collection_id, quality_scope=q_scope,
            )
            selected_ids = [it.id for it in recent.items]

        context_items: list[dict[str, Any]] = []
        cited_items: list[KbCitedItem] = []
        if selected_ids:
            top_ids = selected_ids[:6]
            async with self.db.connect() as conn:
                rows = await _fetch_in_chunks(conn, f"SELECT {_KB_CONTEXT_COLS} FROM items WHERE id IN ({{ph}})", top_ids)
            row_map = {r["id"]: r for r in rows}
            for iid in top_ids:
                if (r := row_map.get(iid)) is None:
                    continue
                audit_obj = _parse_quality_audit(r["quality_audit_json"])
                context_items.append({
                    "id": r["id"], "title": r["parsed_title"] or "未命名情报",
                    "source_type": r["source_type"], "category": r["category"] or "未分类",
                    "user_note": r["user_note"] or "",
                    "summary_text": _summary_blocks_search_text(r["summary_blocks_json"]) or r["summary_tldr"] or "",
                    "raw_content": r["parsed_content"] or r["raw_text"] or "",
                    "quality_level": r["quality_level"],
                    "verdict_reason": audit_obj.verdict_reason if audit_obj else "",
                })
                cited_items.append(_row_to_cited_item(r))

        reply_text = await self.llm_service.chat_with_kb(
            question=question, context_items=context_items, history=history
        )
        uid, uts, aid, ats = new_id(), utc_now_iso(), new_id(), utc_now_iso()
        # Serialize the epoch check and write with clears, never with model inference.
        async with self._kb_chat_lock:
            if self._kb_chat_epoch == epoch:
                await self._save_chat_turn(
                    "INSERT INTO kb_chats (id, role, content, cited_item_ids_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (uid, "user", question, "[]", uts),
                    (aid, "assistant", reply_text, json.dumps([c.id for c in cited_items]), ats),
                )
        return KbChatResponse(
            user_message=KbChatMessage(id=uid, role="user", content=question, cited_items=[], created_at=uts),
            assistant_message=KbChatMessage(id=aid, role="assistant", content=reply_text, cited_items=cited_items, created_at=ats),
        )

    # ------------------------------------------------------------------
    # Item Updates, Facets, Reviews, Snapshots & Notifications
    # ------------------------------------------------------------------

    @staticmethod
    async def _delete_auto_todos(conn: aiosqlite.Connection, item_ids: list[str]) -> None:
        if item_ids:
            ph = ",".join("?" for _ in item_ids)
            await conn.execute(
                f"DELETE FROM todos WHERE item_id IN ({ph}) AND is_completed = 0 AND is_manual = 0", item_ids
            )

    async def update_item(self, item_id: str, payload: ItemUpdateRequest) -> ItemDetail | None:
        updates: list[str] = []
        params: list[Any] = []
        for col, val in (("is_read", payload.is_read), ("is_starred", payload.is_starred), ("is_archived", payload.is_archived)):
            if val is not None:
                updates.append(f"{col} = ?")
                params.append(int(val))

        clean_title = payload.parsed_title.strip() if payload.parsed_title is not None else None
        if clean_title:
            updates.append("parsed_title = ?")
            params.append(clean_title)
        else:
            clean_title = None

        clean_note = payload.user_note.strip() if payload.user_note is not None else None
        if clean_note is not None:
            updates.append("user_note = ?")
            params.append(clean_note)

        clean_cat = (payload.category.strip() or "未分类") if payload.category is not None else None
        if clean_cat is not None:
            updates.append("category = ?")
            params.append(clean_cat)

        clean_tags = _normalize_tags(payload.tags) if payload.tags is not None else None
        if clean_tags is not None:
            updates.append("tags_json = ?")
            params.append(json.dumps(clean_tags, ensure_ascii=False))

        if payload.clear_remind_at:
            updates.append("remind_at = NULL")
        elif payload.remind_at is not None:
            updates.append("remind_at = ?")
            params.append(payload.remind_at.strip() or None)

        if payload.quality_level is not None:
            updates.extend(["quality_level = ?", "quality_override = ?"])
            params.extend([payload.quality_level, 0 if payload.quality_override is False else 1])
        elif payload.quality_override is not None:
            updates.append("quality_override = ?")
            params.append(int(payload.quality_override))
        if payload.quality_override or (payload.quality_level is not None and payload.quality_override is not False):
            updates.extend(["audit_status = 'skipped'", "audit_error = NULL", "audit_next_retry_at = NULL"])

        if updates:
            updates.append("updated_at = ?")
            params.extend([utc_now_iso(), item_id])
            update_sql = f"UPDATE items SET {', '.join(updates)} WHERE id = ?"
            needs_fts = any(x is not None for x in (clean_title, clean_note, payload.category, payload.tags))
            quarantine_todos = payload.quality_level in ("low", "caution")

            if needs_fts:
                fts_sql = (
                    "SELECT rowid, parsed_title, summary_tldr, raw_text, summary_blocks_json, "
                    "parsed_content, parsed_meta_json, user_note, category, tags_json, updated_at FROM items WHERE id = ?"
                )

                async def _prep_fts(row: Any) -> tuple[str, str, str]:
                    eff_title = clean_title if clean_title is not None else (row["parsed_title"] or "")
                    eff_note = clean_note if clean_note is not None else row["user_note"]
                    eff_cat = clean_cat if clean_cat is not None else (row["category"] or "")
                    eff_tags = clean_tags if clean_tags is not None else _item_tags(row["tags_json"])
                    return await self.db.prepare_fts_segments(
                        eff_title, _item_search_text(row, eff_note), " ".join([eff_cat, *eff_tags])
                    )

                # Pre-tokenize FTS off-thread OUTSIDE BEGIN IMMEDIATE, verifying CAS inside the lock.
                for attempt in range(5):
                    async with self.db.connect() as conn:
                        pre_row = await _fetch_one(conn, fts_sql, (item_id,))
                        if not pre_row:
                            return None
                        t_seg, s_seg, g_seg = await _prep_fts(pre_row)
                        await conn.execute("BEGIN IMMEDIATE")
                        chk_row = await _fetch_one(conn, fts_sql, (item_id,))
                        if not chk_row:
                            await conn.rollback()
                            return None
                        if tuple(chk_row) != tuple(pre_row):
                            if attempt < 4:
                                await conn.rollback()
                                continue
                            t_seg, s_seg, g_seg = await _prep_fts(chk_row)
                        await conn.execute(update_sql, params)
                        if quarantine_todos:
                            await self._delete_auto_todos(conn, [item_id])
                        await self.db.write_item_fts(
                            conn, item_id=item_id, title_seg=t_seg, summary_seg=s_seg,
                            tags_seg=g_seg, item_rowid=int(chk_row["rowid"]),
                        )
                        await conn.commit()
                        break
            else:
                async with self.db.connect() as conn:
                    await conn.execute("BEGIN IMMEDIATE")
                    cur = await conn.execute(update_sql, params)
                    if cur.rowcount == 0:
                        await conn.rollback()
                        return None
                    if quarantine_todos:
                        await self._delete_auto_todos(conn, [item_id])
                    await conn.commit()

            if payload.category is not None or payload.tags is not None:
                await self._run_entity_sync([item_id])
            self.db.bump_version()

        return await self.get_detail(item_id)

    @cached_read(1, http_route="get_item_facets")
    async def get_facets(self) -> ItemFacetsResponse:
        """Aggregate active categories, tags, and quarantine/audit counts in SQL with version cache."""
        async with self.db.connect() as conn:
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
        return ItemFacetsResponse(
            categories=cats, tags=tags, quarantine_count=caution_count + low_count,
            caution_count=caution_count, low_count=low_count, unaudited_count=unaudited_count,
        )

    @cached_read(
        6, http_route="get_review_items",
        clock=lambda s: datetime.now(timezone.utc).strftime("%Y%m%d%H%M"),
        bypass=lambda limit=3, refresh=False: refresh,
    )
    async def get_review_data(self, limit: int = 3, refresh: bool = False) -> ReviewResponse:
        """Anti-dust daily review + due/upcoming 'remind me later' items."""
        limit = max(1, min(6, limit))
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        date_key = now_utc.astimezone(get_local_tz(self.settings.tz)).strftime("%Y-%m-%d")

        async with self.db.connect() as conn:
            due_rows = list(await conn.execute_fetchall(
                f"SELECT {_LIST_ITEM_COLS} FROM items i "
                f"WHERE i.is_archived = 0 AND i.remind_at IS NOT NULL AND i.remind_at != '' AND i.remind_at <= ? "
                f"ORDER BY i.remind_at ASC LIMIT 10",
                (now_iso,),
            ))
            upcoming_rows = list(await conn.execute_fetchall(
                f"SELECT {_LIST_ITEM_COLS} FROM items i "
                f"WHERE i.is_archived = 0 AND i.remind_at IS NOT NULL AND i.remind_at > ? "
                f"ORDER BY i.remind_at ASC LIMIT 10",
                (now_iso,),
            ))
            due_ids = {r["id"] for r in due_rows}
            all_pool = [
                r for r in await conn.execute_fetchall(
                    "SELECT id, created_at, last_reviewed_at, signal_score, review_count, is_starred, is_read "
                    "FROM items i WHERE i.is_archived = 0 AND i.status IN ('completed', 'degraded') "
                    "AND (i.quality_level IS NULL OR i.quality_level NOT IN ('low', 'caution')) "
                    "ORDER BY i.created_at ASC LIMIT 200"
                )
                if r["id"] not in due_ids
            ]

            cutoff_age = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
            cutoff_rev = (now_utc - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
            unreviewed = [r for r in all_pool if not r["last_reviewed_at"] or r["last_reviewed_at"] <= cutoff_rev]
            preferred = [r for r in unreviewed if (r["created_at"] or "") <= cutoff_age]
            candidates = preferred if len(preferred) >= limit else (unreviewed or all_pool)

            picks: list[ItemListItem] = []
            if candidates:
                rng = random.Random() if refresh else random.Random(
                    int(hashlib.sha256(f"echobox-review-{date_key}".encode("utf-8")).hexdigest()[:12], 16)
                )
                scored = sorted(
                    (
                        (
                            rng.random()
                            + (0.35 if r["is_starred"] else 0.0)
                            + (0.2 if not r["is_read"] else 0.0)
                            + (0.25 if int(r["signal_score"] or 3) >= 4 else 0.0)
                            - min(0.3, int(r["review_count"] or 0) * 0.06),
                            r["id"],
                        )
                        for r in candidates
                    ),
                    key=lambda x: x[0], reverse=True,
                )
                pick_ids = [iid for _, iid in scored[:limit]]
                cards = await self._fetch_cards_map(conn, pick_ids)
                picks = [cards[iid] for iid in pick_ids if iid in cards]

        return ReviewResponse(
            date_key=date_key,
            due_reminders=[_row_to_list_item(r) for r in due_rows],
            upcoming_reminders=[_row_to_list_item(r) for r in upcoming_rows],
            daily_picks=picks,
        )

    async def mark_reviewed(
        self, item_id: str, clear_reminder: bool = True,
        snooze_hours: int | None = None, spaced_next: bool = False,
    ) -> ItemDetail | None:
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        async with self.db.connect() as conn:
            if spaced_next:
                # Single-statement atomic Ebbinghaus interval update: 3d -> 7d -> 14d -> 30d
                next_reminds = [(now_utc + timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ") for d in (3, 7, 14, 30)]
                cur = await conn.execute(
                    "UPDATE items SET last_reviewed_at = ?, review_count = COALESCE(review_count, 0) + 1, "
                    "is_read = 1, remind_at = CASE COALESCE(review_count, 0) "
                    "WHEN 0 THEN ? WHEN 1 THEN ? WHEN 2 THEN ? ELSE ? END, updated_at = ? WHERE id = ?",
                    (now_iso, *next_reminds, now_iso, item_id),
                )
            elif snooze_hours is not None:
                next_remind = (now_utc + timedelta(hours=snooze_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
                cur = await conn.execute(
                    "UPDATE items SET last_reviewed_at = ?, remind_at = ?, updated_at = ? WHERE id = ?",
                    (now_iso, next_remind, now_iso, item_id),
                )
            else:
                clear_sql = ", remind_at = NULL" if clear_reminder else ""
                cur = await conn.execute(
                    f"UPDATE items SET last_reviewed_at = ?, review_count = COALESCE(review_count, 0) + 1, "
                    f"is_read = 1{clear_sql}, updated_at = ? WHERE id = ?",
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
            row = await _fetch_one(conn, f"SELECT {_SNAPSHOT_COLS} FROM items WHERE id = ?", (item_id,))
        if not row:
            return None
        meta = _parse_json_dict(row["parsed_meta_json"])
        if snap_rel := meta.get("snapshot_path"):
            loaded = await asyncio.to_thread(load_offline_snapshot_sync, str(snap_rel), self.settings.media_path)
            if loaded is not None:
                return loaded
        raw_body = (row["parsed_content"] or row["raw_text"] or "").strip()
        return {
            "version": 1, "saved_at": row["updated_at"] or row["created_at"],
            "source_type": row["source_type"], "original_url": row["raw_url"] or "",
            "title": row["parsed_title"] or "未命名情报", "author": str(meta.get("author") or ""),
            "body_text": raw_body, "paragraphs": [p.strip() for p in raw_body.splitlines() if p.strip()][:500],
            "comments": [], "gallery": meta.get("gallery") if isinstance(meta.get("gallery"), list) else [],
            "fallback_from_parsed": True,
        }

    async def poll_events(self, since_iso: str | None = None) -> PollEventsResponse:
        """Lightweight event feed for Android native notifications (reminders, finished parses, new digests)."""
        now_iso = utc_now_iso()
        events: list[PollEventItem] = []
        async with self.db.connect() as conn:
            for r in await conn.execute_fetchall(
                "SELECT id, parsed_title, summary_tldr, source_type, remind_at FROM items "
                "WHERE is_archived = 0 AND remind_at IS NOT NULL AND remind_at != '' AND remind_at <= ? "
                "ORDER BY remind_at DESC LIMIT 8",
                (now_iso,),
            ):
                events.append(PollEventItem(
                    kind="reminder_due", id=r["id"], title=r["parsed_title"] or "稍后提醒到点了",
                    subtitle=(r["summary_tldr"] or "点击回看这条收藏")[:120],
                    source_type=r["source_type"], timestamp=r["remind_at"] or now_iso,
                ))

            if since := (since_iso or "").strip():
                for c in await conn.execute_fetchall(
                    "SELECT id, parsed_title, summary_tldr, source_type, COALESCE(completed_at, updated_at) AS done_at "
                    "FROM items WHERE status IN ('completed', 'degraded') AND completed_at IS NOT NULL AND completed_at > ? "
                    "ORDER BY completed_at DESC LIMIT 5",
                    (since,),
                ):
                    events.append(PollEventItem(
                        kind="item_completed", id=c["id"], title=c["parsed_title"] or "AI 解析完成",
                        subtitle=(c["summary_tldr"] or "点击查看结构化总结")[:120],
                        source_type=c["source_type"], timestamp=c["done_at"] or now_iso,
                    ))
                for d in await conn.execute_fetchall(
                    "SELECT id, digest_type, title, created_at FROM digests "
                    "WHERE status = 'completed' AND created_at > ? ORDER BY created_at DESC LIMIT 3",
                    (since,),
                ):
                    events.append(PollEventItem(
                        kind="digest_ready", id=d["id"], title=d["title"] or "新日报已送达",
                        subtitle="点击打开今日/本周情报汇总", source_type=d["digest_type"],
                        timestamp=d["created_at"] or now_iso,
                    ))

            open_todos_count = await _fetch_int(conn, "SELECT COUNT(*) FROM todos WHERE is_completed = 0")

        return PollEventsResponse(server_time=now_iso, events=events, open_todos_count=open_todos_count)

    # ------------------------------------------------------------------
    # Retry, Quality Audit, Batch Operations, Delete & Export
    # ------------------------------------------------------------------

    async def retry_item(self, item_id: str, reparse: bool = True) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "UPDATE items SET status = ?, error_message = NULL, retry_at = NULL, "
                "retry_count = 0, retry_reparse = ?, updated_at = ? WHERE id = ?",
                (ItemStatus.PENDING, int(reparse), utc_now_iso(), item_id),
            )
            await conn.commit()
            if cur.rowcount == 0:
                return False
        self.db.bump_version()
        await self.queue_worker.enqueue(item_id=item_id, reparse=reparse)
        return True

    async def _save_audit_requests(self, conn: aiosqlite.Connection, ids: list[str]) -> None:
        # Hold the write lock from enqueue through commit so a fast worker cannot
        # finish and then have its result reset to pending by this request.
        if ids:
            await conn.executemany(
                """UPDATE items SET audit_status='pending', audit_attempts=0,
                   audit_next_retry_at=NULL, audit_error=NULL
                   WHERE id=? AND quality_override=0 AND status IN ('completed','degraded')""",
                [(iid,) for iid in ids],
            )
        await conn.commit()
        if ids:
            self.db.bump_version()

    async def audit_item(self, item_id: str) -> bool | None:
        """Re-run ONLY Stage-2 quality & critical audit on a single item without re-scraping."""
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await _fetch_one(
                conn, "SELECT updated_at, quality_level, quality_override FROM items WHERE id = ?", (item_id,)
            )
            if not row:
                await conn.rollback()
                return None
            queued = await self.queue_worker.enqueue(
                item_id=item_id, reparse=False, audit_only=True, force_audit=True,
                audit_baseline=(row["updated_at"], row["quality_level"], bool(row["quality_override"])),
            )
            await self._save_audit_requests(conn, [item_id] if queued else [])
            return queued

    async def audit_backfill_unaudited(self, limit: int = 200) -> AuditBackfillResponse:
        """Queue Stage-2 quality audit in background for historical completed items lacking an audit."""
        limit = max(1, min(500, limit))
        accepted = []
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            rows = await conn.execute_fetchall(
                "SELECT id FROM items WHERE status IN ('completed', 'degraded') "
                "AND quality_level IS NULL AND quality_override = 0 ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
            already = await _fetch_int(conn, "SELECT COUNT(*) FROM items WHERE quality_level IS NOT NULL")
            for row in rows:
                if await self.queue_worker.enqueue(
                    item_id=row["id"], reparse=False, audit_only=True, force_audit=False, priority=3
                ):
                    accepted.append(row["id"])
            await self._save_audit_requests(conn, accepted)

        msg = (
            f"已将 {len(accepted)} 条历史收藏加入后台鉴真队列（仅执行第 2 阶段审稿，不重抓网页）"
            if accepted else "当前没有需要新加入队列的历史收藏。"
        )
        return AuditBackfillResponse(queued=len(accepted), already_audited=already, message=msg)

    async def batch_archive_quarantine(self, level: str = "low") -> int:
        """Archive active items in the quarantine sub-library by level ('low' / 'caution' / 'all')."""
        predicate = {"caution": "quality_level = 'caution'", "all": "quality_level IN ('low', 'caution')"}.get(
            level, "quality_level = 'low'"
        )
        async with self.db.connect() as conn:
            cur = await conn.execute(
                f"UPDATE items SET is_archived = 1, updated_at = ? WHERE is_archived = 0 AND {predicate}",
                (utc_now_iso(),),
            )
            await conn.commit()
            affected = int(cur.rowcount or 0)
        if affected > 0:
            self.db.bump_version()
        return affected

    async def _batch_add_tag(self, conn: aiosqlite.Connection, ids: list[str], tag: str, now: str) -> list[str]:
        ph = ",".join("?" for _ in ids)
        sql = (
            f"SELECT rowid, id, parsed_title, summary_tldr, raw_text, summary_blocks_json, "
            f"parsed_content, parsed_meta_json, user_note, category, tags_json FROM items WHERE id IN ({ph}) ORDER BY id"
        )

        def prepare(rows: Any) -> tuple[list[tuple[str, str, str]], list[tuple[Any, ...]]]:
            seg = segment_for_fts
            updates, documents = [], []
            for row in rows:
                tags = _item_tags(row["tags_json"])
                if tag in tags or len(tags) >= 16:
                    continue
                tags.append(tag)
                updates.append((json.dumps(tags, ensure_ascii=False), now, row["id"]))
                documents.append((
                    row["rowid"], row["id"], seg(row["parsed_title"]),
                    seg(_item_search_text(row, row["user_note"])),
                    seg(" ".join([row["category"] or "", *tags])),
                ))
            return updates, documents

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
        ids = _unique_nonempty(x.strip() for x in req.item_ids if x)[:100]
        if not ids:
            return BatchItemsResponse(action=req.action, affected=0, total_requested=0)
        now, ph = utc_now_iso(), ",".join("?" for _ in ids)

        if req.action == "delete":
            rel_paths: set[str] = set()
            async with self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                rows = await conn.execute_fetchall(
                    f"SELECT id, media_path, thumb_path, parsed_meta_json FROM items WHERE id IN ({ph})", ids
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
                await asyncio.to_thread(_unlink_media_paths_sync, self.settings.media_path, rel_paths, logger)
            return BatchItemsResponse(action=req.action, affected=affected, total_requested=len(ids))

        affected = 0
        tag_synced_ids: list[str] = []
        toggle_map = {"star": ("is_starred", 1), "unstar": ("is_starred", 0), "archive": ("is_archived", 1), "unarchive": ("is_archived", 0)}
        async with self.db.connect() as conn:
            if req.action in ("read", "unread"):
                val = int(req.action == "read")
                cur = await conn.execute(
                    f"UPDATE items SET is_read = ?, updated_at = ? WHERE id IN ({ph}) AND is_read != ?", [val, now, *ids, val]
                )
                affected = int(cur.rowcount or 0)
            elif req.action in toggle_map:
                col, val = toggle_map[req.action]
                cur = await conn.execute(f"UPDATE items SET {col} = ?, updated_at = ? WHERE id IN ({ph})", [val, now, *ids])
                affected = int(cur.rowcount or 0)
            elif req.action == "add_collection":
                cid = (req.collection_id or "").strip()
                if not cid:
                    raise ValueError("请指定目标专题合集 ID")
                await conn.execute("BEGIN IMMEDIATE")
                if not await _fetch_one(conn, "SELECT 1 FROM collections WHERE id = ?", (cid,)):
                    await conn.rollback()
                    raise ValueError("目标专题合集不存在")
                cur = await conn.execute(
                    "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) "
                    f"SELECT ?, id, ? FROM items WHERE id IN ({ph})",
                    [cid, now, *ids],
                )
                affected = cur.rowcount
                if affected > 0:
                    await conn.execute("UPDATE collections SET updated_at = ? WHERE id = ?", (now, cid))
            elif req.action == "add_tag":
                clean_tag = _normalize_tag(req.tag or "")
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
                    await self._delete_auto_todos(conn, ids)
            await conn.commit()

        await self._run_entity_sync(tag_synced_ids)
        if affected > 0:
            self.db.bump_version()
        return BatchItemsResponse(action=req.action, affected=affected, total_requested=len(ids))

    async def delete_item(self, item_id: str) -> bool:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await _fetch_one(conn, "SELECT media_path, thumb_path, parsed_meta_json FROM items WHERE id = ?", (item_id,))
            if not row:
                await conn.rollback()
                return False
            await conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            await conn.commit()
        self.db.bump_version()
        if rel_paths := _extract_item_media_paths(row):
            await asyncio.to_thread(_unlink_media_paths_sync, self.settings.media_path, rel_paths, logger)
        return True

    async def export_markdown(self, item_id: str) -> str | None:
        detail = await self.get_detail(item_id)
        if not detail:
            return None
        lines = [
            f"# {detail.parsed_title or '未命名情报'}", "",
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
            lvl = _QUALITY_LEVEL_LABELS.get(detail.quality_level or qa.quality_level, "一般参考")
            lines.extend(["", "## AI 鉴真与批判审视", "", f"- **评级**：{lvl}（信号分 {qa.signal_score}/5）"])
            for lbl, val in (
                ("核心定性", qa.verdict_reason),
                ("风险标签", " / ".join(qa.red_flags) if qa.red_flags else ""),
                ("安全警示", qa.safety_warning),
                ("真伪核查", qa.fact_check),
            ):
                if val:
                    lines.append(f"- **{lbl}**：{val}")
            lines.extend(f"- **批判视角**：{cp}" for cp in qa.critical_counterpoints)

        for blk in (detail.summary_blocks or {}).get("blocks") or []:
            btype = blk.get("type")
            lines.extend(["", f"## {blk.get('title') or '分块详情'}", ""])
            if btype == "key_points":
                lines.extend(f"- {pt}" for pt in blk.get("items") or [])
            elif btype == "timeline":
                lines.extend(f"- **[{e.get('time_label', '00:00')}]** {e.get('summary', '')}" for e in blk.get("items") or [])
            elif btype == "comments_insight":
                if blk.get("sentiment"):
                    lines.append(f"*评论区氛围：{blk['sentiment']}*\n")
                lines.extend(f"- {c}" for c in blk.get("items") or [])
            elif btype == "entities":
                lines.extend(f"- **{e.get('label', '')}**：{e.get('value', '')}" for e in blk.get("items") or [])
            elif btype == "note_highlight":
                lines.append(blk.get("content", ""))
            elif btype == "markdown_fallback":
                lines.append(blk.get("markdown", ""))

        if detail.todos:
            lines.extend(["", "## 提取待办", ""])
            for td in detail.todos:
                due = f"（{td.due_hint}）" if td.due_hint else ""
                lines.append(f"- [{'x' if td.is_completed else ' '}] {td.title}{due}")
        return "\n".join(lines).strip() + "\n"
