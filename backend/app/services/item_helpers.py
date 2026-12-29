from __future__ import annotations

import base64
import inspect
import json
import logging
import re
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.models.schemas import (
    ItemChatMessage,
    ItemDetail,
    ItemListItem,
    KbCitedItem,
    QualityAuditOutput,
    SummaryOutput,
    TodoResponse,
)
from app.services.llm_service import summary_to_search_text

_EXT_CLEAN_RE = re.compile(r"[^a-z0-9.]")
_UNSET = object()

_LIST_ITEM_COLS = (
    "i.id, i.connector, i.source_type, i.status, i.degraded_reason, i.error_message, "
    "i.summary_degraded_reason, i.audit_status, i.audit_attempts, i.audit_next_retry_at, "
    "i.audit_error, i.audit_input_fingerprint, "
    "i.raw_url, i.canonical_url, i.user_note, i.thumb_path, i.parsed_title, "
    "i.summary_tldr, i.category, i.tags_json, i.is_read, i.is_starred, i.is_archived, "
    "i.remind_at, i.last_reviewed_at, i.review_count, i.has_snapshot, "
    "i.quality_level, i.signal_score, CASE WHEN i.quality_level IN ('low','caution') "
    "THEN i.quality_audit_json END AS quality_audit_json, i.quality_override, "
    "i.created_at, i.updated_at"
)

_BM25_WEIGHTED = "bm25(items_fts, 0.0, 5.0, 1.5, 3.0)"


def _chunked(seq: list[str], size: int = 500) -> Iterator[list[str]]:
    """Yield slices safely under SQLite's parameter bind limit."""
    for start in range(0, len(seq), size):
        yield seq[start : start + size]


def _unique_nonempty(values: Iterable[str | None]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _parse_json_dict_or_none(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


def _parse_json_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [val for val in parsed if isinstance(val, str)] if isinstance(parsed, list) else []


def _normalize_tag(raw: Any) -> str:
    return str(raw).strip().lstrip("#")[:32]


def _normalize_tags(raw_tags: Iterable[Any], limit: int = 16) -> list[str]:
    clean: list[str] = []
    seen: set[str] = set()
    for raw in raw_tags:
        tag = _normalize_tag(raw)
        if tag and tag not in seen:
            seen.add(tag)
            clean.append(tag)
            if len(clean) >= limit:
                break
    return clean


def _filter_optional_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Keep only kwargs accepted by fn (unwrapping mock side_effect callables)."""
    if not kwargs:
        return {}
    target = fn
    side_effect = getattr(fn, "side_effect", None)
    if callable(side_effect) and not (
        isinstance(side_effect, type) and issubclass(side_effect, BaseException)
    ):
        target = side_effect
    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {
        k: v for k, v in kwargs.items()
        if k in params and params[k].kind != inspect.Parameter.POSITIONAL_ONLY
    }


async def _call_with_optional_kwargs(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke an async callable while safely dropping kwargs not accepted by test doubles."""
    return await fn(*args, **_filter_optional_kwargs(fn, kwargs))


def _extract_item_media_paths(row: Any) -> set[str]:
    """Collect relative media/thumb/snapshot/gallery file paths owned by an item row."""
    rel_paths = {str(rel) for rel in (row["media_path"], row["thumb_path"]) if rel}
    meta = _parse_json_dict(row["parsed_meta_json"])
    if meta.get("snapshot_path"):
        rel_paths.add(str(meta["snapshot_path"]))
    for entry in meta.get("gallery") or []:
        if isinstance(entry, dict) and entry.get("path"):
            rel_paths.add(str(entry["path"]))
        elif isinstance(entry, str) and entry:
            rel_paths.add(entry)
    return rel_paths


def _unlink_media_paths_sync(
    media_root: Path, rel_paths: set[str] | list[str], log: logging.Logger
) -> None:
    """Off-thread safe unlink for one or more media paths confined to media_root."""
    root = media_root.resolve()
    for rel in rel_paths:
        if not rel:
            continue
        try:
            target = (root / rel).resolve()
            if target.is_relative_to(root) and target.is_file():
                target.unlink()
        except Exception as exc:
            log.warning("Failed to delete media file %s: %s", rel, exc)


def _load_primary_image_b64_sync(
    media_root: Path, rel_path: str | None, mime_by_ext: dict[str, str] | None = None
) -> tuple[str, str] | None:
    """Off-thread check, read, and base64-encode a local image path confined to media_root."""
    if not rel_path:
        return None
    root = media_root.resolve()
    img_file = (root / rel_path).resolve()
    if not img_file.is_relative_to(root) or not img_file.is_file():
        return None
    mime = "image/webp"
    if mime_by_ext is not None:
        detected = mime_by_ext.get(img_file.suffix.lower())
        if not detected:
            return None
        mime = detected
    return base64.b64encode(img_file.read_bytes()).decode("ascii"), mime


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _stage_uploaded_bytes_sync(
    media_root: Path, item_id: str, raw_bytes: bytes, filename: str | None
) -> str:
    now = datetime.now(timezone.utc)
    ext = _EXT_CLEAN_RE.sub("", Path(filename or "upload.bin").suffix.lower())[:12]
    if not ext or not ext.startswith(".") or ext == ".":
        ext = ".bin"
    rel = f"{now.year:04d}/{now.month:02d}/{item_id}_raw{ext}"
    out = media_root / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(raw_bytes)
    return rel


def _summary_blocks_search_text(raw_json: str | None) -> str | None:
    if not raw_json:
        return None
    try:
        return summary_to_search_text(SummaryOutput.model_validate_json(raw_json))
    except Exception:
        return None


def _item_search_text(row: Any, user_note: str | None) -> str:
    keys = row.keys()
    content = row["parsed_content"] if "parsed_content" in keys else None
    meta = _parse_json_dict(row["parsed_meta_json"]) if "parsed_meta_json" in keys else {}
    if content and meta.get("local_summary_only"):
        text = content
    else:
        text = _summary_blocks_search_text(row["summary_blocks_json"])
        if not text:
            text = content or row["summary_tldr"] or row["raw_text"] or ""
    return f"{text}\n{user_note}".strip() if user_note else text


def _item_tags(raw: str | None) -> list[str]:
    # A malformed legacy value should not prevent opening the whole feed or detail.
    return _parse_json_str_list(raw)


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


def _parse_audit_summary_fast(raw_json: str | None) -> tuple[str | None, list[str]]:
    """Extract only verdict_reason & red_flags via lightweight json.loads (skips full Pydantic validation per card)."""
    obj = _parse_json_dict(raw_json)
    if not obj:
        return None, []
    vr = obj.get("verdict_reason")
    rf = obj.get("red_flags")
    return (str(vr) if vr else None), ([str(x) for x in rf[:6]] if isinstance(rf, list) else [])


def _row_base_item_kwargs(
    row: Any, *, parsed_meta: dict[str, Any] | None = None, quality_audit: Any = _UNSET
) -> dict[str, Any]:
    """Extract shared ItemListItem / ItemDetail fields with O(1) column-presence checks."""
    keys = set(row.keys()) if hasattr(row, "keys") else frozenset()
    has_snap = bool(row["has_snapshot"]) if "has_snapshot" in keys else False
    if not has_snap:
        meta = parsed_meta if parsed_meta is not None else (
            _parse_json_dict(row["parsed_meta_json"]) if "parsed_meta_json" in keys else {}
        )
        has_snap = bool(meta.get("snapshot_path"))
    if quality_audit is _UNSET:
        verdict_reason, red_flags = _parse_audit_summary_fast(
            row["quality_audit_json"] if "quality_audit_json" in keys else None
        )
    elif quality_audit is not None:
        verdict_reason, red_flags = quality_audit.verdict_reason, quality_audit.red_flags
    else:
        verdict_reason, red_flags = None, []
    return {
        "id": row["id"], "connector": row["connector"], "source_type": row["source_type"],
        "status": row["status"], "degraded_reason": row["degraded_reason"],
        "summary_degraded_reason": row["summary_degraded_reason"] if "summary_degraded_reason" in keys else None,
        "audit_status": row["audit_status"] if "audit_status" in keys else None,
        "audit_attempts": int(row["audit_attempts"] or 0) if "audit_attempts" in keys else 0,
        "audit_next_retry_at": row["audit_next_retry_at"] if "audit_next_retry_at" in keys else None,
        "audit_error": row["audit_error"] if "audit_error" in keys else None,
        "audit_input_fingerprint": row["audit_input_fingerprint"] if "audit_input_fingerprint" in keys else None,
        "error_message": row["error_message"], "raw_url": row["raw_url"],
        "canonical_url": row["canonical_url"] if "canonical_url" in keys else None,
        "user_note": row["user_note"], "thumb_path": row["thumb_path"],
        "parsed_title": row["parsed_title"], "summary_tldr": row["summary_tldr"],
        "category": row["category"] or "未分类", "tags": _item_tags(row["tags_json"]),
        "is_read": bool(row["is_read"]), "is_starred": bool(row["is_starred"]),
        "is_archived": bool(row["is_archived"]),
        "remind_at": row["remind_at"] if "remind_at" in keys else None,
        "last_reviewed_at": row["last_reviewed_at"] if "last_reviewed_at" in keys else None,
        "review_count": int(row["review_count"] or 0) if "review_count" in keys else 0,
        "has_snapshot": has_snap,
        "quality_level": row["quality_level"] if "quality_level" in keys else None,
        "signal_score": row["signal_score"] if "signal_score" in keys else None,
        "verdict_reason": verdict_reason, "red_flags": red_flags,
        "quality_override": bool(row["quality_override"]) if "quality_override" in keys else False,
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _row_to_list_item(row: Any) -> ItemListItem:
    return ItemListItem(**_row_base_item_kwargs(row))


def _row_to_chat_message(row: Any) -> ItemChatMessage:
    return ItemChatMessage(
        id=row["id"], item_id=row["item_id"], role=row["role"],
        content=row["content"], created_at=row["created_at"],
    )


def _row_to_cited_item(row: Any) -> KbCitedItem:
    return KbCitedItem(
        id=row["id"], title=row["parsed_title"] or "未命名情报",
        source_type=row["source_type"], category=row["category"] or "未分类",
    )


def _rows_to_cited_items(
    item_ids: list[str], row_map: dict[str, Any], *, preserve_deleted: bool = True
) -> list[KbCitedItem]:
    cited: list[KbCitedItem] = []
    for iid in item_ids:
        if (row := row_map.get(iid)) is not None:
            cited.append(_row_to_cited_item(row))
        elif preserve_deleted:
            cited.append(KbCitedItem(id="", title="（该收藏已删除）", source_type="text", category="已删除"))
    return cited


def _row_to_item_detail(
    row: Any, *, include_content: bool, todo_rows: list[Any], chat_rows: list[Any],
    related_rows: list[Any], collection_ids: list[str],
    ai_directive: dict[str, Any] | None, available_lenses: list[str],
) -> ItemDetail:
    keys = set(row.keys()) if hasattr(row, "keys") else frozenset()
    parsed_meta = _parse_json_dict(row["parsed_meta_json"])
    quality_audit = _parse_quality_audit(row["quality_audit_json"] if "quality_audit_json" in keys else None)
    todos = []
    for t in todo_rows:
        tkeys = set(t.keys()) if hasattr(t, "keys") else frozenset()
        todos.append(TodoResponse(
            id=t["id"], is_manual=bool(t["is_manual"]) if "is_manual" in tkeys else False,
            item_id=t["item_id"], item_title=row["parsed_title"], item_source_type=row["source_type"],
            title=t["title"], due_hint=t["due_hint"], due_date=t["due_date"], priority=t["priority"],
            is_completed=bool(t["is_completed"]), completed_at=t["completed_at"],
            created_at=t["created_at"], updated_at=t["updated_at"],
        ))
    return ItemDetail(
        **_row_base_item_kwargs(row, parsed_meta=parsed_meta, quality_audit=quality_audit),
        ai_directive=ai_directive, available_lenses=available_lenses, group_id=row["group_id"],
        raw_text=row["raw_text"] if include_content else None, media_path=row["media_path"],
        snapshot_path=parsed_meta.get("snapshot_path"),
        parsed_content=row["parsed_content"] if include_content else None,
        parsed_meta=parsed_meta,
        summary_blocks=_parse_json_dict_or_none(row["summary_blocks_json"]),
        quality_audit=quality_audit, todos=todos,
        chat_messages=[_row_to_chat_message(c) for c in chat_rows],
        related_items=[_row_to_list_item(r) for r in related_rows],
        collection_ids=collection_ids,
    )


def _build_item_chat_context(row: Any) -> str:
    """Assemble grounded multi-section context text for single-item follow-up Q&A."""
    parts = [
        f"【当前情报标题】{row['parsed_title'] or '未命名情报'}",
        f"【来源类型】{row['source_type'] or 'text'}",
    ]
    if row["raw_url"]:
        parts.append(f"【原链接】{row['raw_url']}")
    if row["user_note"]:
        parts.append(f"【用户备注】{row['user_note']}")
    if row["summary_tldr"]:
        parts.append(f"【一句话省流】{row['summary_tldr']}")
    if (summary_text := _summary_blocks_search_text(row["summary_blocks_json"])) is not None:
        parts.append(f"【已生成结构化总结】\n{summary_text[:4000]}")
    if raw_body := (row["parsed_content"] or row["raw_text"] or "").strip():
        parts.append(f"【原始抓取内容（含正文/字幕/热评）】\n{raw_body[:18000]}")
    return "\n\n".join(parts)
