from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from app.core.http_client import get_shared_http_client
from app.core.net_guard import safe_http_get, sanitize_header_value
from app.models.domain import ImageAttachment
from app.parsers.image_parser import normalize_pil_mode

logger = logging.getLogger(__name__)

ARTICLE_IMG_LONG_EDGE = 1280
THUMB_LONG_EDGE = 480
MAX_SINGLE_DOWNLOAD_BYTES = 12 * 1024 * 1024  # 12 MB

_SKIP_URL_RE = re.compile(
    r"(avatar|headimg|user_icon|emoji|emoticon|cube_|share_qrcode|qrcode|favicon|badge|medal|\.svg(\?|$))",
    re.IGNORECASE,
)
_MAXC_HOST_RE = re.compile(r"(?:^|\.)max-c\.com$", re.IGNORECASE)
_IMAGE_TRANSFORM_QS_RE = re.compile(r"(?:^|&)(?:imageMogr2|imageView2|x-oss-process|imageSlim|wx_fmt|tp|wxfrom|wx_lazy)\b", re.IGNORECASE)


@dataclass
class ArticleImageCandidate:
    """Raw image candidate discovered inside an article body."""

    url: str
    caption: str = ""
    width: int = 0
    height: int = 0


@dataclass
class StoredArticleImage:
    """Compressed local copy + base64 payload for Vision LLM & UI gallery."""

    rel_path: str
    mime: str
    base64_data: str
    width: int
    height: int
    caption: str = ""
    source_url: str = ""

    def to_attachment(self) -> ImageAttachment:
        return ImageAttachment(
            base64_data=self.base64_data,
            mime=self.mime,
            caption=self.caption,
            rel_path=self.rel_path,
        )

    def to_gallery_entry(self) -> dict[str, Any]:
        return {
            "path": self.rel_path,
            "caption": self.caption,
            "width": self.width,
            "height": self.height,
        }


def normalize_image_url(url: str, base_url: str = "") -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    elif base_url and not cleaned.startswith(("http://", "https://", "data:")):
        cleaned = urllib.parse.urljoin(base_url, cleaned)
    if not cleaned.startswith(("http://", "https://")):
        return ""
    return cleaned


def normalize_image_dedupe_key(url: str) -> str:
    """Canonical dedupe key: strip CDN transform params on HeyBox/OSS/Qiniu/WeChat, keep ID queries elsewhere."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").strip()
    if _MAXC_HOST_RE.search(host):
        return f"max-c.com{path}"
    query = (parsed.query or "").strip()
    if not query or _IMAGE_TRANSFORM_QS_RE.search(query):
        return f"{host}{path}"
    return f"{host}{path}?{query}"


def is_decorative_image_url(url: str) -> bool:
    return bool(_SKIP_URL_RE.search(url or ""))


def is_tiny_dimensions(width: int, height: int) -> bool:
    if width <= 0 or height <= 0:
        return False
    # Allow wide horizontal UI bars (e.g. 1218x294), reject tiny icons/avatars/spacers
    return max(width, height) < 180 or min(width, height) < 40 or (width * height) < 18000


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def _compress_to_webp(
    raw_bytes: bytes,
    max_long_edge: int = ARTICLE_IMG_LONG_EDGE,
    make_thumb: bool = False,
) -> tuple[bytes, bytes | None, int, int] | None:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        orig_w, orig_h = img.size
        if is_tiny_dimensions(orig_w, orig_h):
            return None
        img = normalize_pil_mode(img)

        # Thumbnail in-place without allocating a full-resolution copy
        img.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
        out_buf = io.BytesIO()
        img.save(out_buf, format="WEBP", quality=82, method=4)
        webp_bytes = out_buf.getvalue()
        width, height = img.size

        thumb_bytes: bytes | None = None
        if make_thumb:
            # Downscale in-place again since `webp_bytes` is already encoded
            img.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE), Image.Resampling.LANCZOS)
            thumb_buf = io.BytesIO()
            img.save(thumb_buf, format="WEBP", quality=78, method=4)
            thumb_bytes = thumb_buf.getvalue()

        return webp_bytes, thumb_bytes, width, height


def _compress_and_persist_one_sync(
    raw_bytes: bytes,
    cand: ArticleImageCandidate,
    rel_path: str,
    media_root: Path,
    max_long_edge: int,
    make_thumb: bool,
    thumb_rel: str,
) -> tuple[StoredArticleImage, bool] | None:
    compressed = _compress_to_webp(
        raw_bytes,
        max_long_edge=max_long_edge,
        make_thumb=make_thumb,
    )
    if compressed is None:
        return None
    webp_bytes, thumb_bytes, width, height = compressed
    _atomic_write_bytes(media_root / rel_path, webp_bytes)

    wrote_thumb = False
    if make_thumb and thumb_bytes:
        _atomic_write_bytes(media_root / thumb_rel, thumb_bytes)
        wrote_thumb = True

    stored = StoredArticleImage(
        rel_path=rel_path.replace("\\", "/"),
        mime="image/webp",
        base64_data=base64.b64encode(webp_bytes).decode("ascii"),
        width=width,
        height=height,
        caption=cand.caption,
        source_url=cand.url,
    )
    return stored, wrote_thumb


def _make_thumb_from_file_sync(src_file: Path, thumb_file: Path) -> bool:
    try:
        with Image.open(src_file) as img:
            img = normalize_pil_mode(img)
            img.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE), Image.Resampling.LANCZOS)
            thumb_buf = io.BytesIO()
            img.save(thumb_buf, format="WEBP", quality=78, method=4)
            thumb_bytes = thumb_buf.getvalue()
        _atomic_write_bytes(thumb_file, thumb_bytes)
        return True
    except Exception as exc:
        logger.debug("Fallback thumbnail generation failed for %s: %s", src_file, exc)
        return False


async def download_and_store_article_images(
    candidates: list[ArticleImageCandidate],
    item_id: str,
    media_root: Path,
    headers: dict[str, str] | None = None,
    max_images: int = 6,
    max_long_edge: int = ARTICLE_IMG_LONG_EDGE,
) -> tuple[list[StoredArticleImage], str | None]:
    """Download, filter, compress, and persist article images for Vision LLM & gallery."""
    if max_images <= 0 or not candidates:
        return [], None

    # Deduplicate and pre-filter candidates before downloading
    deduped: list[ArticleImageCandidate] = []
    seen_keys: set[str] = set()
    for cand in candidates:
        url = normalize_image_url(cand.url)
        if not url or is_decorative_image_url(url):
            continue
        if is_tiny_dimensions(cand.width, cand.height):
            continue
        key = normalize_image_dedupe_key(url)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(
            ArticleImageCandidate(
                url=url,
                caption=cand.caption.strip()[:120],
                width=cand.width,
                height=cand.height,
            )
        )
        # Allow a small buffer in case a few candidates fail or turn out tiny
        if len(deduped) >= max_images + 4:
            break

    if not deduped:
        return [], None

    req_headers: dict[str, str] = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if headers:
        for k, v in headers.items():
            # Never forward site login cookies or auth headers to third-party image CDNs
            if k.lower() in ("cookie", "authorization"):
                continue
            sv = sanitize_header_value(v)
            if sv:
                req_headers[k] = sv

    client = get_shared_http_client()
    now = datetime.now(timezone.utc)
    subdir = f"{now.year:04d}/{now.month:02d}"
    thumb_rel_candidate = f"{subdir}/{item_id}_thumb.webp"
    sem = asyncio.Semaphore(4)

    async def _fetch_and_store_one(
        cand_idx: int,
        cand: ArticleImageCandidate,
        try_thumb: bool,
    ) -> tuple[StoredArticleImage, bool] | None:
        async with sem:
            try:
                resp = await safe_http_get(
                    client,
                    cand.url,
                    max_bytes=MAX_SINGLE_DOWNLOAD_BYTES,
                    headers=req_headers,
                    raise_on_too_large=False,
                    timeout=12.0,
                )
                if resp.status_code != 200 or not resp.content:
                    return None
                ct = (resp.headers.get("content-type") or "").lower()
                if "svg" in ct or "text/html" in ct:
                    return None
                raw_bytes = resp.content
                del resp
                rel_path = f"{subdir}/{item_id}_img{cand_idx}.webp"
                return await asyncio.to_thread(
                    _compress_and_persist_one_sync,
                    raw_bytes,
                    cand,
                    rel_path,
                    media_root,
                    max_long_edge,
                    try_thumb,
                    thumb_rel_candidate,
                )
            except Exception as exc:
                logger.debug("Article image download/compress failed for %s: %s", cand.url, exc)
                return None

    # Demand-driven waves: fetch only `need` candidates per wave, compress & discard raw bytes immediately,
    # and stop as soon as `max_images` succeed while preserving original candidate order.
    stored: list[StoredArticleImage] = []
    thumb_written = False
    cursor = 0
    try:
        while len(stored) < max_images and cursor < len(deduped):
            need = max_images - len(stored)
            batch = deduped[cursor : cursor + need]
            base_idx = cursor
            cursor += len(batch)
            tasks = [
                _fetch_and_store_one(
                    base_idx + offset + 1,
                    cand,
                    try_thumb=(not thumb_written and len(stored) == 0 and offset == 0),
                )
                for offset, cand in enumerate(batch)
            ]
            results = await asyncio.gather(*tasks)
            for res in results:
                if res is None:
                    continue
                item, wrote_thumb = res
                stored.append(item)
                if wrote_thumb:
                    thumb_written = True
    except Exception as exc:
        logger.warning("Article image batch download failed: %s", exc)
        if not stored:
            return [], None

    thumb_rel: str | None = None
    if stored:
        if thumb_written:
            thumb_rel = thumb_rel_candidate.replace("\\", "/")
        else:
            ok_thumb = await asyncio.to_thread(
                _make_thumb_from_file_sync,
                media_root / stored[0].rel_path,
                media_root / thumb_rel_candidate,
            )
            if ok_thumb:
                thumb_rel = thumb_rel_candidate.replace("\\", "/")

    return stored, thumb_rel


def load_gallery_attachments(
    gallery_meta: Any,
    media_root: Path,
    max_images: int = 6,
) -> list[ImageAttachment]:
    """Reload previously persisted article gallery images from disk for re-summarization."""
    if max_images <= 0 or not isinstance(gallery_meta, list):
        return []
    resolved_root = media_root.resolve()
    attachments: list[ImageAttachment] = []
    for entry in gallery_meta:
        if len(attachments) >= max_images:
            break
        if isinstance(entry, str):
            rel = entry
            caption = ""
        elif isinstance(entry, dict):
            rel = str(entry.get("path") or "").strip()
            caption = str(entry.get("caption") or "").strip()
        else:
            continue
        if not rel:
            continue
        try:
            target = (resolved_root / rel).resolve()
            if not target.is_relative_to(resolved_root) or not target.is_file():
                continue
            b64 = base64.b64encode(target.read_bytes()).decode("ascii")
            attachments.append(
                ImageAttachment(
                    base64_data=b64,
                    mime="image/webp" if target.suffix.lower() == ".webp" else "image/jpeg",
                    caption=caption,
                    rel_path=rel,
                )
            )
        except Exception as exc:
            logger.debug("Failed to reload gallery image %s: %s", rel, exc)
    return attachments
