from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.models.schemas import ItemListItem, QualityAuditOutput, SummaryOutput
from app.services.llm_service import summary_to_search_text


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
