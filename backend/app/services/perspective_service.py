"""Alternative readings and one-tap actions, isolated from the primary capture pipeline."""
from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from hashlib import sha256
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast, get_args

from app.core.db import Database
from app.core.events import EventBus
from app.models.domain import ParsedContent, SourceType, new_id
from app.models.schemas import (
    AiActionKind,
    AiActionRequest,
    AiActionResponse,
    PerspectiveListResponse,
    PerspectiveResponse,
    SummaryLens,
    SummaryOutput,
)
from app.parsers.media_utils import load_gallery_attachments
from app.services.llm_service import LLMService, MissingModelKeyError, _model_key, prepare_item_prompt
from app.services.settings_service import SettingsService

_Key = tuple[str, str, str]
_Result = PerspectiveResponse | AiActionResponse
_IMAGE_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif",
}


def _object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _check_lens(lens: str) -> None:
    if lens not in get_args(SummaryLens):
        raise ValueError("未知的阅读视角")


def _response(row: Any, *, cached: bool = True) -> _Result:
    common: dict[str, Any] = dict(
        result_id=row["id"], item_id=row["item_id"], status=row["status"],
        cached=cached and row["status"] == "completed", updated_at=row["updated_at"],
        error_code=row["error_code"],
    )
    data = _object(row["result_json"])
    if row["result_kind"] == "action":
        return AiActionResponse(**common, action=row["lens"], data=data)
    summary = SummaryOutput.model_validate(data) if data else None
    return PerspectiveResponse(**common, lens=row["lens"], summary=summary)


def _image_files(parsed: ParsedContent, root: Path, limit: int) -> list[dict]:
    """Stat only. Loading and encoding large images is reserved for actual generation."""
    entries = []
    if parsed.source_type == SourceType.IMAGE and parsed.media_path:
        entries.append({"path": parsed.media_path, "caption": "原截图"})
    gallery = parsed.meta.get("gallery")
    if isinstance(gallery, list):
        entries.extend(gallery[:limit])
    safe = []
    root = root.resolve()
    for entry in entries:
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        rel = entry["path"]
        if Path(rel).suffix.lower() not in _IMAGE_MIME or Path(rel).is_absolute() or ":" in rel:
            continue
        try:
            path = (root / rel).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                continue
            stat = path.stat()
        except (OSError, ValueError, RuntimeError):
            continue
        safe.append({
            "path": rel, "caption": entry.get("caption") or "",
            "size": stat.st_size, "mtime": stat.st_mtime_ns,
        })
    return safe


class PerspectiveService:
    def __init__(
        self, db: Database, settings_service: SettingsService, llm_service: LLMService, event_bus: EventBus,
    ) -> None:
        self.db = db
        self.settings_service = settings_service
        self.llm_service = llm_service
        self.event_bus = event_bus
        self._inflight: dict[tuple[str, str, str], asyncio.Task] = {}
        self._options: dict[_Key, tuple[bool, str, bool | None]] = {}
        self._identities: OrderedDict[str, tuple[str, str, str]] = OrderedDict()

    @staticmethod
    async def _require_item(conn, item_id: str) -> dict:
        row = await (await conn.execute(
            """SELECT d.directive_json FROM items i
               LEFT JOIN item_ai_directives d ON d.item_id = i.id WHERE i.id = ?""", (item_id,),
        )).fetchone()
        if not row:
            raise LookupError("找不到这条收藏")
        return _object(row["directive_json"])

    async def list_perspectives(self, item_id: str) -> PerspectiveListResponse:
        async with self.db.connect() as conn:
            directive = await self._require_item(conn, item_id)
            rows = await (await conn.execute(
                """SELECT * FROM item_ai_results WHERE item_id = ?
                   AND result_kind IN ('perspective', 'action') ORDER BY updated_at DESC, rowid DESC""",
                (item_id,),
            )).fetchall()
        default = directive.get("lens", "default")
        result = PerspectiveListResponse(
            item_id=item_id, default_lens=default if default in get_args(SummaryLens) else "default",
        )
        seen = set()
        for row in rows:
            key = (row["result_kind"], row["lens"])
            if key in seen:
                continue
            seen.add(key)
            response = _response(row)
            if isinstance(response, AiActionResponse):
                result.actions[response.action] = response.model_dump()
            else:
                result.perspectives.append(response)
        return result

    async def get_perspective(self, item_id: str, lens: SummaryLens) -> PerspectiveResponse | None:
        _check_lens(lens)
        async with self.db.connect() as conn:
            await self._require_item(conn, item_id)
            row = await (await conn.execute(
                """SELECT * FROM item_ai_results
                   WHERE item_id = ? AND result_kind = 'perspective' AND lens = ?
                   ORDER BY updated_at DESC, rowid DESC LIMIT 1""", (item_id, lens),
            )).fetchone()
        return cast(PerspectiveResponse, _response(row)) if row else None

    async def delete_perspective(self, item_id: str, lens: SummaryLens) -> bool:
        _check_lens(lens)
        key = (item_id, "perspective", lens)
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await self._require_item(conn, item_id)
            # Detach a pending generation so its late reply cannot undo this deletion.
            self._inflight.pop(key, None)
            self._options.pop(key, None)
            cur = await conn.execute(
                "DELETE FROM item_ai_results WHERE item_id = ? AND result_kind = ? AND lens = ?", key,
            )
            await conn.commit()
            return cur.rowcount > 0

    async def generate_perspective(
        self, item_id: str, lens: SummaryLens, *, force: bool = False,
        instruction: str = "", include_images: bool | None = None,
    ) -> PerspectiveResponse:
        _check_lens(lens)
        return await self._single_flight((item_id, "perspective", lens), force, instruction, include_images)

    async def run_ai_action(self, item_id: str, req: AiActionRequest) -> AiActionResponse:
        if req.action not in get_args(AiActionKind):
            raise ValueError("未知的加工操作")
        return await self._single_flight((item_id, "action", req.action), req.force, req.instruction, None)

    async def _single_flight(
        self, key: _Key, force: bool, instruction: str, include_images: bool | None,
    ) -> Any:
        instruction = instruction.strip()
        if len(instruction) > 2000:
            raise ValueError("补充要求不能超过 2000 字")
        options = (force, instruction, include_images)
        while (running := self._inflight.get(key)) is not None and not running.done():
            if self._options[key][1:] == options[1:]:
                shared = await asyncio.shield(running)
                # A force click may join a fresh generation, but must bypass a cache hit.
                if not force or not shared.cached:
                    return shared.model_copy(deep=True)
                continue
            # Different instructions cannot share a result, even on the same lens.
            await asyncio.gather(asyncio.shield(running), return_exceptions=True)

        task = asyncio.create_task(self._generate(key, *options))
        self._inflight[key] = task
        self._options[key] = options

        def finished(done: asyncio.Task) -> None:
            if self._inflight.get(key) is done:
                self._inflight.pop(key, None)
                self._options.pop(key, None)
            if not done.cancelled():
                done.exception()  # Observe failures even when all HTTP waiters disconnected.

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _load_item(
        self, item_id: str, include_images: bool | None,
    ) -> tuple[ParsedContent, str, dict, list[dict]]:
        async with self.db.connect() as conn:
            row = await (await conn.execute(
                """SELECT i.source_type, i.status, i.parsed_title, i.parsed_content, i.parsed_meta_json,
                          i.user_note, i.created_at, i.degraded_reason, i.media_path, i.connector,
                          i.canonical_url, d.directive_json
                   FROM items i LEFT JOIN item_ai_directives d ON d.item_id = i.id WHERE i.id = ?""",
                (item_id,),
            )).fetchone()
        if not row:
            raise LookupError("找不到这条收藏")
        if row["status"] not in ("completed", "degraded"):
            raise ValueError("收藏尚未完成解析")
        meta = _object(row["parsed_meta_json"])
        meta.update(user_note=row["user_note"] or "", connector=row["connector"])
        if row["canonical_url"]:
            meta["canonical_url"] = row["canonical_url"]
        parsed = ParsedContent(
            source_type=row["source_type"], title=row["parsed_title"] or "未命名情报",
            content=row["parsed_content"] or "", meta=meta, media_path=row["media_path"],
            degraded_reason=row["degraded_reason"],
        )
        screenshot = parsed.source_type == SourceType.IMAGE and parsed.media_path
        files = []
        if include_images is not False and (screenshot or (include_images and meta.get("gallery"))):
            limit = await self.settings_service.get_max_article_images() if include_images else 0
            root = self.settings_service.settings.media_path
            files = await asyncio.to_thread(_image_files, parsed, root, limit)
        if not parsed.content.strip() and not files:
            raise ValueError("收藏中没有已解析的文字或可用图片")
        return parsed, row["created_at"], _object(row["directive_json"]), files

    async def _fingerprint(
        self, key: _Key, parsed: ParsedContent, created_at: str, directive: dict,
        files: list[dict], instruction: str,
    ) -> str:
        # Only memoize the three builder hashes. Always check the persistent result still exists.
        settings = self.settings_service
        cfg = await settings.get_llm_config()
        vision = cfg.get("vision") or {}
        vision_key = (vision.get("api_key") or "").strip()
        use_vision = bool(files and (parsed.source_type == SourceType.IMAGE or vision_key))
        slot = "vision" if use_vision else "text"
        fields = [
            key, parsed.source_type, parsed.title, parsed.meta, parsed.degraded_reason, created_at,
            directive, instruction, files, _model_key(slot, cfg.get(slot) or {}),
            getattr(getattr(settings, "settings", None), "tz", "Asia/Shanghai"),
        ]
        if use_vision and parsed.source_type != SourceType.IMAGE:
            fields.append(_model_key("text", cfg.get("text") or {}))
        if key[1] == "perspective":
            fields.extend([await settings.get_prompts(), (await settings.get_prompt_studio()).model_dump()])
        digest = sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode())
        digest.update(parsed.content.encode())
        return digest.hexdigest()

    async def _lookup(self, key: _Key, identity: tuple[str, str, str]) -> _Result | None:
        async with self.db.connect() as conn:
            row = await (await conn.execute(
                """SELECT * FROM item_ai_results WHERE item_id = ? AND result_kind = ? AND lens = ?
                   AND input_hash = ? AND prompt_hash = ? AND model_key = ? AND status = 'completed'""",
                (*key, *identity),
            )).fetchone()
        return _response(row) if row else None

    def _remember(self, fingerprint: str, identity: tuple[str, str, str]) -> None:
        self._identities[fingerprint] = identity
        self._identities.move_to_end(fingerprint)
        if len(self._identities) > 128:
            self._identities.popitem(last=False)

    async def _generate(
        self, key: _Key, force: bool, instruction: str, include_images: bool | None,
    ) -> _Result:
        item_id, kind, lens = key
        parsed, created_at, directive, files = await self._load_item(item_id, include_images)
        fingerprint = await self._fingerprint(key, parsed, created_at, directive, files, instruction)
        previous = self._identities.get(fingerprint)
        if not force and previous:
            if hit := await self._lookup(key, previous):
                self._remember(fingerprint, previous)
                return hit
        if files:
            parsed.images = await asyncio.to_thread(
                load_gallery_attachments, files, self.settings_service.settings.media_path, len(files),
            )
            for image in parsed.images:
                image.mime = _IMAGE_MIME[Path(image.rel_path or "").suffix.lower()]
            if not parsed.images and not parsed.content.strip():
                raise ValueError("未能读取收藏图片")
        action = cast(AiActionKind, lens) if kind == "action" else None
        prompt = await prepare_item_prompt(
            self.settings_service, parsed, created_at=created_at, directive=directive,
            lens=lens if kind == "perspective" else "default", instruction=instruction, action=action,
        )
        meta = prompt.meta
        identity = (meta["input_hash"], meta["prompt_hash"], meta["model_key"])
        if not force and previous != identity:
            if hit := await self._lookup(key, identity):
                self._remember(fingerprint, identity)
                return hit

        # No connection or database write lock is held across the provider call.
        try:
            if action is None:
                summary, _ = await self.llm_service.generate_perspective(
                    parsed, lens=lens, directive=directive, created_at=created_at,
                    custom_instruction=instruction, item_id=item_id, prepared=prompt,
                )
                payload = summary.model_dump_json()
            else:
                data, _ = await self.llm_service.run_ai_action(
                    parsed, action=action, instruction=instruction, created_at=created_at,
                    item_id=item_id, prepared=prompt,
                )
                payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
        except MissingModelKeyError:
            raise
        except Exception as exc:
            raise RuntimeError("模型暂时不可用或返回格式异常，请稍后重试") from exc

        identity = (meta["input_hash"], meta["prompt_hash"], meta["model_key"])
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await self._require_item(conn, item_id)
            if self._inflight.get(key) is not asyncio.current_task():
                raise ValueError("此视角已删除")
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            row = await (await conn.execute(
                """INSERT INTO item_ai_results (
                       id, item_id, result_kind, lens, input_hash, prompt_hash, model_key,
                       result_json, status, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'completed', ?, ?)
                   ON CONFLICT(item_id, result_kind, lens, input_hash, prompt_hash, model_key)
                   DO UPDATE SET result_json = excluded.result_json, status = 'completed',
                       error_code = NULL, generation = generation + 1, updated_at = excluded.updated_at
                   RETURNING *""",
                (new_id(), *key, *identity, payload, now, now),
            )).fetchone()
            if row is None:
                raise RuntimeError("未能保存加工结果")
            await conn.commit()

        if len(parsed.images) == len(files):
            self._remember(fingerprint, identity)
        self.event_bus.publish("ai_result_ready", {
            "item_id": item_id, "result_id": row["id"], "lens": lens,
            "result_kind": kind, "status": "completed",
        })
        return _response(row, cached=False)
