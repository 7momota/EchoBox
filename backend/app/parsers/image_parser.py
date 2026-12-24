from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.http_client import get_shared_http_client
from app.core.net_guard import safe_http_get
from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext

logger = logging.getLogger(__name__)

MAX_LONG_EDGE = 2048
LONG_SCREENSHOT_MAX_HEIGHT = 4096
THUMB_LONG_EDGE = 480
MAX_IMAGE_DOWNLOAD_BYTES = 12 * 1024 * 1024


def _read_file_if_exists_sync(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def normalize_pil_mode(img: Image.Image) -> Image.Image:
    """Convert PIL images cleanly without turning palette/alpha transparency solid black."""
    if img.mode in ("RGB", "RGBA"):
        return img
    if img.mode in ("LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        return img.convert("RGBA")
    return img.convert("RGB")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


class ImageParser(BaseParser):
    """Compresses screenshots to HD WebP (<=2048px) + thumbnail and prepares base64 for Vision LLM."""

    source_type = SourceType.IMAGE

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        return explicit_source_type == SourceType.IMAGE

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        raw_bytes = data.media_bytes
        existing_rel = data.media_path
        extra = data.extra_meta or {}

        # Case 1: Retrying or consuming a staged uploaded image on disk
        if raw_bytes is None and existing_rel:
            raw_bytes = await asyncio.to_thread(_read_file_if_exists_sync, ctx.media_root / existing_rel)

        # Case 2: Deferred WeCom / WeCom KF image download via MediaId, with SSRF-safe PicUrl fallback
        if raw_bytes is None and extra.get("wecom_kf_media_id") and ctx.wecom_kf_connector:
            try:
                raw_bytes = await ctx.wecom_kf_connector.download_media(extra["wecom_kf_media_id"])
            except Exception as exc:
                logger.warning("WeCom KF media/get failed (%s)", exc)

        if raw_bytes is None and extra.get("wecom_media_id") and ctx.wecom_connector:
            try:
                raw_bytes = await ctx.wecom_connector.download_media(extra["wecom_media_id"])
            except Exception as exc:
                logger.warning("WeCom media/get failed (%s), trying PicUrl fallback", exc)

        if raw_bytes is None and extra.get("wecom_pic_url"):
            try:
                resp = await safe_http_get(
                    get_shared_http_client(),
                    str(extra["wecom_pic_url"]),
                    max_bytes=MAX_IMAGE_DOWNLOAD_BYTES,
                    timeout=20.0,
                )
                if resp.status_code == 200 and resp.content:
                    raw_bytes = resp.content
            except Exception as exc:
                logger.warning("WeCom PicUrl fallback failed: %s", exc)

        if not raw_bytes:
            return ParsedContent(
                source_type=self.source_type,
                title="无法读取截图",
                content=data.user_note or data.raw_text or "图片数据缺失，请重新发送。",
                degraded_reason="image_missing",
            )

        try:
            rel_media, rel_thumb, img_b64, size_bytes, width, height = await asyncio.to_thread(
                self._save_and_compress,
                raw_bytes,
                data.item_id,
                ctx.media_root,
                existing_rel,
            )
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError) as exc:
            logger.warning("ImageParser failed to decode image for %s: %s", data.item_id, exc)
            return ParsedContent(
                source_type=self.source_type,
                title=data.user_note[:36] if data.user_note else "无法识别的图片格式",
                content=data.user_note or data.raw_text or "上传的图片文件已损坏或属于不支持的格式（如 HEIC/SVG），请转为 PNG/JPG 后重试。",
                degraded_reason="image_invalid",
            )

        note_parts = []
        if data.user_note:
            note_parts.append(f"用户批注：{data.user_note}")
        elif data.raw_text and data.raw_text != "微信转发截图":
            note_parts.append(f"附带文字：{data.raw_text}")

        return ParsedContent(
            source_type=self.source_type,
            title=data.user_note[:36] if data.user_note else "截图情报",
            content="\n".join(note_parts) if note_parts else "请识别并结构化总结这张截图中的所有关键信息。",
            meta={"width": width, "height": height, "format": "webp", "size_bytes": size_bytes},
            media_path=rel_media,
            thumb_path=rel_thumb,
            image_base64=img_b64,
            image_mime="image/webp",
        )

    def _save_and_compress(
        self,
        raw_bytes: bytes,
        item_id: str,
        media_root: Path,
        existing_rel: str | None = None,
    ) -> tuple[str, str, str, int, int, int]:
        # Determine canonical target WebP paths (never write WebP bytes under a non-.webp staged filename)
        reuse_existing_webp = bool(
            existing_rel and existing_rel.lower().endswith(".webp") and "_raw." not in existing_rel
        )
        if reuse_existing_webp and existing_rel:
            rel_media = existing_rel
            stem = str(Path(existing_rel).with_suffix(""))
            rel_thumb = f"{stem}_thumb.webp"
        else:
            now = datetime.now(timezone.utc)
            subdir = f"{now.year:04d}/{now.month:02d}"
            rel_media = f"{subdir}/{item_id}.webp"
            rel_thumb = f"{subdir}/{item_id}_thumb.webp"

        media_file = media_root / rel_media
        thumb_file = media_root / rel_thumb

        with Image.open(io.BytesIO(raw_bytes)) as img:
            raw_w, raw_h = img.size
            max_h_allowed = (
                LONG_SCREENSHOT_MAX_HEIGHT if (raw_w > 0 and (raw_h / raw_w) > 2.5) else MAX_LONG_EDGE
            )
            is_already_compact_webp = (
                reuse_existing_webp
                and (img.format or "").upper() == "WEBP"
                and raw_w <= MAX_LONG_EDGE
                and raw_h <= max_h_allowed
                and media_file.exists()
            )
            if is_already_compact_webp:
                width, height = raw_w, raw_h
                webp_bytes = raw_bytes
                if not thumb_file.exists():
                    thumb = normalize_pil_mode(img)
                    thumb.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE), Image.Resampling.LANCZOS)
                    thumb_buf = io.BytesIO()
                    thumb.save(thumb_buf, format="WEBP", quality=78, method=1)
                    _atomic_write_bytes(thumb_file, thumb_buf.getvalue())
                img_b64 = base64.b64encode(webp_bytes).decode("ascii")
                return (
                    rel_media.replace("\\", "/"),
                    rel_thumb.replace("\\", "/"),
                    img_b64,
                    len(webp_bytes),
                    width,
                    height,
                )

            is_tall_raw = min(raw_w, raw_h) > 0 and (max(raw_w, raw_h) / min(raw_w, raw_h)) > 2.5
            draft_cap = LONG_SCREENSHOT_MAX_HEIGHT if is_tall_raw else MAX_LONG_EDGE
            if (img.format or "").upper() == "JPEG" and max(raw_w, raw_h) > draft_cap:
                img.draft("RGB", (draft_cap, draft_cap))

            img = ImageOps.exif_transpose(img)
            img = normalize_pil_mode(img)

            # Preserve legibility on long vertical mobile screenshots (height/width > 2.5 -> up to 4096px)
            orig_w, orig_h = img.size
            max_h = LONG_SCREENSHOT_MAX_HEIGHT if (orig_w > 0 and (orig_h / orig_w) > 2.5) else MAX_LONG_EDGE
            # HD compressed copy in-place (avoids full-res copy RAM spike)
            img.thumbnail((MAX_LONG_EDGE, max_h), Image.Resampling.LANCZOS)
            hd_buf = io.BytesIO()
            img.save(hd_buf, format="WEBP", quality=85, method=2)
            webp_bytes = hd_buf.getvalue()
            width, height = img.size

            # Thumbnail derived in-place from downscaled `img` (already encoded above)
            img.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE), Image.Resampling.LANCZOS)
            thumb_buf = io.BytesIO()
            img.save(thumb_buf, format="WEBP", quality=78, method=1)
            thumb_bytes = thumb_buf.getvalue()

        _atomic_write_bytes(media_file, webp_bytes)
        _atomic_write_bytes(thumb_file, thumb_bytes)
        img_b64 = base64.b64encode(webp_bytes).decode("ascii")

        return (
            rel_media.replace("\\", "/"),
            rel_thumb.replace("\\", "/"),
            img_b64,
            len(webp_bytes),
            width,
            height,
        )
