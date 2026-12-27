from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import secrets
import urllib.parse
import weakref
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
LONG_SCREENSHOT_MAX_HEIGHT = 4096
THUMB_LONG_EDGE = 480
MAX_SINGLE_DOWNLOAD_BYTES = 12 * 1024 * 1024  # 12 MB
_ARTICLE_DOWNLOAD_CONCURRENCY = 3

_DOWNLOAD_SEMS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_download_sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _DOWNLOAD_SEMS.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_ARTICLE_DOWNLOAD_CONCURRENCY)
        _DOWNLOAD_SEMS[loop] = sem
    return sem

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
    fallback_url: str = ""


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
        raw_w, raw_h = img.size
        is_tall_raw = min(raw_w, raw_h) > 0 and (max(raw_w, raw_h) / min(raw_w, raw_h)) > 2.5
        draft_cap = LONG_SCREENSHOT_MAX_HEIGHT if is_tall_raw else max_long_edge
        if (img.format or "").upper() == "JPEG" and max(raw_w, raw_h) > draft_cap:
            img.draft("RGB", (draft_cap, draft_cap))
        img = ImageOps.exif_transpose(img)
        orig_w, orig_h = img.size
        if is_tiny_dimensions(orig_w, orig_h):
            return None
        img = normalize_pil_mode(img)

        max_h = LONG_SCREENSHOT_MAX_HEIGHT if (orig_w > 0 and (orig_h / orig_w) > 2.5) else max_long_edge
        # Thumbnail in-place without allocating a full-resolution copy
        img.thumbnail((max_long_edge, max_h), Image.Resampling.LANCZOS)
        out_buf = io.BytesIO()
        img.save(out_buf, format="WEBP", quality=82, method=2)
        webp_bytes = out_buf.getvalue()
        width, height = img.size

        thumb_bytes: bytes | None = None
        if make_thumb:
            # Downscale in-place again since `webp_bytes` is already encoded
            img.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE), Image.Resampling.LANCZOS)
            thumb_buf = io.BytesIO()
            img.save(thumb_buf, format="WEBP", quality=78, method=1)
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
            img.save(thumb_buf, format="WEBP", quality=78, method=1)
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
                fallback_url=normalize_image_url(cand.fallback_url) if cand.fallback_url else "",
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
    nonce = secrets.token_hex(4)
    thumb_rel_candidate = f"{subdir}/{item_id}_{nonce}_thumb.webp"
    sem = _get_download_sem()

    async def _download_raw(target_url: str) -> bytes | None:
        resp = await safe_http_get(
            client,
            target_url,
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
        return resp.content

    async def _fetch_and_store_one(
        cand_idx: int,
        cand: ArticleImageCandidate,
        try_thumb: bool,
    ) -> tuple[StoredArticleImage, bool] | None:
        async with sem:
            try:
                raw_bytes: bytes | None = None
                try:
                    raw_bytes = await _download_raw(cand.url)
                except Exception as exc:
                    logger.debug("Primary article image fetch failed for %s: %s", cand.url, exc)
                if raw_bytes is None and cand.fallback_url and cand.fallback_url != cand.url:
                    try:
                        raw_bytes = await _download_raw(cand.fallback_url)
                    except Exception as exc:
                        logger.debug("Fallback article image fetch failed for %s: %s", cand.fallback_url, exc)
                if not raw_bytes:
                    return None
                rel_path = f"{subdir}/{item_id}_{nonce}_img{cand_idx}.webp"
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
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Article image download/compress failed for %s: %s", cand.url, exc)
                return None

    # Bounded sliding-window pool: keeps global semaphore saturated without wave barriers and
    # cancels remaining candidate tasks immediately once `max_images` valid images succeed.
    completed: dict[int, StoredArticleImage] = {}
    thumb_written_idx: int | None = None
    in_flight: dict[asyncio.Task[tuple[StoredArticleImage, bool] | None], int] = {}
    cursor = 0
    pool_limit = min(4, max(1, max_images))

    def _spawn_more() -> None:
        nonlocal cursor
        remaining_needed = max_images - len(completed)
        if remaining_needed <= 0:
            return
        target_active = min(pool_limit, remaining_needed)
        while len(in_flight) < target_active and cursor < len(deduped):
            orig_idx = cursor
            cand = deduped[cursor]
            cursor += 1
            task = asyncio.create_task(
                _fetch_and_store_one(
                    orig_idx + 1,
                    cand,
                    try_thumb=(orig_idx == 0),
                )
            )
            in_flight[task] = orig_idx

    try:
        _spawn_more()
        while in_flight and len(completed) < max_images:
            done, _ = await asyncio.wait(in_flight.keys(), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                orig_idx = in_flight.pop(task)
                try:
                    res = task.result()
                except asyncio.CancelledError:
                    continue
                except Exception as exc:
                    logger.debug("Article image task failed for idx=%d: %s", orig_idx, exc)
                    continue
                if res is None:
                    continue
                item, wrote_thumb = res
                completed[orig_idx] = item
                if wrote_thumb:
                    thumb_written_idx = orig_idx
            if len(completed) < max_images:
                _spawn_more()
    except Exception as exc:
        logger.warning("Article image batch download failed: %s", exc)
    finally:
        if in_flight:
            pending_tasks = list(in_flight.keys())
            for task in pending_tasks:
                task.cancel()
            await asyncio.gather(*pending_tasks, return_exceptions=True)

    ordered_keys = sorted(completed.keys())[:max_images]
    stored = [completed[k] for k in ordered_keys]

    thumb_rel: str | None = None
    if stored:
        if thumb_written_idx is not None and ordered_keys[0] == thumb_written_idx:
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
