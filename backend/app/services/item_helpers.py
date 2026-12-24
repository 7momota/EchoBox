from __future__ import annotations

import base64
import inspect
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.models.schemas import ItemListItem, QualityAuditOutput, SummaryOutput
from app.services.llm_service import summary_to_search_text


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
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {
        key: val
        for key, val in kwargs.items()
        if key in params and params[key].kind != inspect.Parameter.POSITIONAL_ONLY
    }


async def _call_with_optional_kwargs(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke an async callable while safely dropping kwargs not accepted by test doubles."""
    return await fn(*args, **_filter_optional_kwargs(fn, kwargs))


def _extract_item_media_paths(row: Any) -> set[str]:
    """Collect relative media/thumb/snapshot/gallery file paths owned by an item row."""
    rel_paths: set[str] = set()
    for rel in (row["media_path"], row["thumb_path"]):
        if rel:
            rel_paths.add(str(rel))
    try:
        meta = json.loads(row["parsed_meta_json"] or "{}")
        if isinstance(meta, dict):
            if meta.get("snapshot_path"):
                rel_paths.add(str(meta["snapshot_path"]))
            for entry in meta.get("gallery") or []:
                if isinstance(entry, dict) and entry.get("path"):
                    rel_paths.add(str(entry["path"]))
                elif isinstance(entry, str) and entry:
                    rel_paths.add(entry)
    except Exception:
        pass
    return rel_paths


def _unlink_media_paths_sync(
    media_root: Path,
    rel_paths: set[str] | list[str],
    log: logging.Logger,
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
    media_root: Path,
    rel_path: str | None,
    mime_by_ext: dict[str, str] | None = None,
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
    encoded = base64.b64encode(img_file.read_bytes()).decode("ascii")
    return encoded, mime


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
    i.quality_level, i.signal_score, CASE WHEN i.quality_level IN ('low','caution')
        THEN i.quality_audit_json END AS quality_audit_json, i.quality_override,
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
