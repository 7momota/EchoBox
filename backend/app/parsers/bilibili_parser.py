from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageOps, ImageStat

from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    host_matches_domain,
    safe_http_get,
    sanitize_header_value,
    validate_public_url,
)
from app.models.domain import ImageAttachment, ParsedContent, SourceType
from app.parsers.asr_utils import transcribe_audio_bytes
from app.parsers.base import BaseParser, ParseInput, ParserContext
from app.parsers.common import DESKTOP_CHROME_UA, clean_cookie_header, make_headers, safe_int
from app.parsers.image_parser import normalize_pil_mode

logger = logging.getLogger(__name__)

_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")

MAX_ASR_DURATION_SEC = 3600
MAX_ASR_AUDIO_BYTES = 24 * 1024 * 1024  # 24 MB (safe under standard 25 MB ASR upload limit)
MAX_BILI_FETCH_BYTES = 8 * 1024 * 1024
THUMB_LONG_EDGE = 480
_WBI_CACHE_TTL_SEC = 6 * 3600.0
_BUVID_CACHE_TTL_SEC = 24 * 3600.0
_CACHE_MAX_ENTRIES = 16

# Official Bilibili WBI mixin key permutation table
_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

_BILI_ORIGIN = "https://www.bilibili.com"
_DEFAULT_HEADERS = make_headers(_BILI_ORIGIN + "/", {"Origin": _BILI_ORIGIN, "User-Agent": DESKTOP_CHROME_UA})


def parse_bilibili_cookie_input(raw: str) -> dict[str, str]:
    """Accept either a bare SESSDATA value or a full browser Cookie header string."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return {}
    # Preserve raw values for callers inspecting pasted input. Sanitize each pair before sending.
    if cleaned.isascii() and "\r" not in cleaned and "\n" not in cleaned:
        cleaned = clean_cookie_header(cleaned)
    elif cleaned[:7].lower() == "cookie:":
        cleaned = cleaned[7:].strip()
    known = ("SESSDATA=", "buvid3=", "bili_jct=", "DedeUserID=")
    if "=" not in cleaned or (";" not in cleaned and not any(key in cleaned for key in known)):
        return {"SESSDATA": cleaned}
    return {key.strip(): value.strip() for key, sep, value in
            (part.partition("=") for part in cleaned.split(";")) if sep and key.strip()}


def _sanitize_bili_cookies(pairs: dict[str, str]) -> dict[str, str]:
    return {k: v for key, value in pairs.items()
            if (k := sanitize_header_value(key)) and (v := sanitize_header_value(value))}


def _video_headers(bvid, headers):
    return {**(headers or _DEFAULT_HEADERS), "Referer": f"{_BILI_ORIGIN}/video/{bvid}/"}


def format_timestamp(seconds: float) -> str:
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{rem:02d}"
    return f"{mins:02d}:{rem:02d}"


def merge_subtitle_segments(body: list[dict[str, Any]], window_sec: int = 25) -> str:
    """Merge granular per-second subtitle items into timestamped ~25s paragraphs."""
    if not body:
        return ""
    lines: list[str] = []
    bucket_start: float | None = None
    bucket_texts: list[str] = []

    for entry in body:
        text = str(entry.get("content", "")).strip()
        if not text:
            continue
        start = float(entry.get("from", entry.get("start_timestamp", entry.get("start", 0.0))) or 0.0)
        if bucket_start is None:
            bucket_start = start
        if start - bucket_start >= window_sec and bucket_texts:
            lines.append(f"[{format_timestamp(bucket_start)}] {' '.join(bucket_texts)}")
            bucket_start = start
            bucket_texts = [text]
        else:
            bucket_texts.append(text)

    if bucket_texts and bucket_start is not None:
        lines.append(f"[{format_timestamp(bucket_start)}] {' '.join(bucket_texts)}")
    return "\n".join(lines)


def _get_mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in _MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def sign_wbi_params(params: dict[str, Any], img_key: str, sub_key: str) -> dict[str, str]:
    """Compute Bilibili WBI wts & w_rid query parameters."""
    mixin_key = _get_mixin_key(img_key + sub_key)
    signed = {str(k): str(v) for k, v in params.items()}
    signed["wts"] = str(int(time.time()))
    cleaned = {}
    for k in sorted(signed.keys()):
        v = "".join(ch for ch in signed[k] if ch not in "!'()*")
        cleaned[k] = v
    query = urllib.parse.urlencode(cleaned)
    cleaned["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return cleaned


def extract_page_number(url: str) -> int:
    """Extract 1-based multi-part page number (?p=2) from Bilibili URL."""
    if not url:
        return 1
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        raw_p = (qs.get("p") or ["1"])[0]
        # Page numbers must be integers, even though safe_int also accepts decimal fractions.
        page = str(raw_p).strip()
        if not re.fullmatch(r"[+-]?\d++(?:_\d++)*+", page):
            return 1
        return max(1, safe_int(page, 1))
    except (TypeError, ValueError):
        return 1


def parse_conclusion_result(model_result: dict[str, Any]) -> tuple[str, str, str]:
    """Extract (official_summary, formatted_outline, merged_transcript) from Bilibili AI conclusion."""
    if not isinstance(model_result, dict):
        return "", "", ""

    official_summary = str(model_result.get("summary") or "").strip()

    outline_lines: list[str] = []
    for sec in model_result.get("outline") or []:
        if not isinstance(sec, dict):
            continue
        sec_title = str(sec.get("title") or "").strip()
        sec_ts = sec.get("timestamp")
        if sec_title:
            ts_str = f"[{format_timestamp(float(sec_ts))}] " if sec_ts is not None else ""
            outline_lines.append(f"### {ts_str}{sec_title}")
        for part in sec.get("part_outline") or []:
            if not isinstance(part, dict):
                continue
            p_content = str(part.get("content") or "").strip()
            p_ts = part.get("timestamp")
            if p_content:
                pts = f"[{format_timestamp(float(p_ts))}] " if p_ts is not None else ""
                outline_lines.append(f"- {pts}{p_content}")

    transcript_entries: list[dict[str, Any]] = []
    for block in model_result.get("subtitle") or []:
        if not isinstance(block, dict):
            continue
        for seg in block.get("part_subtitle") or []:
            if isinstance(seg, dict) and str(seg.get("content") or "").strip():
                transcript_entries.append(
                    {
                        "from": seg.get("start_timestamp", 0),
                        "content": seg.get("content", ""),
                    }
                )
    merged_transcript = merge_subtitle_segments(transcript_entries, window_sec=25)
    return official_summary, "\n".join(outline_lines).strip(), merged_transcript


_NOISE_SUBTITLE_RE = re.compile(
    r"(?:♪|♫|♬|纯音乐|音乐|bgm|music|applause|laughter|\[[^\]]{1,16}\]|\([^\)]{1,16}\)|[\s\W_]+)",
    re.IGNORECASE,
)


def is_valid_bilibili_subtitle_url(sub_url: str, aid: int | None = None, cid: int | None = None) -> bool:
    """Detect Bilibili /x/player/v2 anti-scraper honeypot ('poisoned') AI subtitle URLs.

    Genuine Bilibili AI subtitle URLs encode `{aid}{cid}` in `/bfs/ai_subtitle/prod/{aid}{cid}<hash>`,
    whereas honeypot responses inject a random unrelated video's `{other_aid}{other_cid}`.
    """
    u = (sub_url or "").strip()
    if not u:
        return False
    if u.startswith("//"):
        u = "https:" + u
    try:
        parsed = urllib.parse.urlparse(u)
    except Exception:
        return False
    path = (parsed.path or "").strip()
    if "/bfs/ai_subtitle/" in path.lower():
        basename = path.rsplit("/", 1)[-1]
        if aid and cid:
            if str(aid) not in basename or str(cid) not in basename:
                return False
        elif cid and str(cid) not in basename:
            return False
    return True


def is_meaningful_transcript_text(text: str) -> bool:
    """Reject transcripts that consist purely of BGM/music markers (e.g. `♪ 音乐 ♪`) or empty noise."""
    stripped = re.sub(r"\[\d{2}:\d{2}(?::\d{2})?\]", "", text or "").strip()
    raw_compact = re.sub(r"\s+", "", stripped)
    if not raw_compact:
        return False
    clean = _NOISE_SUBTITLE_RE.sub("", stripped)
    if len(clean) < 6:
        return False
    if len(raw_compact) >= 16 and (len(clean) / len(raw_compact)) < 0.25:
        return False
    return True


def validate_subtitle_body(body: list[dict[str, Any]], duration_sec: int = 0) -> tuple[bool, str]:
    """Validate subtitle segments against video duration and music-only noise."""
    if not isinstance(body, list) or not body:
        return False, "subtitle_empty"

    max_ts = 0.0
    texts: list[str] = []
    for seg in body:
        if not isinstance(seg, dict):
            continue
        t = str(seg.get("content") or seg.get("text") or "").strip()
        if t:
            texts.append(t)
        try:
            ts = float(seg.get("to") if seg.get("to") is not None else seg.get("from", 0.0) or 0.0)
            if ts > max_ts:
                max_ts = ts
        except (TypeError, ValueError):
            pass

    if not texts:
        return False, "subtitle_empty"

    if duration_sec > 0:
        allowed_max = float(duration_sec) + max(20.0, float(duration_sec) * 0.25)
        if max_ts > allowed_max:
            return False, f"subtitle_duration_mismatch(max={int(max_ts)}s,dur={duration_sec}s)"

    if not is_meaningful_transcript_text(" ".join(texts)):
        return False, "subtitle_music_or_noise_only"

    return True, ""


def _safe_json(resp: httpx.Response) -> dict[str, Any] | None:
    if resp.status_code != 200 or not resp.content:
        return None
    try:
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def _api_json(client, path, headers, params=None, *, timeout=20.0) -> dict[str, Any]:
    """Only fixed API paths receive the caller's per-request Bilibili headers."""
    url = "https://api.bilibili.com/x/" + path
    options = {"params": params} if params is not None else {}
    response = await client.get(url, headers=headers or _DEFAULT_HEADERS, timeout=timeout, **options)
    return _safe_json(response) or {}


async def _download_image(client, url) -> bytes | None:
    # Cover and sprite URLs are external. Never forward authenticated API headers.
    try:
        response = await safe_http_get(client, url, max_bytes=MAX_BILI_FETCH_BYTES,
                                       headers=_DEFAULT_HEADERS, raise_on_too_large=False, timeout=15.0)
        if response.status_code == 200 and response.content:
            return response.content
    except Exception as exc:
        logger.debug("Bilibili image download skipped: %s", type(exc).__name__)
    return None


async def _optional(label, task, default):
    if task is not None:
        try:
            return await task
        except Exception as exc:
            logger.debug("Bilibili %s task failed: %s", label, type(exc).__name__)
    return default


def _sample_positions(total, count):
    if count == total:
        return range(total)
    step = (total - 1) / max(1, count - 1)
    return dict.fromkeys(round(i * step) for i in range(count))


def _is_blank_tile(tile: Image.Image) -> bool:
    """Detect solid black or empty trailing tiles in Bilibili videoshot sprite sheets."""
    stat = ImageStat.Stat(tile.convert("L"))
    return stat.mean[0] < 4.0 and stat.stddev[0] < 3.0


def _crop_tile(
    sprite_rgb: Image.Image,
    row: int,
    col: int,
    tile_w: int,
    tile_h: int,
) -> Image.Image:
    x0, y0 = col * tile_w, row * tile_h
    return sprite_rgb.crop((x0, y0, x0 + tile_w, y0 + tile_h))


def _find_last_non_blank_in_sheet(
    sprite_rgb: Image.Image,
    sheet_slots: list[tuple[int, int, int, int, int, int | None]],
    upper_pos: int,
) -> int:
    """Binary search the last non-blank tile position within a single sprite sheet."""
    lo, hi = 0, upper_pos
    best = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        _, row, col, tile_w, tile_h, _ = sheet_slots[mid]
        tile = _crop_tile(sprite_rgb, row, col, tile_w, tile_h)
        if _is_blank_tile(tile):
            hi = mid - 1
        else:
            best = mid
            lo = mid + 1
    return best


def compose_videoshot_sheets(
    sheet_bytes_list: list[bytes],
    img_x_len: int,
    img_y_len: int,
    img_x_size: int,
    img_y_size: int,
    timestamps: list[int],
    item_id: str,
    media_root: Path,
    max_sheets: int = 3,
) -> tuple[list[ImageAttachment], list[dict[str, Any]]]:
    """Slice evenly-spaced sharp keyframes from Bilibili videoshot sprites and stitch into crisp contact sheets."""
    if not sheet_bytes_list or max_sheets <= 0 or img_x_len <= 0 or img_y_len <= 0:
        return [], []

    per_sheet_cap = img_x_len * img_y_len
    # Pass 1: header-only metadata inspection (zero pixel decoding) to build lightweight slot map
    # Tuple: (sheet_idx, row, col, tile_w, tile_h, timestamp)
    slots: list[tuple[int, int, int, int, int, int | None]] = []
    sheet_slot_ranges: dict[int, tuple[int, int]] = {}

    for sheet_idx, raw in enumerate(sheet_bytes_list):
        try:
            with Image.open(io.BytesIO(raw)) as sprite:
                sw, sh = sprite.size
        except Exception as exc:
            logger.debug("Failed to inspect videoshot sprite %d header: %s", sheet_idx, exc)
            continue

        tile_w = img_x_size if img_x_size > 0 and img_x_size * img_x_len <= sw + 4 else sw // img_x_len
        tile_h = img_y_size if img_y_size > 0 and img_y_size * img_y_len <= sh + 4 else sh // img_y_len
        if tile_w < 60 or tile_h < 40:
            continue

        start_pos = len(slots)
        reached_ts_end = False
        for row in range(img_y_len):
            for col in range(img_x_len):
                global_idx = sheet_idx * per_sheet_cap + row * img_x_len + col
                if timestamps and global_idx >= len(timestamps):
                    reached_ts_end = True
                    break
                x0, y0 = col * tile_w, row * tile_h
                if x0 + tile_w > sw or y0 + tile_h > sh:
                    continue
                ts = timestamps[global_idx] if timestamps and global_idx < len(timestamps) else None
                slots.append((sheet_idx, row, col, tile_w, tile_h, ts))
            if reached_ts_end:
                break
        if len(slots) > start_pos:
            sheet_slot_ranges[sheet_idx] = (start_pos, len(slots))

    if not slots:
        return [], []

    # Use 2x2 grid for HD 480x270 tiles (960x540 final), 3x2 for smaller tiles
    sample_w, sample_h = slots[0][3], slots[0][4]
    cols = 2 if sample_w >= 300 else 3
    rows = 2
    per_grid = cols * rows
    target_grids = min(max_sheets, max(1, (len(slots) + per_grid - 1) // per_grid))
    target_frames = min(len(slots), target_grids * per_grid)

    # Pass 2: sample ONLY the 12-18 target indices BEFORE cropping / grayscale / ImageStat
    by_sheet: dict[int, list[int]] = {}
    for pos in _sample_positions(len(slots), target_frames):
        s_idx = slots[pos][0]
        by_sheet.setdefault(s_idx, []).append(pos)

    picked_map: dict[int, tuple[Image.Image, int | None]] = {}
    effective_max_pos = len(slots) - 1
    had_blank = False

    for sheet_idx, positions in by_sheet.items():
        try:
            with Image.open(io.BytesIO(sheet_bytes_list[sheet_idx])) as sprite:
                sprite_rgb = sprite.convert("RGB")
                first_blank_local: int | None = None
                s_start, s_end = sheet_slot_ranges[sheet_idx]
                for pos in positions:
                    _, row, col, tile_w, tile_h, ts = slots[pos]
                    tile = _crop_tile(sprite_rgb, row, col, tile_w, tile_h)
                    if _is_blank_tile(tile):
                        had_blank = True
                        local_pos = pos - s_start
                        if first_blank_local is None or local_pos < first_blank_local:
                            first_blank_local = local_pos
                        continue
                    picked_map[pos] = (tile, ts)

                # If trailing blank tiles were encountered in the last sheet, binary-search last valid slot
                if first_blank_local is not None and s_end == len(slots):
                    last_local = _find_last_non_blank_in_sheet(
                        sprite_rgb,
                        slots[s_start:s_end],
                        max(0, first_blank_local - 1),
                    )
                    effective_max_pos = (s_start + last_local) if last_local >= 0 else max(-1, s_start - 1)
        except Exception as exc:
            logger.debug("Failed to slice videoshot sprite %d: %s", sheet_idx, exc)

    # If blank trailing slots reduced our count, top up evenly from remaining valid range
    if had_blank and len(picked_map) < target_frames and effective_max_pos >= 0:
        valid_total = effective_max_pos + 1
        desired_total = min(target_frames, valid_total)
        if len(picked_map) < desired_total:
            extra_by_sheet: dict[int, list[int]] = {}
            for pos in _sample_positions(valid_total, desired_total):
                if pos not in picked_map:
                    extra_by_sheet.setdefault(slots[pos][0], []).append(pos)
            for sheet_idx, positions in extra_by_sheet.items():
                try:
                    with Image.open(io.BytesIO(sheet_bytes_list[sheet_idx])) as sprite:
                        sprite_rgb = sprite.convert("RGB")
                        for pos in positions:
                            _, row, col, tile_w, tile_h, ts = slots[pos]
                            tile = _crop_tile(sprite_rgb, row, col, tile_w, tile_h)
                            if not _is_blank_tile(tile):
                                picked_map[pos] = (tile, ts)
                except Exception as exc:
                    logger.debug("Failed to refill videoshot sprite %d: %s", sheet_idx, exc)

    if not picked_map:
        return [], []

    picked = [picked_map[pos] for pos in sorted(picked_map.keys())[:target_frames]]
    sample_w, sample_h = picked[0][0].size

    now = datetime.now(timezone.utc)
    subdir = f"{now.year:04d}/{now.month:02d}"
    attachments: list[ImageAttachment] = []
    gallery: list[dict[str, Any]] = []

    for g_idx in range(0, len(picked), per_grid):
        chunk = picked[g_idx : g_idx + per_grid]
        if not chunk:
            break
        actual_rows = (len(chunk) + cols - 1) // cols
        canvas = Image.new("RGB", (cols * sample_w, actual_rows * sample_h), (18, 20, 26))
        for idx_in_chunk, (tile, _) in enumerate(chunk):
            r = idx_in_chunk // cols
            c = idx_in_chunk % cols
            if tile.size != (sample_w, sample_h):
                tile = tile.resize((sample_w, sample_h), Image.Resampling.LANCZOS)
            canvas.paste(tile, (c * sample_w, r * sample_h))

        # Keep long edge <= 1280px for token efficiency while preserving crisp text readability
        canvas.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        canvas.save(buf, format="WEBP", quality=82, method=2)
        webp_bytes = buf.getvalue()
        w, h = canvas.size

        sheet_num = len(attachments) + 1
        rel_path = f"{subdir}/{item_id}_shot{sheet_num}.webp"
        out_file = media_root / rel_path
        out_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = out_file.with_name(out_file.name + ".tmp")
        tmp_file.write_bytes(webp_bytes)
        os.replace(tmp_file, out_file)

        ts_vals = [ts for _, ts in chunk if ts is not None]
        if ts_vals:
            caption = f"视频关键画面 {sheet_num}（{format_timestamp(min(ts_vals))} ~ {format_timestamp(max(ts_vals))}）"
        else:
            caption = f"视频关键画面 {sheet_num}"

        rel_posix = rel_path.replace("\\", "/")
        attachments.append(
            ImageAttachment(
                base64_data=base64.b64encode(webp_bytes).decode("ascii"),
                mime="image/webp",
                caption=caption,
                rel_path=rel_posix,
            )
        )
        gallery.append({"path": rel_posix, "caption": caption, "width": w, "height": h})

    return attachments, gallery


class BilibiliParser(BaseParser):
    """Full-featured Bilibili parser: anti-412 buvid3, multi-part, dual subtitles,
    official AI conclusion/outline, videoshot keyframes, pinned/hot comments, tags & optional ASR."""

    source_type = SourceType.BILIBILI

    def __init__(self) -> None:
        # Per-instance TTL caches keyed by cookie hash (isolated across user cookie updates & unit tests)
        self._buvid_cache: dict[str, tuple[float, dict[str, str]]] = {}
        self._wbi_cache: dict[str, tuple[float, tuple[str, str]]] = {}

    @staticmethod
    def _put_bounded(cache: dict[str, tuple[float, Any]], key: str, expires_at: float, value: Any) -> None:
        if len(cache) >= _CACHE_MAX_ENTRIES and key not in cache:
            now = time.monotonic()
            expired = [k for k, (exp, _) in cache.items() if now >= exp]
            for k in expired:
                cache.pop(k, None)
            if len(cache) >= _CACHE_MAX_ENTRIES:
                cache.pop(next(iter(cache)), None)
        cache[key] = (expires_at, value)

    @staticmethod
    def _build_bili_headers(cookies_dict: dict[str, str]) -> dict[str, str]:
        headers = dict(_DEFAULT_HEADERS)
        cookie_pairs = [f"{k}={v}" for k, v in cookies_dict.items() if k and v]
        if cookie_pairs:
            headers["Cookie"] = "; ".join(cookie_pairs)
        return headers

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.BILIBILI
        return host_matches_domain(url or "", "b23.tv", "bilibili.com")

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        url = (data.raw_url or "").strip()
        raw_cookie_str = (ctx.cookies.get("bilibili_sessdata") or "").strip()
        cookies_dict = _sanitize_bili_cookies(parse_bilibili_cookie_input(raw_cookie_str))
        cookie_hash = hashlib.sha256(raw_cookie_str.encode("utf-8")).hexdigest()[:16] if raw_cookie_str else "anon"
        client = get_shared_http_client()

        # 1. Bootstrap buvid3/buvid4 (24h cached) + resolve BV ID concurrently when short link needs HTTP redirect
        _, (bvid, final_url) = await asyncio.gather(
            self._ensure_buvid(client, cookies_dict, cookie_hash),
            self._resolve_bvid(client, url, data.raw_text),
        )
        if not bvid:
            return ParsedContent(
                source_type=self.source_type,
                title="B站链接解析失败",
                content=data.raw_text or url or "未能从链接中提取 BV 号",
                meta={"raw_url": url},
                degraded_reason="bilibili_invalid_url",
            )

        bili_headers = self._build_bili_headers(cookies_dict)
        page_num = extract_page_number(final_url or url)
        view, wbi_keys = await asyncio.gather(
            self._fetch_view(client, bvid, bili_headers=bili_headers),
            self._fetch_wbi_keys(client, bili_headers=bili_headers, cookie_hash=cookie_hash),
        )
        if not view:
            return ParsedContent(
                source_type=self.source_type,
                title=f"B站视频 {bvid}",
                content=data.raw_text or url,
                meta={"bvid": bvid, "raw_url": url},
                degraded_reason="bilibili_view_failed",
            )

        title = view.get("title", f"B站视频 {bvid}")
        desc = (view.get("desc") or "").strip()
        owner_info = view.get("owner") or {}
        owner = owner_info.get("name", "")
        up_mid = owner_info.get("mid")
        aid = view.get("aid")
        cover_url = view.get("pic", "")

        # Select specific multi-part video page when ?p=N is specified
        pages = view.get("pages") or []
        cid = view.get("cid")
        duration = int(view.get("duration") or 0)
        part_title = ""
        effective_page = page_num
        if isinstance(pages, list) and pages and page_num > len(pages):
            effective_page = 1
        if isinstance(pages, list) and len(pages) >= effective_page >= 1:
            selected_page = pages[effective_page - 1]
            if isinstance(selected_page, dict) and selected_page.get("cid"):
                cid = selected_page["cid"]
                if selected_page.get("duration"):
                    duration = int(selected_page["duration"])
                if len(pages) > 1:
                    part_title = str(selected_page.get("part") or "").strip()

        # Fetch independently so a failed optional endpoint cannot discard other metadata.
        subtitles = self._fetch_subtitles(
            client, bvid, cid, wbi_keys=wbi_keys, aid=aid, duration=duration, bili_headers=bili_headers,
        ) if cid else None
        conclusion = self._fetch_ai_conclusion(
            client, bvid, cid, up_mid, wbi_keys, bili_headers=bili_headers,
        ) if cid and wbi_keys else None
        comments = self._fetch_comments(
            client, aid, wbi_keys=wbi_keys, limit=10, bili_headers=bili_headers,
        ) if aid else None
        shots = self._fetch_videoshot_keyframes(
            client, bvid=bvid, cid=cid, item_id=data.item_id, media_root=ctx.media_root,
            max_sheets=min(ctx.max_article_images, 3), bili_headers=bili_headers,
        ) if cid and ctx.max_article_images > 0 else None
        subtitle_text, official, replies, video_tags, thumb_rel, frames = await asyncio.gather(
            _optional("subtitles", subtitles, ""),
            _optional("AI conclusion", conclusion, ("", "", "")),
            _optional("comments", comments, ("", [])),
            _optional("tags", self._fetch_tags(client, bvid, bili_headers=bili_headers), []),
            _optional("cover", self._save_cover_thumb(client, cover_url, data.item_id, ctx.media_root), None),
            _optional("videoshot", shots, ([], [])),
        )
        pinned_comment, hot_comments = replies
        keyframe_attachments, keyframe_gallery = frames
        official_summary, official_outline, conclusion_transcript = official
        subtitle_source = "bilibili_subtitle" if subtitle_text else ""
        if not subtitle_text and conclusion_transcript and is_meaningful_transcript_text(conclusion_transcript):
            subtitle_text = conclusion_transcript
            subtitle_source = "bilibili_ai_conclusion"

        # 3. Tier 3: Optional ASR Audio Transcription Fallback only when both subtitle & AI conclusion transcript are empty
        if not subtitle_text and cid and ctx.asr_config and (ctx.asr_config.get("api_key") or "").strip():
            if duration <= MAX_ASR_DURATION_SEC:
                asr_text = await self._transcribe_audio_fallback(
                    client, bvid, cid, wbi_keys, ctx.asr_config, bili_headers=bili_headers
                )
                if asr_text and is_meaningful_transcript_text(asr_text):
                    subtitle_text = asr_text
                    subtitle_source = "asr_audio"

        # Build rich structured prompt context for LLM
        display_title = f"{title}（P{effective_page}: {part_title}）" if part_title else title
        has_transcript_or_outline = bool(subtitle_text or official_outline or official_summary)
        degraded_reason: str | None = None if has_transcript_or_outline else "bilibili_no_subtitle"

        sections = [
            f"视频标题：{display_title}",
            f"UP主：{owner} | 时长：{format_timestamp(duration)} | BV号：{bvid}"
            + (f" | 分P：P{effective_page}/{len(pages)}" if len(pages) > 1 else ""),
        ]
        if effective_page != page_num:
            degraded_reason = degraded_reason or f"bilibili_page_out_of_range_p{page_num}"
            sections.append(f"【说明】请求的 P{page_num} 超出总分P数（{len(pages)}），已回退至 P1。")
        if video_tags:
            sections.append(f"视频官方标签：{' / '.join(video_tags[:10])}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if desc:
            sections.append(f"视频简介：\n{desc[:1500]}")
        if official_summary or official_outline:
            ai_parts = []
            if official_summary:
                ai_parts.append(f"官方摘要：{official_summary}")
            if official_outline:
                ai_parts.append(f"官方章节大纲：\n{official_outline}")
            sections.append("B站官方 AI 视频大纲：\n" + "\n".join(ai_parts))

        if subtitle_text:
            label_map = {
                "bilibili_subtitle": "带时间戳字幕内容",
                "bilibili_ai_conclusion": "B站官方语音转写字幕",
                "asr_audio": "音频 ASR 语音转写逐字稿",
            }
            sections.append(f"{label_map.get(subtitle_source, '视频字幕')}：\n{subtitle_text[:18000]}")
        elif not has_transcript_or_outline:
            sections.append(
                "【说明】未获取到视频字幕与 B站官方大纲（如已附带视频关键帧画面，请结合画面、标题、简介与热评客观总结；"
                "也可在设置页配置可选的语音转文字 ASR 接口以支持纯口播视频）。"
            )

        if keyframe_attachments:
            sections.append(
                f"【视频关键画面说明】已附带 {len(keyframe_attachments)} 张按时间轴均匀采样的视频关键帧拼图，"
                "请结合画面中展示的 PPT、代码、网页界面、游戏配装或数据图表与字幕内容一并提炼。"
            )

        if pinned_comment:
            sections.append(f"UP主置顶评论（常含工具链接/提示词/勘误）：\n{pinned_comment}")
        if hot_comments:
            formatted_comments = "\n".join(f"- {c}" for c in hot_comments)
            sections.append(f"评论区前 {len(hot_comments)} 条高赞热评：\n{formatted_comments}")

        return ParsedContent(
            source_type=self.source_type,
            title=display_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            images=keyframe_attachments,
            meta={
                "bvid": bvid,
                "aid": aid,
                "cid": cid,
                "page": effective_page,
                "requested_page": page_num,
                "author": owner,
                "duration": duration,
                "cover_url": cover_url,
                "video_tags": video_tags[:10],
                "has_subtitle": bool(subtitle_text),
                "subtitle_source": subtitle_source or None,
                "has_official_outline": bool(official_outline or official_summary),
                "has_pinned_comment": bool(pinned_comment),
                "hot_comments_count": len(hot_comments),
                "gallery": keyframe_gallery,
                "images_count": len(keyframe_gallery),
            },
            degraded_reason=degraded_reason,
        )

    async def _ensure_buvid(
        self,
        client: httpx.AsyncClient,
        cookies_dict: dict[str, str],
        cookie_hash: str = "anon",
    ) -> None:
        if cookies_dict.get("buvid3"):
            return
        cached = self._buvid_cache.get(cookie_hash)
        if cached is not None and time.monotonic() < cached[0]:
            cookies_dict.update(cached[1])
            return
        try:
            headers = self._build_bili_headers(cookies_dict)
            payload = await _api_json(client, "frontend/finger/spi", headers, timeout=15.0)
            data = payload.get("data") or {}
            buvid_vals = {}
            for key, name in (("b_3", "buvid3"), ("b_4", "buvid4")):
                if data.get(key) and (value := sanitize_header_value(str(data[key]))):
                    buvid_vals[name] = value
            if buvid_vals:
                self._put_bounded(self._buvid_cache, cookie_hash, time.monotonic() + _BUVID_CACHE_TTL_SEC,
                                  buvid_vals)
                cookies_dict.update(buvid_vals)
        except Exception as exc:
            logger.debug("Bilibili spi buvid bootstrap skipped: %s", exc)

    async def _resolve_bvid(
        self, client: httpx.AsyncClient, url: str, raw_text: str | None
    ) -> tuple[str | None, str]:
        for candidate in (url, raw_text or ""):
            match = _BVID_RE.search(candidate)
            if match:
                return match.group(1), url

        if not url:
            return None, ""

        try:
            resp = await safe_http_get(
                client,
                url,
                max_bytes=2 * 1024 * 1024,
                headers=_DEFAULT_HEADERS,
                timeout=15.0,
            )
            final_url = str(resp.url)
            match = _BVID_RE.search(final_url)
            if match:
                return match.group(1), final_url
            match_body = _BVID_RE.search(resp.text[:5000])
            if match_body:
                return match_body.group(1), final_url
        except Exception as exc:
            logger.warning("Failed to resolve b23 short link %s: %s", url, exc)
        return None, url

    async def _fetch_view(
        self,
        client: httpx.AsyncClient,
        bvid: str,
        bili_headers: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        try:
            payload = await _api_json(client, "web-interface/view", bili_headers, {"bvid": bvid})
            if payload and payload.get("code") == 0:
                return payload.get("data")
        except Exception as exc:
            logger.warning("Bilibili view API error for %s: %s", bvid, exc)
        return None

    async def _fetch_wbi_keys(
        self,
        client: httpx.AsyncClient,
        bili_headers: dict[str, str] | None = None,
        cookie_hash: str = "anon",
    ) -> tuple[str, str] | None:
        cached = self._wbi_cache.get(cookie_hash)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
        try:
            payload = await _api_json(client, "web-interface/nav", bili_headers, timeout=15.0)
            data = (payload or {}).get("data") or {}
            wbi_img = data.get("wbi_img") or {}
            img_url = wbi_img.get("img_url", "")
            sub_url = wbi_img.get("sub_url", "")
            if img_url and sub_url:
                img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
                sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
                keys = (img_key, sub_key)
                self._put_bounded(self._wbi_cache, cookie_hash, time.monotonic() + _WBI_CACHE_TTL_SEC, keys)
                return keys
        except Exception as exc:
            logger.debug("Bilibili WBI nav fetch failed: %s", exc)
        return None

    async def _fetch_subtitles(
        self,
        client: httpx.AsyncClient,
        bvid: str,
        cid: int,
        wbi_keys: tuple[str, str] | None = None,
        aid: int | None = None,
        duration: int = 0,
        bili_headers: dict[str, str] | None = None,
    ) -> str:
        # Try both endpoints: player/v2 avoids cloud IP 412 while player/wbi/v2 covers WBI-only cases.
        # Every candidate track is verified against Bilibili's honeypot poisoned subtitle URLs & duration.
        req_headers = _video_headers(bvid, bili_headers)
        attempts = [("player/v2", {"bvid": bvid, "cid": str(cid)})]
        if wbi_keys:
            attempts.append(("player/wbi/v2", sign_wbi_params({"bvid": bvid, "cid": cid}, *wbi_keys)))
        seen_urls: set[str] = set()
        for endpoint, params in attempts:
            try:
                payload = await _api_json(client, endpoint, req_headers, params)
                if not payload or payload.get("code") != 0:
                    continue
                found = ((payload.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
                if not isinstance(found, list) or not found:
                    continue

                # Prioritize Chinese non-AI CC subtitles, then Chinese AI subtitles, then other languages
                def _sub_priority(s: dict[str, Any]) -> tuple[int, int]:
                    lan = str(s.get("lan", "")).lower()
                    is_zh = 0 if "zh" in lan else 1
                    is_ai = 1 if lan.startswith("ai-") or int(s.get("type") or 0) == 1 else 0
                    return (is_zh, is_ai)

                candidates = sorted([s for s in found if isinstance(s, dict)], key=_sub_priority)
                for cand in candidates:
                    sub_url = str(cand.get("subtitle_url") or "").strip()
                    if not sub_url:
                        continue
                    if sub_url.startswith("//"):
                        sub_url = "https:" + sub_url
                    if sub_url in seen_urls:
                        continue
                    seen_urls.add(sub_url)

                    # Lock 1: Reject Bilibili anti-scraper honeypot ai_subtitle URLs whose aid+cid mismatch
                    if not is_valid_bilibili_subtitle_url(sub_url, aid=aid, cid=cid):
                        logger.warning(
                            "Rejected poisoned Bilibili subtitle URL for %s (aid=%s, cid=%s): %s",
                            bvid,
                            aid,
                            cid,
                            sub_url.split("?")[0],
                        )
                        continue

                    try:
                        sub_resp = await safe_http_get(
                            client,
                            sub_url,
                            max_bytes=MAX_BILI_FETCH_BYTES,
                            headers=_DEFAULT_HEADERS,
                            timeout=15.0,
                        )
                        sub_json = (
                            json.loads(sub_resp.text)
                            if sub_resp.status_code == 200 and sub_resp.content
                            else {}
                        )
                        body = (sub_json or {}).get("body") or []
                        # Lock 2 & 3: Duration sanity + reject pure music/noise subtitles
                        ok, reason = validate_subtitle_body(body, duration_sec=duration)
                        if not ok:
                            logger.warning(
                                "Rejected invalid Bilibili subtitle for %s (%s)",
                                bvid,
                                reason,
                            )
                            continue
                        merged = merge_subtitle_segments(body, window_sec=25)
                        if merged:
                            return merged
                    except Exception as exc:
                        logger.warning("Bilibili subtitle JSON fetch failed for %s: %s", bvid, exc)
            except Exception as exc:
                logger.debug("Bilibili subtitle endpoint %s failed for %s: %s", endpoint, bvid, exc)

        return ""

    async def _fetch_ai_conclusion(
        self,
        client: httpx.AsyncClient,
        bvid: str,
        cid: int,
        up_mid: Any,
        wbi_keys: tuple[str, str],
        bili_headers: dict[str, str] | None = None,
    ) -> tuple[str, str, str]:
        try:
            raw_params: dict[str, Any] = {"bvid": bvid, "cid": cid}
            if up_mid:
                raw_params["up_mid"] = up_mid
            params = sign_wbi_params(raw_params, wbi_keys[0], wbi_keys[1])
            payload = await _api_json(client, "web-interface/view/conclusion/get", bili_headers, params)
            if not payload or payload.get("code") != 0:
                return "", "", ""
            model_result = (payload.get("data") or {}).get("model_result") or {}
            return parse_conclusion_result(model_result)
        except Exception as exc:
            logger.debug("Bilibili AI conclusion fetch skipped for %s: %s", bvid, exc)
            return "", "", ""

    async def _fetch_comments(
        self,
        client: httpx.AsyncClient,
        aid: int,
        wbi_keys: tuple[str, str] | None = None,
        limit: int = 10,
        bili_headers: dict[str, str] | None = None,
    ) -> tuple[str, list[str]]:
        base = {"type": 1, "oid": aid, "mode": 3, "ps": limit}
        attempts: list[tuple[str, dict[str, Any]]] = []
        if wbi_keys:
            attempts.append(("v2/reply/wbi/main", sign_wbi_params(base, *wbi_keys)))
        attempts.append(("v2/reply/main", base))
        data = None
        for endpoint, params in attempts:
            try:
                payload = await _api_json(client, endpoint, bili_headers, params)
                if payload and payload.get("code") == 0:
                    data = payload.get("data") or {}
                    break
            except Exception as exc:
                logger.debug("Bilibili reply endpoint %s skipped: %s", endpoint, exc)

        if not data:
            return "", []

        # Extract UP pinned comment separately (often holds GitHub/tool links, prompts & errata)
        pinned_text = ""
        top_upper = (data.get("top") or {}).get("upper")
        if not isinstance(top_upper, dict):
            top_list = data.get("top_replies") or []
            if isinstance(top_list, list) and top_list and isinstance(top_list[0], dict):
                top_upper = top_list[0]
        if isinstance(top_upper, dict):
            pmsg = ((top_upper.get("content") or {}).get("message") or "").strip()
            if pmsg:
                pinned_text = re.sub(r"\s+", " ", pmsg)[:600]
                sub_parts: list[str] = []
                for sub in (top_upper.get("replies") or [])[:2]:
                    smsg = ((sub.get("content") or {}).get("message") or "").strip()
                    if smsg:
                        sub_parts.append(re.sub(r"\s+", " ", smsg)[:180])
                if sub_parts:
                    pinned_text += "\n  └ 置顶追评：" + " | ".join(sub_parts)

        results: list[str] = []
        for r in (data.get("replies") or [])[:limit]:
            if not isinstance(r, dict):
                continue
            msg = ((r.get("content") or {}).get("message") or "").strip()
            likes = r.get("like", 0)
            if not msg:
                continue
            clean_msg = re.sub(r"\s+", " ", msg)[:260]
            line = f"[👍{likes}] {clean_msg}"
            # Include top 1 high-signal sub-reply if present
            subs = r.get("replies") or []
            if subs and isinstance(subs[0], dict):
                smsg = ((subs[0].get("content") or {}).get("message") or "").strip()
                if smsg and len(smsg) >= 8:
                    clean_sub = re.sub(r"\s+", " ", smsg)[:120]
                    line += f"（热回：{clean_sub}）"
            results.append(line)

        return pinned_text, results

    async def _fetch_tags(
        self,
        client: httpx.AsyncClient,
        bvid: str,
        bili_headers: dict[str, str] | None = None,
    ) -> list[str]:
        try:
            payload = await _api_json(client, "tag/archive/tags", bili_headers, {"bvid": bvid}, timeout=15.0)
            if payload.get("code") == 0 and isinstance(payload.get("data"), list):
                return [name for tag in payload["data"] if isinstance(tag, dict)
                        and (name := str(tag.get("tag_name") or "").strip())]
        except Exception as exc:
            logger.debug("Bilibili tags fetch skipped for %s: %s", bvid, exc)
        return []

    @staticmethod
    def _save_cover_thumb_sync(raw_bytes: bytes, item_id: str, media_root: Path) -> str:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            img = normalize_pil_mode(img)
            img.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="WEBP", quality=80, method=1)
            thumb_bytes = buf.getvalue()
        now = datetime.now(timezone.utc)
        rel_thumb = f"{now.year:04d}/{now.month:02d}/{item_id}_thumb.webp"
        out_file = media_root / rel_thumb
        out_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = out_file.with_name(out_file.name + ".tmp")
        tmp_file.write_bytes(thumb_bytes)
        os.replace(tmp_file, out_file)
        return rel_thumb.replace("\\", "/")

    async def _save_cover_thumb(
        self,
        client: httpx.AsyncClient,
        cover_url: str,
        item_id: str,
        media_root: Path,
    ) -> str | None:
        url = (cover_url or "").strip()
        if not url:
            return None
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("http://"):
            url = "https://" + url[len("http://") :]
        try:
            raw = await _download_image(client, url)
            if raw:
                return await asyncio.to_thread(self._save_cover_thumb_sync, raw, item_id, media_root)
        except Exception as exc:
            logger.debug("Bilibili cover thumbnail skipped: %s", type(exc).__name__)
        return None

    async def _fetch_videoshot_keyframes(
        self,
        client: httpx.AsyncClient,
        bvid: str,
        cid: int,
        item_id: str,
        media_root: Path,
        max_sheets: int = 3,
        bili_headers: dict[str, str] | None = None,
    ) -> tuple[list[ImageAttachment], list[dict[str, Any]]]:
        try:
            payload = await _api_json(client, "player/videoshot", bili_headers,
                                      {"bvid": bvid, "cid": cid, "index": 1})
            if not payload or payload.get("code") != 0:
                return [], []
            vdata = payload.get("data") or {}
            raw_urls = vdata.get("image") or []
            if not isinstance(raw_urls, list) or not raw_urls:
                return [], []

            img_x_len = int(vdata.get("img_x_len") or 10)
            img_y_len = int(vdata.get("img_y_len") or 10)
            img_x_size = int(vdata.get("img_x_size") or 160)
            img_y_size = int(vdata.get("img_y_size") or 90)
            raw_index = vdata.get("index") or []
            timestamps = [int(x) for x in raw_index if isinstance(x, (int, float))]

            if len(raw_urls) <= 3:
                chosen_urls = raw_urls
            else:
                idxs = [0, len(raw_urls) // 2, len(raw_urls) - 1]
                chosen_urls = [raw_urls[i] for i in idxs]
                timestamps = []  # Non-contiguous sprites -> omit exact index mapping

            urls = [str(u) for u in chosen_urls]
            downloaded = await asyncio.gather(*(
                _download_image(client, "https:" + url if url.startswith("//") else url) for url in urls))
            sheet_bytes = [sheet for sheet in downloaded if sheet]
            if not sheet_bytes:
                return [], []
            if len(sheet_bytes) != len(downloaded):
                # Avoid shifting timestamps onto later sprite frames when an earlier sprite failed
                timestamps = []

            return await asyncio.to_thread(
                compose_videoshot_sheets,
                sheet_bytes,
                img_x_len,
                img_y_len,
                img_x_size,
                img_y_size,
                timestamps,
                item_id,
                media_root,
                max_sheets,
            )
        except Exception as exc:
            logger.debug("Bilibili videoshot keyframes skipped for %s: %s", bvid, exc)
            return [], []

    async def _transcribe_audio_fallback(
        self,
        client: httpx.AsyncClient,
        bvid: str,
        cid: int,
        wbi_keys: tuple[str, str] | None,
        asr_config: dict[str, str],
        bili_headers: dict[str, str] | None = None,
    ) -> str:
        """Download lowest-bitrate DASH audio stream and call shared OpenAI-compatible ASR."""
        api_key = (asr_config.get("api_key") or "").strip()
        base_url = (asr_config.get("base_url") or "").strip().rstrip("/")
        model = (asr_config.get("model") or "whisper-1").strip()
        if not api_key or not base_url:
            return ""

        try:
            base_params: dict[str, Any] = {"bvid": bvid, "cid": cid, "fnval": 16}
            play_attempts: list[tuple[str, dict[str, Any]]] = []
            if wbi_keys:
                play_attempts.append(("player/wbi/playurl", sign_wbi_params(base_params, *wbi_keys)))
            play_attempts.append(("player/playurl", base_params))
            play_headers = _video_headers(bvid, bili_headers)
            audios: list[dict[str, Any]] = []
            for ep, ep_params in play_attempts:
                payload = await _api_json(client, ep, play_headers, ep_params)
                cand_audios = (((payload or {}).get("data") or {}).get("dash") or {}).get("audio") or []
                if isinstance(cand_audios, list) and cand_audios:
                    audios = cand_audios
                    break
            if not audios:
                return ""

            # Pick lowest-bandwidth audio track to keep download tiny & fast
            audio = min(audios, key=lambda a: int(a.get("bandwidth") or 9999999))
            audio_url = str(audio.get("baseUrl") or audio.get("base_url") or "").strip()
            if not audio_url:
                return ""

            audio_url = await validate_public_url(audio_url)
            audio_bytes = bytearray()
            async with client.stream(
                "GET",
                audio_url,
                headers=_DEFAULT_HEADERS,
                follow_redirects=False,
                timeout=60.0,
            ) as stream_resp:
                if stream_resp.status_code != 200:
                    return ""
                async for chunk in stream_resp.aiter_bytes(chunk_size=65536):
                    audio_bytes.extend(chunk)
                    if len(audio_bytes) > MAX_ASR_AUDIO_BYTES:
                        logger.info(
                            "Bilibili audio exceeded %d bytes cap for %s; skipping ASR",
                            MAX_ASR_AUDIO_BYTES,
                            bvid,
                        )
                        return ""

            if not audio_bytes:
                return ""

            audio_payload = bytes(audio_bytes)
            audio_bytes.clear()
            transcript, _ = await transcribe_audio_bytes(
                audio_payload,
                filename=f"{bvid}.m4a",
                content_type="audio/mp4",
                asr_config={**asr_config, "model": model},
                include_timestamps=True,
            )
            return transcript
        except Exception as exc:
            logger.warning("Bilibili ASR fallback failed for %s: %s", bvid, exc)
            return ""
