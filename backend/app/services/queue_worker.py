from __future__ import annotations

import asyncio
import copy
import itertools
import json
import logging
import time

import httpx
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

from app.connectors.registry import ConnectorRegistry
from app.core.config import Settings
from app.core.db import Database
from app.core.events import EventBus
from app.models.domain import ItemStatus, ParsedContent, utc_now_iso
from app.models.schemas import NoteHighlightBlock, QualityAuditOutput, SummaryOutput
from app.parsers.base import ParseInput, ParserContext
from app.parsers.media_utils import load_gallery_attachments
from app.parsers.registry import ParserRegistry
from app.services.item_helpers import (
    _call_with_optional_kwargs,
    _item_tags,
    _load_primary_image_b64_sync,
    _parse_json_dict,
)
from app.services.llm_service import LLMService, MissingModelKey, summary_to_search_text
from app.services.settings_service import SettingsService
from app.services.todo_service import reconcile_suggestions

logger = logging.getLogger(__name__)
_AUDIT_TIMEOUT_SEC = 75.0
_AuditBaseline = tuple[str, str | None, bool]  # updated_at, quality_level, quality_override


def _saved_summary(raw: str | None) -> SummaryOutput | None:
    if not raw:
        return None
    try:
        return SummaryOutput.model_validate_json(raw)
    except ValueError:
        return None


def _unusable_fallback(summary: SummaryOutput, source_title: str) -> bool:
    title = source_title.strip()
    placeholders = {"", summary.title.strip(), title, title[:120], "（模型未返回内容）"}

    def meaningful(text: str) -> bool:
        text = text.strip().lstrip("# ").strip()
        return text not in placeholders and not text.startswith(("{", "[{", "```json"))

    return not (
        meaningful(summary.tldr)
        or any(block.type != "markdown_fallback" or meaningful(block.markdown) for block in summary.blocks)
    )


@dataclass
class QueueJob:
    item_id: str
    reparse: bool = True
    media_bytes: bytes | None = None
    audit_only: bool = False
    force_audit: bool = False
    priority: int = 0
    audit_baseline: _AuditBaseline | None = None


class QueueWorker:
    """Bounded concurrent priority asyncio worker with crash recovery, live stage SSE & post-hooks."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        settings_service: SettingsService,
        parser_registry: ParserRegistry,
        llm_service: LLMService,
        connectors: ConnectorRegistry,
        event_bus: EventBus | None = None,
        concurrency: int = 3,
        job_timeout_sec: float = 300.0,
    ) -> None:
        self.db = db
        self.settings = settings
        self.settings_service = settings_service
        self.parser_registry = parser_registry
        self.llm_service = llm_service
        self.connectors = connectors
        self.event_bus = event_bus
        self.concurrency = max(1, min(6, concurrency))
        self.job_timeout_sec = max(30.0, job_timeout_sec)
        self._queue: asyncio.PriorityQueue[tuple[int, int, QueueJob]] = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._queued_jobs: dict[str, QueueJob] = {}
        self._delayed: dict[str, asyncio.TimerHandle] = {}
        self._active_ids: set[str] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False
        self._post_hooks: list[Callable[[str], Awaitable[None]]] = []

    def add_post_hook(self, hook: Callable[[str], Awaitable[None]]) -> None:
        self._post_hooks.append(hook)

    @property
    def is_running(self) -> bool:
        return self._running and any(not t.done() for t in self._tasks)

    @property
    def pending_count(self) -> int:
        return len(self._queued_jobs)

    @property
    def active_count(self) -> int:
        return len(self._active_ids)

    def _emit_stage(self, item_id: str, stage: str, detail: str = "") -> None:
        if self.event_bus is not None:
            self.event_bus.set_stage(item_id, stage, detail)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        await self.recover_pending()
        self._tasks = [
            asyncio.create_task(self._run_loop(idx), name=f"echobox-worker-{idx}")
            for idx in range(self.concurrency)
        ]

    async def stop(self) -> None:
        self._running = False
        for iid, timer in self._delayed.items():
            timer.cancel()
            self._queued_jobs.pop(iid, None)
        self._delayed.clear()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks = []

    async def enqueue(
        self,
        item_id: str,
        reparse: bool = True,
        media_bytes: bytes | None = None,
        audit_only: bool = False,
        force_audit: bool = False,
        priority: int | None = None,
        audit_baseline: _AuditBaseline | None = None,
    ) -> None:
        eff_priority = priority if priority is not None else (3 if (audit_only and not force_audit) else (1 if audit_only else 0))
        existing = self._queued_jobs.get(item_id)
        if existing is not None:
            # Allow upgrading a queued audit_only job to a full reparse/retry job
            if audit_only and not existing.audit_only:
                return
            if (item_id not in self._delayed and existing.audit_only == audit_only
                    and eff_priority >= existing.priority and existing.reparse == reparse):
                if force_audit:
                    existing.force_audit = True
                    existing.audit_baseline = audit_baseline
                return
        if item_id in self._active_ids and audit_only and not force_audit:
            return
        timer = self._delayed.pop(item_id, None)
        if timer:
            timer.cancel()
        job = QueueJob(
            item_id=item_id,
            reparse=reparse,
            media_bytes=media_bytes,
            audit_only=audit_only,
            force_audit=force_audit,
            priority=eff_priority,
            audit_baseline=audit_baseline,
        )
        self._queued_jobs[item_id] = job
        if item_id not in self._active_ids:
            self._queue.put_nowait((eff_priority, next(self._seq), job))
        if not audit_only:
            self._emit_stage(item_id, "queued", "已加入高优处理队列")

    async def recover_pending(self) -> int:
        """Re-enqueue items stuck in pending/processing after an unexpected restart."""
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT id, retry_at, retry_reparse FROM items WHERE status IN (?, ?) ORDER BY created_at ASC",
                (ItemStatus.PENDING, ItemStatus.PROCESSING),
            )
            rows = await cur.fetchall()
        recovered = 0
        for row in rows:
            iid = row["id"]
            if iid not in self._queued_jobs and iid not in self._active_ids:
                self._schedule(iid, bool(row["retry_reparse"]), row["retry_at"] or 0)
                recovered += 1
        if recovered:
            logger.info("Recovered %d pending items into worker queue", recovered)
        return recovered

    def _schedule(self, iid: str, reparse: bool, due: float) -> None:
        job = QueueJob(item_id=iid, reparse=reparse, priority=1)
        self._queued_jobs[iid] = job

        def ready() -> None:
            self._delayed.pop(iid, None)
            if self._queued_jobs.get(iid) is job and iid not in self._active_ids:
                self._queue.put_nowait((job.priority, next(self._seq), job))

        delay = min(300, due - time.time())
        if delay > 0:
            self._delayed[iid] = asyncio.get_running_loop().call_later(delay, ready)
        else:
            ready()

    @staticmethod
    def _retry_delay(exc: Exception, attempts: int) -> float | None:
        # Bound both the provider's delay and the total number of attempts.
        if attempts >= 3:
            return None
        delay = 5.0 * 4 ** attempts
        if LLMService._is_retryable_error(exc):
            response = getattr(exc, "response", None)
            if response is None:
                return delay
        elif isinstance(exc, httpx.HTTPStatusError):
            response = exc.response
        elif isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
            return delay
        else:
            return None
        if response is not None:
            if response.status_code not in {408, 429, 500, 502, 503, 504}:
                return None
            value = response.headers.get("retry-after", "")
            if value.isascii() and value.isdigit() and len(value) <= 9:
                delay = max(delay, min(300, int(value)))
        return delay

    async def _record_failure(self, job: QueueJob, exc: Exception) -> None:
        # Never persist exception text: provider URLs may carry credentials.
        logger.warning("Job %s stopped (%s)", job.item_id, type(exc).__name__)
        if job.audit_only:
            return
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await (await conn.execute(
                "SELECT status, retry_count, retry_reparse FROM items WHERE id=?", (job.item_id,)
            )).fetchone()
            if not row or row["status"] != ItemStatus.PROCESSING:
                await conn.rollback()
                return  # Deleted, explicitly resubmitted or committed before a slow post-hook.
            delay = self._retry_delay(exc, row["retry_count"])
            due = time.time() + delay if delay else None
            message = f"服务暂时不可用，{int(delay)} 秒后重试" if due else "处理失败，请检查来源及服务设置后重试"
            await conn.execute(
                """UPDATE items SET status=?, retry_count=retry_count+?, retry_at=?,
                   error_message=?, updated_at=? WHERE id=?""",
                (ItemStatus.PENDING if due else ItemStatus.FAILED, int(bool(due)), due,
                 message, utc_now_iso(), job.item_id),
            )
            await conn.commit()
            self.db.bump_version()
        pending = self._queued_jobs.get(job.item_id)
        if due and (pending is None or pending.audit_only):
            self._schedule(job.item_id, bool(row["retry_reparse"]), due)
        self._emit_stage(job.item_id, "queued" if due else "failed", message)

    async def _run_loop(self, worker_idx: int) -> None:
        while self._running:
            try:
                _prio, _seq, job = await self._queue.get()
                latest = self._queued_jobs.get(job.item_id)
                if latest is not job:
                    # Superseded by a newer/upgraded job for the same item_id
                    self._queue.task_done()
                    continue
                self._queued_jobs.pop(job.item_id, None)
                self._active_ids.add(job.item_id)
                try:
                    await asyncio.wait_for(self.process_item(job), timeout=self.job_timeout_sec)
                except Exception as exc:
                    try:
                        await self._record_failure(job, exc)
                    except Exception as save_error:
                        logger.error("Worker %d could not store failure for %s (%s)",
                                     worker_idx, job.item_id, type(save_error).__name__)
                finally:
                    self._active_ids.discard(job.item_id)
                    # Follow-up work may have been queued during this run. Only
                    # make it available after the current job has finished.
                    pending = self._queued_jobs.get(job.item_id)
                    if pending is not None and job.item_id not in self._delayed:
                        self._queue.put_nowait((pending.priority, next(self._seq), pending))
                    self._queue.task_done()
            except asyncio.CancelledError:
                break

    def _safe_unlink(self, item_id: str, rel_path: str | None) -> None:
        if not rel_path:
            return
        try:
            media_root_resolved = self.settings.media_path.resolve()
            f = (media_root_resolved / rel_path).resolve()
            if not f.name.startswith((item_id + "_", item_id + ".")):
                return
            if f.is_relative_to(media_root_resolved) and f.is_file():
                f.unlink()
        except Exception as exc:
            logger.debug("Failed to unlink media file %s: %s", rel_path, exc)

    def _unlink_many(self, item_id: str, rel_paths: Iterable[str | None]) -> None:
        for rel in rel_paths:
            self._safe_unlink(item_id, rel)

    @staticmethod
    def _parse_directive_json(raw: str | None) -> dict[str, Any] | None:
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return obj if isinstance(obj, dict) else None

    @staticmethod
    def _extract_gallery_paths(meta: dict | None) -> set[str]:
        out: set[str] = set()
        for g in (meta or {}).get("gallery") or []:
            if isinstance(g, dict) and g.get("path"):
                out.add(str(g["path"]))
            elif isinstance(g, str) and g:
                out.add(g)
        return out

    async def _cached_content(
        self, row: Any, meta: dict[str, Any], max_article_images: int,
    ) -> ParsedContent:
        image_b64 = None
        if row["source_type"] == "image" and row["media_path"]:
            loaded = await asyncio.to_thread(
                _load_primary_image_b64_sync, self.settings.media_path, row["media_path"]
            )
            if loaded is not None:
                image_b64 = loaded[0]
        gallery = meta.get("gallery")
        images = []
        if gallery:
            images = await asyncio.to_thread(
                load_gallery_attachments, gallery, media_root=self.settings.media_path, max_images=max_article_images,
            )
        reason = row["degraded_reason"]
        return ParsedContent(
            source_type=row["source_type"] or "text",
            title=row["parsed_title"] or "未命名情报",
            content=row["parsed_content"] or row["raw_text"] or "",
            meta=meta,
            media_path=row["media_path"],
            thumb_path=row["thumb_path"],
            degraded_reason=None if reason == "llm_json_fallback" else reason,
            image_base64=image_b64,
            images=images,
        )

    async def _process_audit_only(self, job: QueueJob) -> None:
        """Report a single terminal event, after the audit transaction has finished."""
        try:
            audit = await self._run_audit_only(job)
        except Exception as exc:
            logger.warning("Stage-2 audit-only failed for item %s: %s", job.item_id, type(exc).__name__)
            result = {"ok": False, "status": "failed", "detail": "重新鉴真失败，请稍后重试"}
        else:
            if audit is None:
                result = {"ok": False, "status": "skipped", "detail": "保留现有人工或视觉评级"}
            else:
                result = {
                    "ok": True, "status": "ok",
                    "quality_level": audit.quality_level, "signal_score": audit.signal_score,
                }
        if self.event_bus is not None:
            self.event_bus.publish("item_audited", {"item_id": job.item_id, **result})

    async def _run_audit_only(self, job: QueueJob) -> QualityAuditOutput | None:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM items WHERE id = ?", (job.item_id,))
            row = await cur.fetchone()
            if not row:
                raise LookupError("Item no longer exists")
            if not job.force_audit and row["quality_override"]:
                return None
            baseline = job.audit_baseline or (row["updated_at"], row["quality_level"], bool(row["quality_override"]))

        llm_meta = _parse_json_dict(row["parsed_meta_json"])
        llm_meta.setdefault("user_note", row["user_note"] or "")
        llm_meta.setdefault("connector", row["connector"] or "")
        if row["canonical_url"]:
            llm_meta.setdefault("canonical_url", row["canonical_url"])
        if row["raw_url"]:
            llm_meta.setdefault("raw_url", row["raw_url"])
        parsed = await self._cached_content(row, llm_meta, await self.settings_service.get_max_article_images())
        missing_image = parsed.source_type == "image" and parsed.image_base64 is None
        if missing_image and _parse_json_dict(row["quality_audit_json"]).get("evidence_scope") == "visual":
            return None

        audit = await asyncio.wait_for(
            _call_with_optional_kwargs(
                self.llm_service.audit_item_quality,
                parsed,
                _saved_summary(row["summary_blocks_json"]),
                include_gallery=True,
                raw_url=row["raw_url"],
                user_note=row["user_note"],
                item_id=job.item_id,
            ),
            timeout=_AUDIT_TIMEOUT_SEC,
        )

        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            fresh_cur = await conn.execute(
                "SELECT quality_level, quality_override, updated_at, quality_audit_json FROM items WHERE id = ?",
                (job.item_id,),
            )
            fresh = await fresh_cur.fetchone()
            if not fresh:
                await conn.rollback()
                raise LookupError("Item no longer exists")
            current = (fresh["updated_at"], fresh["quality_level"], bool(fresh["quality_override"]))
            if (
                (fresh["quality_override"] and (not job.force_audit or current != baseline))
                or (missing_image and _parse_json_dict(fresh["quality_audit_json"]).get("evidence_scope") == "visual")
            ):
                await conn.rollback()
                return None
            await conn.execute(
                """
                UPDATE items
                SET quality_level = ?, signal_score = ?, quality_audit_json = ?,
                    quality_override = 0, updated_at = ?
                WHERE id = ?
                """,
                (
                    audit.quality_level,
                    audit.signal_score,
                    audit.model_dump_json(),
                    now,
                    job.item_id,
                ),
            )
            if audit.quality_level in ("low", "caution"):
                await conn.execute(
                    "DELETE FROM todos WHERE item_id = ? AND is_completed = 0 AND is_manual = 0",
                    (job.item_id,),
                )
            await conn.commit()
            self.db.bump_version()
        return audit

    async def process_item(self, job: QueueJob) -> None:
        if job.audit_only:
            await self._process_audit_only(job)
            return

        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute("SELECT * FROM items WHERE id = ?", (job.item_id,))
            row = await cur.fetchone()
            if not row:
                await conn.rollback()
                return
            orig_title = row["parsed_title"]
            orig_cat = row["category"]
            orig_tags = row["tags_json"]
            orig_note = row["user_note"]
            orig_updated_at = row["updated_at"]
            processing_updated_at = utc_now_iso()
            dir_cur = await conn.execute(
                "SELECT directive_json FROM item_ai_directives WHERE item_id = ?",
                (job.item_id,),
            )
            dir_row = await dir_cur.fetchone()
            await conn.execute(
                """
                UPDATE items
                SET status = ?, error_message = NULL, retry_at = NULL,
                    retry_reparse = ?, updated_at = ?
                WHERE id = ?
                """,
                (ItemStatus.PROCESSING, int(job.reparse), processing_updated_at, job.item_id),
            )
            await conn.commit()

        directive = self._parse_directive_json(dir_row["directive_json"] if dir_row else None)
        extra_meta = _parse_json_dict(row["parsed_meta_json"])
        source_type = row["source_type"]
        degraded_reason: str | None = None
        did_reparse = bool(job.reparse or not row["parsed_content"])
        old_media_path = row["media_path"]
        old_thumb_path = row["thumb_path"]
        old_snapshot_path = extra_meta.get("snapshot_path")
        old_gallery = self._extract_gallery_paths(extra_meta)
        old_files = old_gallery | {path for path in (old_media_path, old_thumb_path, old_snapshot_path) if path}
        old_content = (row["parsed_content"] or "").strip()
        had_good_history = bool(
            not row["degraded_reason"] and old_content
            and (len(old_content) >= 80 or old_gallery or old_snapshot_path)
        )
        preserve_history = False
        newly_created_files: set[str] = set()

        max_article_images = await self.settings_service.get_max_article_images()
        asr_config = await self.settings_service.get_asr_config()

        # Step 1: Parse or reuse previously parsed content
        if did_reparse:
            self._emit_stage(job.item_id, "parsing", f"正在解析 {source_type} 原始正文与媒体")
            cookies = await self.settings_service.get_cookies()
            ctx = ParserContext(
                settings=self.settings,
                media_root=self.settings.media_path,
                cookies=cookies,
                wecom_connector=self.connectors.wecom if self.connectors.wecom.is_enabled() else None,
                wecom_kf_connector=self.connectors.wecom_kf if self.connectors.wecom_kf.is_enabled() else None,
                max_article_images=max_article_images,
                asr_config=asr_config,
            )
            # Direct-image URL items keep raw_url; allow WebParser re-fetch on explicit reparse
            resolve_explicit = None if (source_type == "image" and row["raw_url"]) else source_type
            parser = self.parser_registry.resolve(row["raw_url"], explicit_source_type=resolve_explicit)
            parsed = await parser.parse(
                ParseInput(
                    item_id=job.item_id,
                    source_type=source_type,
                    raw_url=row["raw_url"],
                    raw_text=row["raw_text"],
                    user_note=row["user_note"],
                    media_bytes=job.media_bytes,
                    media_path=row["media_path"],
                    extra_meta=copy.deepcopy(extra_meta),
                ),
                ctx,
            )
            degraded_reason = parsed.degraded_reason

            new_gallery = self._extract_gallery_paths(parsed.meta)
            new_snapshot_path = (parsed.meta or {}).get("snapshot_path")
            new_files = new_gallery | {
                path for path in (parsed.media_path, parsed.thumb_path, new_snapshot_path) if path
            }
            newly_created_files = new_files - old_files
            if had_good_history and degraded_reason:
                preserve_history = True
                extra_meta["last_reparse_error"] = degraded_reason
                if newly_created_files:
                    await asyncio.to_thread(self._unlink_many, job.item_id, newly_created_files)
                    newly_created_files.clear()
            else:
                extra_meta.pop("last_reparse_error", None)

        if not did_reparse or preserve_history:
            parsed = await self._cached_content(row, extra_meta, max_article_images)
            degraded_reason = parsed.degraded_reason

        recovered_from_degraded = bool(
            did_reparse and not preserve_history and not degraded_reason
            and (row["degraded_reason"] or len(old_content) < 120)
            and len((parsed.content or "").strip()) >= 120
        )

        # Step 2: Only an active job may transfer ownership of its new files to the row.
        merged_meta = {**extra_meta, **(parsed.meta or {})}
        if did_reparse and not preserve_history:
            merged_meta["gallery"] = (parsed.meta or {}).get("gallery", [])
        has_snap = int(bool(merged_meta.get("snapshot_path")))
        effective_media = parsed.media_path or old_media_path
        effective_thumb = parsed.thumb_path or old_thumb_path
        try:
            async with self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                fresh = await (await conn.execute(
                    "SELECT parsed_title, status, updated_at FROM items WHERE id = ?", (job.item_id,)
                )).fetchone()
                if not fresh or fresh["status"] == ItemStatus.PENDING:
                    await conn.rollback()
                    return
                if fresh["updated_at"] != processing_updated_at:
                    logger.debug("Item %s changed during parse (initial revision %s)", job.item_id, orig_updated_at)
                keep_title = preserve_history or fresh["parsed_title"] != orig_title
                expected_title = fresh["parsed_title"] if keep_title else parsed.title
                await conn.execute(
                    """
                    UPDATE items
                    SET source_type = ?, parsed_title = ?, parsed_content = ?, retry_reparse = 0,
                        degraded_reason = ?, parsed_meta_json = ?, has_snapshot = ?,
                        media_path = ?, thumb_path = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        parsed.source_type, expected_title, parsed.content, degraded_reason,
                        json.dumps(merged_meta, ensure_ascii=False), has_snap,
                        effective_media, effective_thumb, utc_now_iso(), job.item_id,
                    ),
                )
                try:
                    await conn.commit()
                except asyncio.CancelledError:
                    # SQLite may still complete the commit on its worker thread.
                    newly_created_files.clear()
                    raise
                newly_created_files.clear()
        finally:
            if newly_created_files:
                await asyncio.to_thread(self._unlink_many, job.item_id, newly_created_files)

        self.db.bump_version()
        if did_reparse and not preserve_history:
            retained = self._extract_gallery_paths(merged_meta) | {
                effective_media, effective_thumb, merged_meta.get("snapshot_path")
            }
            stale_files = old_files - retained
            if stale_files:
                await asyncio.to_thread(self._unlink_many, job.item_id, stale_files)

        if self.event_bus is not None:
            self.event_bus.publish(
                "item_parsed",
                {
                    "item_id": job.item_id,
                    "source_type": parsed.source_type,
                    "parsed_title": expected_title,
                    "thumb_path": effective_thumb,
                    "media_path": effective_media,
                    "has_snapshot": bool(has_snap),
                },
            )

        if keep_title and expected_title:
            parsed.title = expected_title
        # Enrich in-memory meta for LLM prompt builder without polluting stored parsed_meta_json
        llm_meta = dict(merged_meta)
        llm_meta["user_note"] = row["user_note"] or ""
        llm_meta["connector"] = row["connector"] or ""
        if row["canonical_url"]:
            llm_meta.setdefault("canonical_url", row["canonical_url"])
        if row["raw_url"]:
            llm_meta.setdefault("raw_url", row["raw_url"])
        parsed.meta = llm_meta

        # New textual captures are usable without a model. Keep retry failures,
        # prior summaries and media requiring recognition distinct from this path.
        audit: QualityAuditOutput | None = None
        local_only = False
        previous = _saved_summary(row["summary_blocks_json"])
        replaced_placeholder = (
            did_reparse and not preserve_history and not degraded_reason
            and (row["degraded_reason"] or not old_content) and bool((parsed.content or "").strip())
        )
        had_good_summary = bool(
            previous and row["degraded_reason"] != "llm_json_fallback" and not replaced_placeholder
            and (previous.tldr.strip() or any(b.type != "markdown_fallback" for b in previous.blocks))
        )
        self._emit_stage(job.item_id, "summarizing", "整理收藏")
        try:
            summary, used_fallback = await _call_with_optional_kwargs(
                self.llm_service.summarize_item,
                parsed,
                directive=directive,
                created_at=row["created_at"],
                item_id=job.item_id,
            )
        except MissingModelKey:
            text = parsed.content.strip()
            if not text or parsed.source_type == "image" or row["summary_blocks_json"]:
                raise
            local_only = used_fallback = True
            summary = SummaryOutput(
                title=parsed.title,
                tldr=text[:160],
                blocks=[NoteHighlightBlock(title="原文摘录", content=text[:1200])],
            )
        else:
            if had_good_summary and used_fallback and _unusable_fallback(summary, parsed.title):
                # Only finalize this attempt. A new pending retry owns its own status.
                now = utc_now_iso()
                async with self.db.connect() as conn:
                    cur = await conn.execute(
                        """UPDATE items SET status = ?, completed_at = ?, updated_at = ?
                           WHERE id = ? AND status = ?""",
                        (ItemStatus.DEGRADED if degraded_reason else ItemStatus.COMPLETED,
                         now, now, job.item_id, ItemStatus.PROCESSING),
                    )
                    await conn.commit()
                if cur.rowcount:
                    self.db.bump_version()
                    self._emit_stage(job.item_id, "failed", "重新总结失败，已保留原摘要")
                return
            if used_fallback and not degraded_reason:
                degraded_reason = "llm_json_fallback"
            self._emit_stage(job.item_id, "auditing", "核对内容与风险")
            try:
                audit = await asyncio.wait_for(
                    _call_with_optional_kwargs(
                        self.llm_service.audit_item_quality,
                        parsed,
                        summary,
                        raw_url=row["raw_url"],
                        user_note=row["user_note"],
                        item_id=job.item_id,
                    ),
                    timeout=_AUDIT_TIMEOUT_SEC,
                )
            except Exception as audit_exc:
                logger.warning(
                    "Stage-2 quality audit skipped for item %s: %s",
                    job.item_id,
                    type(audit_exc).__name__,
                )

        final_status = ItemStatus.DEGRADED if degraded_reason else ItemStatus.COMPLETED
        # Patch just the marker so metadata added during inference survives. JSON null removes it.
        meta_patch = json.dumps({"local_summary_only": True if local_only else None})

        # Pre-tokenize outside the write lock. Repeat only for changed inputs.
        suggested_title = expected_title if keep_title else (summary.title or parsed.title)
        suggested_cat = summary.category or "未分类"
        suggested_tags = json.dumps(summary.tags, ensure_ascii=False)
        note_hint = orig_note or ""

        async def prepare_fts(
            title: str, category: str, tags: str, note: str
        ) -> tuple[str, tuple[str, str, str]]:
            # The summary search text also includes its title.
            saved = summary.model_copy(update={"title": title}) if title and title != summary.title else summary
            base = parsed.content if local_only else summary_to_search_text(saved)
            text = f"{base}\n{note}".strip() if note else base
            segments = await self.db.prepare_fts_segments(
                title or "", text, " ".join([category or "", *_item_tags(tags)])
            )
            return saved.model_dump_json(), segments

        pre_values = (suggested_title, suggested_cat, suggested_tags, note_hint)
        summary_json, segments = await prepare_fts(*pre_values)

        # Step 4: A retry owns the pending row and any files committed in Step 2.
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            fresh_cur = await conn.execute(
                """
                SELECT rowid, status, parsed_title, category, tags_json, user_note,
                       quality_level, signal_score, quality_audit_json, quality_override, updated_at
                FROM items WHERE id = ?
                """,
                (job.item_id,),
            )
            fresh_row = await fresh_cur.fetchone()
            if not fresh_row or fresh_row["status"] == ItemStatus.PENDING:
                await conn.rollback()
                return

            final_title = fresh_row["parsed_title"] if fresh_row["parsed_title"] != expected_title else suggested_title
            final_cat = fresh_row["category"] if fresh_row["category"] != orig_cat else suggested_cat
            final_tags = fresh_row["tags_json"] if fresh_row["tags_json"] != orig_tags else suggested_tags
            final_values = (final_title, final_cat, final_tags, fresh_row["user_note"] or "")
            if final_values != pre_values:
                summary_json, segments = await prepare_fts(*final_values)
            title_seg, summary_seg, tags_seg = segments

            if fresh_row["quality_override"] or (audit is None and not recovered_from_degraded):
                eff_quality_level = fresh_row["quality_level"]
                eff_signal_score = fresh_row["signal_score"]
                eff_audit_json = fresh_row["quality_audit_json"]
            elif audit is not None:
                eff_quality_level = audit.quality_level
                eff_signal_score = audit.signal_score
                eff_audit_json = audit.model_dump_json()
            else:
                # The previous verdict covered a missing or degraded body.
                eff_quality_level = None
                eff_signal_score = None
                eff_audit_json = None

            now = utc_now_iso()
            await conn.execute(
                """
                UPDATE items
                SET status = ?, degraded_reason = ?, error_message = NULL,
                    parsed_title = ?, summary_tldr = ?, summary_blocks_json = ?,
                    category = ?, tags_json = ?, parsed_meta_json = json_patch(parsed_meta_json, ?),
                    quality_level = ?, signal_score = ?, quality_audit_json = ?,
                    completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    final_status, degraded_reason, final_title, summary.tldr, summary_json,
                    final_cat, final_tags, meta_patch,
                    eff_quality_level, eff_signal_score, eff_audit_json, now, now, job.item_id,
                ),
            )
            await self.db.write_item_fts(
                conn,
                item_id=job.item_id,
                title_seg=title_seg,
                summary_seg=summary_seg,
                tags_seg=tags_seg,
                item_rowid=int(fresh_row["rowid"]),
            )
            await reconcile_suggestions(
                conn,
                job.item_id,
                summary.extracted_todos,
                now,
                quarantined=eff_quality_level in ("low", "caution"),
                fallback=used_fallback,
            )
            await conn.commit()
            self.db.bump_version()

        # Step 5: Run V4.0 post-completion hooks (Entity Graph indexing + Smart Auto-Routing Rules)
        for hook in self._post_hooks:
            try:
                await hook(job.item_id)
            except Exception as hook_exc:
                logger.warning("Post-completion hook failed for item %s: %s", job.item_id, hook_exc)

        self._emit_stage(
            job.item_id,
            str(final_status),
            final_title or "解析完成",
        )
        if self.event_bus is not None:
            self.event_bus.publish(
                "item_completed",
                {
                    "item_id": job.item_id,
                    "status": str(final_status),
                    "title": final_title or "未命名情报",
                    "source_type": parsed.source_type,
                    "quality_level": eff_quality_level,
                    "signal_score": eff_signal_score,
                },
            )
