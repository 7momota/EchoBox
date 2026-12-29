from __future__ import annotations

import asyncio
import copy
import filecmp
import hashlib
import itertools
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

import httpx
from openai import APITimeoutError

from app.connectors.registry import ConnectorRegistry
from app.core.config import Settings
from app.core.db import Database
from app.core.events import EventBus
from app.models.domain import ItemStatus, ParsedContent, utc_now_iso
from app.models.schemas import NoteHighlightBlock, QualityAuditOutput, SummaryOutput
from app.parsers.base import ParseInput, ParserContext
from app.parsers.media_utils import load_gallery_attachments
from app.parsers.registry import ParserRegistry
from app.parsers.snapshot_utils import run_media_writer
from app.services.item_helpers import (
    _call_with_optional_kwargs,
    _extract_item_media_paths,
    _item_tags,
    _load_primary_image_b64_sync,
    _parse_json_dict,
)
from app.services.llm_service import (
    _MODEL_TIMEOUT_SEC,
    InvalidModelOutput,
    LLMService,
    MissingModelKey,
    audit_evidence_scope,
    is_usable_summary,
    summary_to_search_text,
    usable_images,
)
from app.services.settings_service import SettingsService
from app.services.todo_service import reconcile_suggestions

logger = logging.getLogger(__name__)
# A normal call plus a length retry. The queue owns subsequent transport retries.
_AUDIT_TIMEOUT_SEC = 2 * _MODEL_TIMEOUT_SEC + 15.0
_MAX_AUDIT_ATTEMPTS = 3
_AuditBaseline = tuple[str, str | None, bool]  # updated_at, quality_level, quality_override


def _saved_summary(raw: str | None) -> SummaryOutput | None:
    if not raw:
        return None
    try:
        return SummaryOutput.model_validate_json(raw)
    except ValueError:
        return None


def _unusable_fallback(summary: SummaryOutput, source_title: str) -> bool:
    return not is_usable_summary(summary, True, source_title)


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
    ) -> bool:
        """Report accepted work, including a newly merged manual request."""
        eff_priority = priority if priority is not None else (3 if audit_only and not force_audit else int(audit_only))
        existing = self._queued_jobs.get(item_id)
        if existing is not None:
            if audit_only and (not existing.audit_only or not force_audit):
                if not force_audit:
                    return False
                existing.force_audit = True
                existing.audit_baseline = audit_baseline
                return True
            if existing.force_audit and not force_audit:
                force_audit = True
                audit_baseline = existing.audit_baseline
            if (item_id not in self._delayed and existing.audit_only == audit_only
                    and eff_priority >= existing.priority and existing.reparse == reparse):
                if force_audit:
                    existing.force_audit = True
                    existing.audit_baseline = audit_baseline
                    return True
                return False
        if item_id in self._active_ids and audit_only and not force_audit:
            return False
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
        return True

    async def recover_pending(self) -> int:
        """Re-enqueue items stuck in pending/processing after an unexpected restart."""
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT id, retry_at, retry_reparse FROM items WHERE status IN (?, ?) ORDER BY created_at ASC",
                (ItemStatus.PENDING, ItemStatus.PROCESSING),
            )
            rows = await cur.fetchall()
            audits = await conn.execute_fetchall(
                """SELECT id, audit_next_retry_at FROM items
                   WHERE status IN ('completed','degraded') AND quality_override=0
                   AND audit_status IN ('pending','running','failed') AND audit_attempts < ?
                   ORDER BY created_at""", (_MAX_AUDIT_ATTEMPTS,),
            )
        recovered = 0
        for row in rows:
            iid = row["id"]
            if iid not in self._queued_jobs and iid not in self._active_ids:
                self._schedule(iid, bool(row["retry_reparse"]), row["retry_at"] or 0)
                recovered += 1
        for row in audits:
            iid = row["id"]
            if iid in self._queued_jobs or iid in self._active_ids:
                continue
            try:
                due = datetime.fromisoformat(row["audit_next_retry_at"] or "").timestamp()
            except (ValueError, OverflowError, OSError):
                due = 0
            self._schedule(iid, False, due, audit_only=True)
            recovered += 1
        if recovered:
            logger.info("Recovered %d pending items into worker queue", recovered)
        return recovered

    def _schedule(
        self, iid: str, reparse: bool, due: float, *, audit_only: bool = False,
        force_audit: bool = False, audit_baseline: _AuditBaseline | None = None,
    ) -> None:
        existing = self._queued_jobs.get(iid)
        if existing:
            if audit_only or not existing.audit_only:
                return
            if existing.force_audit:
                force_audit, audit_baseline = True, existing.audit_baseline
            timer = self._delayed.pop(iid, None)
            if timer:
                timer.cancel()
        job = QueueJob(item_id=iid, reparse=reparse, priority=3 if audit_only else 1,
                       audit_only=audit_only, force_audit=force_audit, audit_baseline=audit_baseline)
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
                "SELECT * FROM items WHERE id=?", (job.item_id,)
            )).fetchone()
            if not row or row["status"] != ItemStatus.PROCESSING:
                await conn.rollback()
                return  # Deleted, explicitly resubmitted or committed before a slow post-hook.
            delay = self._retry_delay(exc, row["retry_count"])
            due = time.time() + delay if delay else None
            status = ItemStatus.PENDING if due else ItemStatus.FAILED
            reason = row["summary_degraded_reason"]
            if row["degraded_reason"] == "llm_json_fallback":
                reason = row["degraded_reason"]
            old = _saved_summary(row["summary_blocks_json"])
            if not old and row["summary_tldr"]:
                old = SummaryOutput(tldr=row["summary_tldr"])
            keep = old and is_usable_summary(old, bool(reason), row["parsed_title"] or "")
            if isinstance(exc, MissingModelKey) and not row["quality_override"]:
                await conn.execute(
                    "UPDATE items SET audit_status='unconfigured', audit_error=NULL, audit_next_retry_at=NULL WHERE id=?",
                    (job.item_id,),
                )
            if due:
                message = f"服务暂时不可用，{int(delay)} 秒后重试"
            elif keep:
                status = ItemStatus.DEGRADED if reason or row["degraded_reason"] else ItemStatus.COMPLETED
                message = "本次处理失败，已保留原文和原摘要"
            else:
                message = "处理失败，请检查来源及服务设置后重试"
            await conn.execute(
                """UPDATE items SET status=?, retry_count=retry_count+?, retry_at=?,
                   summary_degraded_reason=?, error_message=?, updated_at=? WHERE id=?""",
                (status, int(bool(due)), due, reason, message, utc_now_iso(), job.item_id),
            )
            await conn.commit()
            self.db.bump_version()
        if due:
            self._schedule(job.item_id, bool(row["retry_reparse"]), due,
                           force_audit=job.force_audit, audit_baseline=job.audit_baseline)
        self._emit_stage(job.item_id, "queued" if due else "failed", message)
        if not due and job.force_audit:
            await self._process_audit_only(job)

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
                    await asyncio.wait_for(self.process_item(job), timeout=self.job_timeout_sec + _AUDIT_TIMEOUT_SEC)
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
        mime = "image/webp"
        if row["source_type"] == "image" and row["media_path"]:
            loaded = await asyncio.to_thread(
                _load_primary_image_b64_sync, self.settings.media_path, row["media_path"]
            )
            if loaded is not None:
                image_b64, mime = loaded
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
            image_mime=mime,
            images=images,
        )

    @staticmethod
    def _audit_fingerprint(parsed: ParsedContent, note: str | None, scope: str | None = None) -> str:
        # File names are versioned. Identical bytes on a new download are still the same evidence.
        images = usable_images(parsed)
        material = [
            parsed.source_type, parsed.content.strip().replace("\r\n", "\n"), (note or "").strip(),
            scope or audit_evidence_scope(parsed, bool(images)), parsed.degraded_reason,
            [(i.caption or "", hashlib.sha256(i.base64_data.encode("ascii")).hexdigest()) for i in images],
        ]
        return hashlib.sha256(json.dumps(material, ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def _audit_inputs(row: Any) -> tuple:
        # Also compare the actual DB references under the lock. updated_at only has second precision.
        return (
            row["source_type"], row["parsed_title"], row["parsed_content"] or row["raw_text"], row["user_note"],
            row["raw_url"], row["canonical_url"], row["media_path"], row["degraded_reason"],
            _parse_json_dict(row["parsed_meta_json"]).get("gallery"), row["summary_blocks_json"],
        )

    async def _process_audit_only(
        self, job: QueueJob, parsed: ParsedContent | None = None,
    ) -> QualityAuditOutput | None:
        """The same Stage-2 path serves fresh summaries, explicit requests and crash recovery."""
        audit = None
        try:
            audit = await self._run_audit_only(job, parsed)
        except Exception as exc:
            logger.warning("Stage-2 failed for item %s (%s)", job.item_id, type(exc).__name__)
            result = {"ok": False, "status": "failed", "detail": "重新鉴真失败，请稍后重试"}
        else:
            if audit is None:
                result = {"ok": False, "status": "skipped", "detail": "未更新评级"}
            else:
                result = {
                    "ok": True, "status": "ok",
                    "quality_level": audit.quality_level, "signal_score": audit.signal_score,
                }
        if self.event_bus is not None and (job.audit_only or job.force_audit):
            self.event_bus.publish("item_audited", {"item_id": job.item_id, **result})
        return audit

    async def _run_audit_only(
        self, job: QueueJob, parsed: ParsedContent | None = None,
    ) -> QualityAuditOutput | None:
        iid = job.item_id
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await (await conn.execute("SELECT * FROM items WHERE id=?", (iid,))).fetchone()
            if not row:
                raise LookupError("Item no longer exists")
            baseline = (row["updated_at"], row["quality_level"], bool(row["quality_override"]))
            # Only the explicit single-item API can release an existing lock, with its original revision.
            release = job.audit_only and job.force_audit and baseline == job.audit_baseline
            if job.audit_only and row["quality_override"] and not release:
                await conn.rollback()
                return None
            attempts = row["audit_attempts"] if row["audit_status"] in ("pending", "running", "failed") else 0
            # A fresh API request resets attempts in the same transaction that queues it.
            # A delayed manual retry keeps both its deep mode and its attempt counter.
            if attempts >= _MAX_AUDIT_ATTEMPTS:
                await conn.rollback()
                return None
            attempts += 1
            if not row["quality_override"] or release:
                await conn.execute(
                    """UPDATE items SET audit_status='running', audit_attempts=?,
                       audit_error=NULL, audit_next_retry_at=NULL WHERE id=?""", (attempts, iid),
                )
            await conn.commit()
            self.db.bump_version()

        prior = _parse_json_dict(row["quality_audit_json"])
        old_scope = prior.get("evidence_scope")
        summary = _saved_summary(row["summary_blocks_json"])
        audit = None
        error = None
        due = None
        fingerprint = row["audit_input_fingerprint"]
        status = "skipped"
        media_changed = False
        protect_visual = False
        try:
            meta = _parse_json_dict(row["parsed_meta_json"])
            meta.update(user_note=row["user_note"] or "", connector=row["connector"] or "")
            for key in ("raw_url", "canonical_url"):
                if row[key]:
                    meta[key] = row[key]
            max_images = await self.settings_service.get_max_article_images()
            on_disk = bool(meta.get("gallery") or (row["source_type"] == "image" and row["media_path"]))
            if parsed is None or parsed.content != row["parsed_content"] or on_disk:
                parsed = await self._cached_content(row, meta, max_images)
            else:
                parsed.meta = meta
            protect_visual = old_scope == "visual" and not usable_images(parsed)
            if not protect_visual:
                fingerprint = self._audit_fingerprint(parsed, row["user_note"], old_scope)
                audit = await asyncio.wait_for(
                    _call_with_optional_kwargs(
                        self.llm_service.audit_item_quality, parsed, summary, include_gallery=True,
                        audit_mode="deep" if job.force_audit else None,
                        raw_url=row["raw_url"], user_note=row["user_note"], item_id=iid,
                    ),
                    timeout=_AUDIT_TIMEOUT_SEC,
                )
                if audit is None:
                    cfg = await self.settings_service.get_llm_config()
                    if any(((cfg.get(slot) or {}).get("api_key") or "").strip() for slot in ("text", "vision")):
                        raise InvalidModelOutput("鉴真未返回评级")
                    raise MissingModelKey("未启用鉴真模型")
                if old_scope == "visual" and audit.evidence_scope != "visual":
                    # Never let a text fallback silently replace a visual verdict.
                    audit, protect_visual = None, True
                    fingerprint = row["audit_input_fingerprint"]
                else:
                    status = "skipped" if audit._skipped else "completed"
                    fingerprint = self._audit_fingerprint(parsed, row["user_note"], audit.evidence_scope)
            if audit is not None and on_disk:
                # File contents can change without a SQL update. Keep disk I/O outside the write lock.
                latest = await self._cached_content(row, meta, max_images)
                media_changed = self._audit_fingerprint(latest, row["user_note"], audit.evidence_scope) != fingerprint
                protect_visual = old_scope == "visual" and not usable_images(latest)
        except MissingModelKey:
            status = "unconfigured"
        except Exception as exc:
            status = "failed"
            audit = None
            timed_out = isinstance(exc, (TimeoutError, httpx.TimeoutException, APITimeoutError))
            error = "鉴真超时" if timed_out else "鉴真请求或结果校验失败"
            logger.warning("Stage-2 item %s attempt %d (%s)", iid, attempts, type(exc).__name__)
            if attempts < _MAX_AUDIT_ATTEMPTS:
                due = time.time() + 5 * 4 ** (attempts - 1)

        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            fresh = await (await conn.execute("SELECT * FROM items WHERE id=?", (iid,))).fetchone()
            if not fresh:
                await conn.rollback()
                return None
            current = (fresh["updated_at"], fresh["quality_level"], bool(fresh["quality_override"]))
            if fresh["quality_override"] and not (release and current == baseline and audit is not None
                                                  and fresh["audit_status"] == "running"):
                if fresh["audit_status"] == "running":
                    await conn.execute(
                        "UPDATE items SET audit_status='skipped', audit_next_retry_at=NULL WHERE id=?", (iid,)
                    )
                    await conn.commit()
                    self.db.bump_version()
                return None
            if fresh["audit_status"] != "running" or fresh["audit_attempts"] != attempts:
                await conn.rollback()
                return None
            changed = bool(row["audit_input_fingerprint"] and row["audit_input_fingerprint"] != fingerprint)
            material_changed = media_changed or self._audit_inputs(fresh) != self._audit_inputs(row)
            if material_changed or fresh["status"] != row["status"]:
                if fresh["quality_override"]:
                    await conn.execute("UPDATE items SET audit_status='skipped' WHERE id=?", (iid,))
                    await conn.commit()
                    self.db.bump_version()
                    return None
                audit, status, attempts, error, fingerprint = None, "pending", 0, None, None
                if protect_visual or not material_changed:
                    fingerprint = row["audit_input_fingerprint"]
                # Merely requesting another refresh does not invalidate existing evidence.
                changed = material_changed
                due = 0 if fresh["status"] in (ItemStatus.COMPLETED, ItemStatus.DEGRADED) else None
            retry_at = datetime.fromtimestamp(due, timezone.utc).isoformat() if due else None
            if audit is not None:
                await conn.execute(
                    """UPDATE items SET quality_level=?, signal_score=?, quality_audit_json=?,
                       quality_override=0 WHERE id=?""",
                    (audit.quality_level, audit.signal_score, audit.model_dump_json(), iid),
                )
                if audit.quality_level in ("low", "caution"):
                    await reconcile_suggestions(conn, iid, [], utc_now_iso(), quarantined=True, fallback=False)
                elif (fresh["quality_level"] in ("low", "caution") and summary and summary.extracted_todos
                      and not fresh["summary_degraded_reason"]):
                    await reconcile_suggestions(
                        conn, iid, summary.extracted_todos, utc_now_iso(), quarantined=False, fallback=False,
                    )
            elif changed and not protect_visual:
                await conn.execute(
                    "UPDATE items SET quality_level=NULL, signal_score=NULL, quality_audit_json=NULL WHERE id=?",
                    (iid,),
                )
            await conn.execute(
                """UPDATE items SET audit_status=?, audit_attempts=?, audit_next_retry_at=?,
                   audit_error=?, audit_input_fingerprint=?, updated_at=? WHERE id=?""",
                (status, attempts if status in ("completed", "failed") else 0, retry_at,
                 error, fingerprint, utc_now_iso(), iid),
            )
            await conn.commit()
            self.db.bump_version()
        if due is not None:
            self._schedule(iid, False, due, audit_only=True, force_audit=job.force_audit)
        if error:
            raise InvalidModelOutput(error)
        return audit

    @staticmethod
    def _paths(parsed: ParsedContent) -> set[str]:
        return QueueWorker._extract_gallery_paths(parsed.meta) | {
            str(path) for path in (parsed.media_path, parsed.thumb_path, parsed.meta.get("snapshot_path")) if path
        }

    async def _parse_attempt(
        self, job: QueueJob, row: Any, meta: dict, max_images: int, old_files: set[str], created: set[str],
    ) -> ParsedContent:
        """Isolate remote parser writes, including discarded covers and partial galleries."""
        root = self.settings.media_path
        root.mkdir(parents=True, exist_ok=True)
        source = row["source_type"]
        local_input = row["media_path"] and not row["raw_url"] and source in ("voice", "document")
        explicit = None if source == "image" and row["raw_url"] else source
        parser = self.parser_registry.resolve(row["raw_url"], explicit_source_type=explicit)
        with (nullcontext(root) if local_input else tempfile.TemporaryDirectory(dir=root)) as directory:
            stage = Path(directory)
            media_path = row["media_path"]
            if source == "image" and media_path:
                # The image parser can recompress an existing .webp in place. Give it
                # a private copy, never a hard link to a file that belongs to the row.
                original = (root / media_path).resolve()
                staged = (stage / media_path).resolve()
                if row["raw_url"] or not (original.is_relative_to(root.resolve())
                                         and staged.is_relative_to(stage.resolve())):
                    media_path = None
                elif original.is_file():
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    await run_media_writer(shutil.copyfile, original, staged)
            ctx = ParserContext(
                settings=self.settings,
                media_root=stage,
                cookies=await self.settings_service.get_cookies(),
                wecom_connector=self.connectors.wecom if self.connectors.wecom.is_enabled() else None,
                wecom_kf_connector=self.connectors.wecom_kf if self.connectors.wecom_kf.is_enabled() else None,
                max_article_images=max_images,
                asr_config=await self.settings_service.get_asr_config(),
            )
            parsed = await parser.parse(
                ParseInput(
                    item_id=job.item_id, source_type=source, raw_url=row["raw_url"], raw_text=row["raw_text"],
                    user_note=row["user_note"], media_bytes=job.media_bytes, media_path=media_path,
                    extra_meta=copy.deepcopy(meta),
                ),
                ctx,
            )
            # A direct or uploaded image may use canonical paths. Reuse identical
            # bytes, otherwise give the replacement its own name before promotion.
            if not local_input and parsed.source_type == "image":
                nonce = uuid.uuid4().hex[:12]
                for attr, suffix in (("media_path", ""), ("thumb_path", "_thumb")):
                    rel = getattr(parsed, attr)
                    if not rel:
                        continue
                    src, dest = (stage / rel).resolve(), (root / rel).resolve()
                    if not (src.is_relative_to(stage.resolve()) and dest.is_relative_to(root.resolve())):
                        raise ValueError("Invalid image path")
                    if not src.is_file() or (rel not in old_files and not dest.exists()):
                        continue
                    if rel in old_files and dest.is_file() and await run_media_writer(filecmp.cmp, src, dest, False):
                        continue
                    new = src.with_name(f"{job.item_id}_{nonce}{suffix}{src.suffix}")
                    src.rename(new)
                    setattr(parsed, attr, new.relative_to(stage.resolve()).as_posix())
            for rel in self._paths(parsed) - old_files:
                src = (stage / rel).resolve()
                dest = (root / rel).resolve()
                if not (src.is_relative_to(stage.resolve()) and dest.is_relative_to(root.resolve())):
                    continue
                if not src.is_file():
                    continue  # A pre-existing file in the library is not ours to roll back.
                if not local_input:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    # Same filesystem, atomic, never replaces an existing file.
                    os.link(src, dest)
                created.add(rel)
            return parsed

    def _reparse_error(self, row: Any, meta: dict, parsed: ParsedContent) -> str | None:
        old = (row["parsed_content"] or "").strip()
        previous_error = row["degraded_reason"] not in (None, "", "llm_json_fallback")
        evidence = meta.get("has_subtitle") or meta.get("has_official_outline")
        if not evidence:
            refs = self._extract_gallery_paths(meta)
            if meta.get("snapshot_path"):
                refs.add(str(meta["snapshot_path"]))
            if row["source_type"] == "image" and row["media_path"]:
                refs.add(row["media_path"])
            root = self.settings.media_path.resolve()
            evidence = any(
                path.is_relative_to(root) and path.is_file() and path.stat().st_size > 0
                for path in ((root / rel).resolve() for rel in refs)
            )
        if not evidence and (previous_error or len(old) < 80):
            return None
        if parsed.degraded_reason:
            return parsed.degraded_reason
        body = parsed.content.strip()
        # A cover, thumbnail or error-page illustration cannot replace an article.
        has_transcript = parsed.meta.get("has_subtitle") or parsed.meta.get("has_official_outline")
        if not body and (len(old) >= 80 or not usable_images(parsed)):
            return "empty_content"
        if len(body) < 600 and re.search(
            r"(?i)(?:\b412\b|captcha|验证码|访问受限|安全验证|验证后继续|访问频繁|页面不存在|access denied)", body
        ):
            return "restricted_content"
        remote_evidence = evidence and parsed.source_type not in ("text", "document", "voice")
        if ((len(old) >= 80 or remote_evidence) and len(body) < min(120, max(20, len(old) // 8))
                and not has_transcript and (len(old) >= 600 or not usable_images(parsed))):
            return "short_content"
        return None

    async def _prior_fingerprint(self, row: Any, meta: dict, parsed: ParsedContent, max_images: int) -> str | None:
        if row["audit_input_fingerprint"] or not row["quality_level"] or row["quality_override"]:
            return row["audit_input_fingerprint"]
        old = await self._cached_content(row, meta, max_images)
        prior = _parse_json_dict(row["quality_audit_json"])
        scope = prior.get("evidence_scope")
        # Old missing-body verdicts without a summary predate material fingerprints.
        # Keep their original recovery boundary for this first migration only.
        if (not row["summary_blocks_json"] and "正文缺失" in (prior.get("red_flags") or [])
                and not ((old.degraded_reason or len(old.content.strip()) < 120)
                         and not parsed.degraded_reason and len(parsed.content.strip()) >= 120)):
            return self._audit_fingerprint(parsed, row["user_note"], scope)
        return self._audit_fingerprint(old, row["user_note"], scope)

    async def process_item(self, job: QueueJob) -> None:
        if job.audit_only:
            await self._process_audit_only(job)
            return

        created: set[str] = set()
        try:
            await self._process_full(job, created)
        except InvalidModelOutput as exc:
            await self._record_failure(job, exc)
        finally:
            if created:
                await asyncio.to_thread(self._unlink_many, job.item_id, created)

    async def _process_full(self, job: QueueJob, created: set[str]) -> None:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await (await conn.execute("SELECT * FROM items WHERE id=?", (job.item_id,))).fetchone()
            if not row:
                await conn.rollback()
                return
            dir_row = await (await conn.execute(
                "SELECT directive_json FROM item_ai_directives WHERE item_id=?", (job.item_id,),
            )).fetchone()
            await conn.execute(
                """UPDATE items SET status=?, error_message=NULL, retry_at=NULL,
                   retry_reparse=?, updated_at=? WHERE id=?""",
                (ItemStatus.PROCESSING, int(job.reparse), utc_now_iso(), job.item_id),
            )
            await conn.commit()

        directive = self._parse_directive_json(dir_row["directive_json"] if dir_row else None)
        extra_meta = _parse_json_dict(row["parsed_meta_json"])
        old_files = _extract_item_media_paths(row)
        max_images = await self.settings_service.get_max_article_images()
        did_reparse = bool(job.reparse or not row["parsed_content"])
        if did_reparse:
            self._emit_stage(job.item_id, "parsing", f"正在解析 {row['source_type']} 原始正文与媒体")
            parsed = await self._parse_attempt(job, row, extra_meta, max_images, old_files, created)
            if parsed.meta.get("gallery") and not usable_images(parsed):
                attachments = await asyncio.to_thread(
                    load_gallery_attachments, parsed.meta["gallery"], self.settings.media_path, max_images,
                )
                parsed.images = [image for image in attachments if image.base64_data]
            failure = self._reparse_error(row, extra_meta, parsed)
            if failure:
                # Never mix the failed page's title, media, tags or FTS with the old summary.
                status = ItemStatus.DEGRADED if row["degraded_reason"] or row["summary_degraded_reason"] else ItemStatus.COMPLETED
                async with self.db.connect() as conn:
                    cur = await conn.execute(
                        """UPDATE items SET status=?, updated_at=?,
                           parsed_meta_json=json_set(CASE WHEN json_valid(parsed_meta_json)
                               THEN parsed_meta_json ELSE '{}' END, '$.last_reparse_error', ?)
                           WHERE id=? AND status=?""",
                        (status, utc_now_iso(), failure, job.item_id, ItemStatus.PROCESSING),
                    )
                    await conn.commit()
                if cur.rowcount:
                    self.db.bump_version()
                    self._emit_stage(job.item_id, "failed", "未能重新获取有效正文，已保留原收藏")
                    if job.force_audit:
                        await self._process_audit_only(job)
                return
        else:
            parsed = await self._cached_content(row, extra_meta, max_images)

        merged_meta = {**extra_meta, **(parsed.meta or {})}
        if did_reparse:
            merged_meta.pop("last_reparse_error", None)
            merged_meta["gallery"] = parsed.meta.get("gallery", [])
            merged_meta["snapshot_path"] = parsed.meta.get("snapshot_path")
        effective_media = parsed.media_path or row["media_path"]
        effective_thumb = parsed.thumb_path if did_reparse else row["thumb_path"]
        parsed.meta = dict(merged_meta, user_note=row["user_note"] or "", connector=row["connector"] or "")
        for key in ("raw_url", "canonical_url"):
            if row[key]:
                parsed.meta.setdefault(key, row[key])

        # There is no speculative write of a replacement title, degradation flag or media.
        self._emit_stage(job.item_id, "summarizing", "整理收藏")
        local_only = False
        try:
            summary, used_fallback = await _call_with_optional_kwargs(
                self.llm_service.summarize_item, parsed, directive=directive,
                created_at=row["created_at"], item_id=job.item_id,
            )
            if not is_usable_summary(summary, used_fallback, parsed.title):
                raise InvalidModelOutput("摘要没有可展示的内容")
        except (MissingModelKey, InvalidModelOutput) as exc:
            text = parsed.content.strip()
            if not text or parsed.source_type == "image" or row["summary_blocks_json"] or row["summary_tldr"]:
                raise
            if isinstance(exc, InvalidModelOutput):
                # An offline first note edited in the meantime is the user's own content.
                # A configured model's bad answer must always enter the retry path.
                async with self.db.connect() as conn:
                    edited = await (await conn.execute(
                        "SELECT parsed_title FROM items WHERE id=? AND status=?",
                        (job.item_id, ItemStatus.PROCESSING),
                    )).fetchone()
                if not (parsed.source_type == "text" and edited and edited[0] and edited[0] != row["parsed_title"]):
                    raise
                cfg = await self.settings_service.get_llm_config()
                if any(((cfg.get(slot) or {}).get("api_key") or "").strip() for slot in ("text", "vision")):
                    raise
            local_only = used_fallback = True
            summary = SummaryOutput(
                title=parsed.title, tldr=text[:160],
                blocks=[NoteHighlightBlock(title="原文摘录", content=text[:1200])],
            )
        except Exception:
            # A first plain-text capture has no older material or assets to displace.
            # Cache only its body so a provider timeout does not re-run the parser.
            if parsed.source_type == "text" and not row["parsed_content"] and not old_files and not created:
                async with self.db.connect() as conn:
                    await conn.execute(
                        """UPDATE items SET parsed_content=?, retry_reparse=0
                           WHERE id=? AND status=? AND summary_blocks_json IS NULL""",
                        (parsed.content, job.item_id, ItemStatus.PROCESSING),
                    )
                    await conn.commit()
            raise

        reason = "llm_json_fallback" if used_fallback and not local_only else None
        degraded_reason = parsed.degraded_reason or reason
        final_status = ItemStatus.DEGRADED if degraded_reason else ItemStatus.COMPLETED
        prior_fingerprint = await self._prior_fingerprint(row, extra_meta, parsed, max_images)
        prior_scope = _parse_json_dict(row["quality_audit_json"]).get("evidence_scope")
        if local_only:
            merged_meta["local_summary_only"] = True
        else:
            merged_meta.pop("local_summary_only", None)
        suggested_title = summary.title or parsed.title
        suggested_cat = summary.category or "未分类"
        suggested_tags = json.dumps(summary.tags, ensure_ascii=False)
        note_hint = row["user_note"] or ""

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

        # Commit the chosen body, validated summary, FTS, todos and durable Stage-2 intent together.
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            fresh = await (await conn.execute(
                "SELECT rowid, * FROM items WHERE id=?", (job.item_id,),
            )).fetchone()
            if not fresh or fresh["status"] != ItemStatus.PROCESSING:
                await conn.rollback()
                return

            def chosen(key: str, suggestion: str) -> str:
                return fresh[key] if fresh[key] != row[key] else suggestion

            final_title = chosen("parsed_title", suggested_title)
            final_cat = chosen("category", suggested_cat)
            final_tags = chosen("tags_json", suggested_tags)
            final_values = (final_title, final_cat, final_tags, fresh["user_note"] or "")
            if final_values != pre_values:
                summary_json, segments = await prepare_fts(*final_values)
            title_seg, summary_seg, tags_seg = segments
            for key, value in _parse_json_dict(fresh["parsed_meta_json"]).items():
                if key not in extra_meta or extra_meta[key] != value:
                    merged_meta[key] = value
            has_snap = bool(merged_meta.get("snapshot_path"))
            retained = self._extract_gallery_paths(merged_meta) | {
                effective_media, effective_thumb, merged_meta.get("snapshot_path"),
            }
            manual = bool(fresh["quality_override"])
            fingerprint = self._audit_fingerprint(parsed, fresh["user_note"], prior_scope)
            protect_visual = prior_scope == "visual" and not usable_images(parsed)
            changed = not (manual or protect_visual) and prior_fingerprint and fingerprint != prior_fingerprint
            if manual or protect_visual:
                fingerprint = fresh["audit_input_fingerprint"]
            eff_quality_level = None if changed else fresh["quality_level"]
            eff_signal_score = None if changed else fresh["signal_score"]
            audit_json = None if changed else fresh["quality_audit_json"]
            audit_status = "skipped" if manual else "unconfigured" if local_only else "pending"
            now = utc_now_iso()
            await conn.execute(
                """UPDATE items SET status=?, degraded_reason=?, summary_degraded_reason=?, error_message=NULL,
                   source_type=?, parsed_title=?, parsed_content=?, parsed_meta_json=?, has_snapshot=?,
                   media_path=?, thumb_path=?, summary_tldr=?, summary_blocks_json=?, category=?, tags_json=?,
                   quality_level=?, signal_score=?, quality_audit_json=?, audit_input_fingerprint=?,
                   audit_status=?, audit_attempts=0, audit_error=NULL, audit_next_retry_at=NULL,
                   retry_reparse=0, retry_count=0, completed_at=?, updated_at=? WHERE id=?""",
                (
                    final_status, degraded_reason, reason, parsed.source_type, final_title, parsed.content,
                    json.dumps(merged_meta, ensure_ascii=False), int(has_snap), effective_media, effective_thumb,
                    summary.tldr, summary_json, final_cat, final_tags,
                    eff_quality_level, eff_signal_score, audit_json, fingerprint, audit_status, now, now, job.item_id,
                ),
            )
            await self.db.write_item_fts(
                conn, item_id=job.item_id, title_seg=title_seg, summary_seg=summary_seg,
                tags_seg=tags_seg, item_rowid=int(fresh["rowid"]),
            )
            await reconcile_suggestions(
                conn, job.item_id, summary.extracted_todos, now,
                quarantined=eff_quality_level in ("low", "caution"), fallback=used_fallback,
            )

            retired = old_files - retained
            if retired:
                # Imported or duplicated legacy items can share a physical file.
                other_refs = await conn.execute_fetchall(
                    """SELECT media_path, thumb_path, parsed_meta_json FROM items WHERE id<>?
                       AND (instr(media_path, ?) OR instr(thumb_path, ?) OR instr(parsed_meta_json, ?))""",
                    (job.item_id,) * 4,
                )
                for other in other_refs:
                    retired.difference_update(_extract_item_media_paths(other))

            # A cancelled aiosqlite await may still commit on its worker thread.
            # Resolve ownership before the outer finally is allowed to unlink anything.
            async def commit() -> None:
                await conn.commit()
                created.difference_update(retained)
                created.update(retired)
                self.db.bump_version()

            task = asyncio.create_task(commit())
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

        if created:
            await asyncio.to_thread(self._unlink_many, job.item_id, created)
            created.clear()
        if self.event_bus is not None:
            self.event_bus.publish(
                "item_parsed",
                {"item_id": job.item_id, "source_type": parsed.source_type, "parsed_title": final_title,
                 "thumb_path": effective_thumb, "media_path": effective_media, "has_snapshot": has_snap},
            )
        if not local_only:
            self._emit_stage(job.item_id, "auditing", "核对内容与风险")
            parsed.title = final_title
            await self._process_audit_only(job, parsed)
            async with self.db.connect() as conn:
                saved = await (await conn.execute(
                    "SELECT status, parsed_title, quality_level, signal_score FROM items WHERE id=?", (job.item_id,),
                )).fetchone()
            if not saved or saved["status"] != final_status:
                return
            final_title, eff_quality_level, eff_signal_score = saved["parsed_title"], saved["quality_level"], saved["signal_score"]

        # Post-completion hooks see the committed summary and any confirmed rating.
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
