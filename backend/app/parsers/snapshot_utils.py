from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _save_snapshot_sync(
    item_id: str,
    media_root: Path,
    payload: dict[str, Any],
) -> str:
    now = datetime.now(timezone.utc)
    rel_path = f"{now.year:04d}/{now.month:02d}/{item_id}_snapshot.json"
    out_file = media_root / rel_path
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = out_file.with_name(out_file.name + ".tmp")
    tmp_file.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(tmp_file, out_file)
    return rel_path.replace("\\", "/")


async def save_offline_snapshot(
    *,
    item_id: str,
    media_root: Path,
    source_type: str,
    original_url: str,
    title: str,
    author: str = "",
    body_text: str = "",
    comments: list[str] | None = None,
    gallery: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> str | None:
    """Save a safe, structured, self-contained offline readable snapshot (JSON + local gallery references)."""
    clean_body = (body_text or "").strip()
    clean_comments = [str(c).strip() for c in (comments or []) if str(c).strip()][:20]
    clean_gallery = list(gallery or [])
    if not clean_body and not clean_gallery and not clean_comments:
        return None

    paragraphs = [p.strip() for p in clean_body.splitlines() if p.strip()]
    payload: dict[str, Any] = {
        "version": 1,
        "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_type": source_type,
        "original_url": original_url or "",
        "title": (title or "").strip(),
        "author": (author or "").strip(),
        "body_text": clean_body[:80000],
        "paragraphs": paragraphs[:500],
        "comments": clean_comments,
        "gallery": clean_gallery,
    }
    if extra:
        payload["extra"] = extra

    try:
        return await asyncio.to_thread(_save_snapshot_sync, item_id, media_root, payload)
    except Exception as exc:
        logger.warning("Failed to save offline snapshot for %s: %s", item_id, exc)
        return None


def load_offline_snapshot_sync(rel_path: str | None, media_root: Path) -> dict[str, Any] | None:
    if not rel_path or "\x00" in rel_path:
        return None
    try:
        resolved_root = media_root.resolve()
        target = (resolved_root / rel_path).resolve()
        if not target.is_relative_to(resolved_root) or not target.is_file():
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.debug("Failed to read offline snapshot %s: %s", rel_path, exc)
        return None
