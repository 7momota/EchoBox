from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    ResponseTooLargeError,
    UnsafeUrlError,
    host_matches_domain,
    safe_http_get,
    sanitize_header_value,
)
from app.models.domain import ImageAttachment, ParsedContent, SourceType
from app.parsers.asr_utils import transcribe_audio_bytes
from app.parsers.base import BaseParser, ParseInput, ParserContext
from app.parsers.bilibili_parser import (
    MAX_ASR_AUDIO_BYTES,
    compose_videoshot_sheets,
    format_timestamp,
    is_meaningful_transcript_text,
)
from app.parsers.media_utils import (
    ArticleImageCandidate,
    download_and_store_article_images,
    normalize_image_url,
)
from app.parsers.snapshot_utils import save_offline_snapshot

logger = logging.getLogger(__name__)

_DOUYIN_PATH_ID_RE = re.compile(
    r"/(?:share/)?(video|note|slides)/(\d{15,22})",
    re.IGNORECASE,
)
_DIGITS_ID_RE = re.compile(r"^\d{15,22}$")
_ROUTER_DATA_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", re.DOTALL)
_HASHTAG_RE = re.compile(r"#([^\s#@]{1,28})")
_URL_STRIP_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_SHARE_NOISE_PATTERNS = (
    re.compile(r"^\s*\d+(?:\.\d+)?\s+"),
    re.compile(r"\b\d{2}/\d{2}\s+[A-Za-z0-9@._-]+\s+[A-Za-z0-9]{2,5}:/\s*"),
    re.compile(r"\b[A-Za-z0-9]{2,5}:/\s*"),
    re.compile(r"复制打开抖音[，,、\s]*(?:看看)?"),
    re.compile(r"长按复制此条消息[，,、\s]*打开抖音搜索[，,、\s]*查看TA的更多作品[!！]?"),
    re.compile(r"复制此链接[，,、\s]*打开(?:Dou音|抖音)搜索[，,、\s]*(?:直接观看视频)?[!！]?"),
    re.compile(r"打开抖音[，,、\s]*直接观看视频[!！]?"),
)

_MAX_DOUYIN_HTML_BYTES = 6 * 1024 * 1024
_MAX_SPRITE_BYTES = 5 * 1024 * 1024
_MAX_DOUYIN_ASR_DURATION_SEC = 1200

_MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

_DESKTOP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://www.douyin.com/",
}


def extract_douyin_aweme_id(url: str | None) -> tuple[str | None, bool]:
    """Extract (aweme_id, is_note) from any Douyin / IESDouyin URL."""
    if not url:
        return None, False
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return None, False

    path = parsed.path or ""
    m = _DOUYIN_PATH_ID_RE.search(path)
    if m:
        kind = m.group(1).lower()
        return m.group(2), kind in ("note", "slides")

    qs = urllib.parse.parse_qs(parsed.query)
    for key in ("modal_id", "aweme_id", "item_ids"):
        vals = qs.get(key)
        if vals:
            cand = str(vals[0]).strip().split(",")[0].strip()
            if _DIGITS_ID_RE.fullmatch(cand):
                is_note = "/note" in path.lower() or "/slides" in path.lower()
                return cand, is_note
    return None, False


def extract_douyin_share_title_hint(raw_text: str | None) -> str:
    """Strip Douyin share-copy boilerplate to recover a clean title/caption fallback."""
    if not raw_text:
        return ""
    s = _URL_STRIP_RE.sub(" ", raw_text)
    for pat in _SHARE_NOISE_PATTERNS:
        s = pat.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -—|·:：")
    return s[:160]


def extract_douyin_router_data(html_text: str) -> dict[str, Any] | None:
    """Extract first item dict from iesdouyin/m.douyin `window._ROUTER_DATA` SSR payload if present."""
    if not html_text or "_ROUTER_DATA" not in html_text:
        return None
    m = _ROUTER_DATA_RE.search(html_text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    loader = obj.get("loaderData")
    if not isinstance(loader, dict):
        return None
    for val in loader.values():
        if not isinstance(val, dict):
            continue
        vr = val.get("videoInfoRes")
        if isinstance(vr, dict):
            items = vr.get("item_list")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return items[0]
        if isinstance(val.get("aweme_detail"), dict):
            return val["aweme_detail"]
    return None


def _pick_first_url(obj: Any) -> str:
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        urls = obj.get("url_list") or obj.get("download_url_list") or []
        if isinstance(urls, list):
            for u in urls:
                if isinstance(u, str) and u.strip().startswith(("http://", "https://", "//")):
                    return u.strip()
    return ""


def _safe_int(val: Any) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return 0


def parse_douyin_aweme_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """Normalize Douyin `aweme_detail` (video or image note/slides) into structured parser fields."""
    aweme_id = str(detail.get("aweme_id") or "").strip()
    aweme_type = _safe_int(detail.get("aweme_type"))
    raw_images = detail.get("images") if isinstance(detail.get("images"), list) else []
    is_note = aweme_type == 68 or bool(raw_images)

    desc = str(detail.get("desc") or "").strip()
    item_title = str(detail.get("item_title") or detail.get("preview_title") or "").strip()

    author_obj = detail.get("author") if isinstance(detail.get("author"), dict) else {}
    author = str(author_obj.get("nickname") or "").strip()

    # Hashtags from text_extra + inline #tags
    tags: list[str] = []
    for te in detail.get("text_extra") or []:
        if isinstance(te, dict):
            ht = str(te.get("hashtag_name") or "").strip()
            if ht and ht not in tags:
                tags.append(ht)
    for m in _HASHTAG_RE.finditer(desc):
        ht = m.group(1).strip()
        if ht and ht not in tags:
            tags.append(ht)

    # Clean title: prefer item_title, else strip #hashtags from first line of desc
    title = item_title
    if not title and desc:
        no_tags = _HASHTAG_RE.sub("", desc).strip()
        first_line = next((ln.strip() for ln in no_tags.splitlines() if ln.strip()), "")
        title = first_line[:52] if first_line else desc.splitlines()[0][:52]

    # Video metadata
    vid = detail.get("video") if isinstance(detail.get("video"), dict) else {}
    dur_ms = _safe_int(vid.get("duration") or detail.get("duration"))
    duration_sec = int(round(dur_ms / 1000.0)) if dur_ms > 1000 else (1 if dur_ms > 0 else 0)

    # Statistics
    st = detail.get("statistics") if isinstance(detail.get("statistics"), dict) else {}
    stats = {
        "digg_count": _safe_int(st.get("digg_count")),
        "collect_count": _safe_int(st.get("collect_count")),
        "comment_count": _safe_int(st.get("comment_count")),
        "share_count": _safe_int(st.get("share_count")),
    }

    # Chapters (some knowledge/tutorial videos include structured chapter_list)
    chapters: list[str] = []
    for ch in detail.get("chapter_list") or []:
        if not isinstance(ch, dict):
            continue
        ch_desc = str(ch.get("desc") or ch.get("detail") or ch.get("title") or "").strip()
        if not ch_desc:
            continue
        ts_raw = _safe_int(ch.get("timestamp"))
        ts_sec = ts_raw // 1000 if (ts_raw >= 1000 and (duration_sec <= 0 or ts_raw > duration_sec)) else ts_raw
        chapters.append(f"[{format_timestamp(ts_sec)}] {ch_desc}")

    # Optional SEO OCR text
    seo_info = detail.get("seo_info") if isinstance(detail.get("seo_info"), dict) else {}
    ocr_content = str(seo_info.get("ocr_content") or "").strip()

    # Slide images for 图文笔记
    slide_images: list[ArticleImageCandidate] = []
    for idx, img in enumerate(raw_images, start=1):
        if not isinstance(img, dict):
            continue
        u = _pick_first_url(img)
        norm = normalize_image_url(u, base_url="https://www.douyin.com/")
        if norm:
            slide_images.append(
                ArticleImageCandidate(
                    url=norm,
                    caption=f"图文第 {idx} 张",
                    width=_safe_int(img.get("width")),
                    height=_safe_int(img.get("height")),
                )
            )

    # Video cover & keyframe sprite sheet (`big_thumbs`)
    cover_url = normalize_image_url(
        _pick_first_url(vid.get("origin_cover")) or _pick_first_url(vid.get("cover")),
        base_url="https://www.douyin.com/",
    )

    big_thumbs: dict[str, Any] | None = None
    raw_bt = vid.get("big_thumbs")
    if isinstance(raw_bt, list) and raw_bt and isinstance(raw_bt[0], dict):
        bt0 = raw_bt[0]
        raw_urls = bt0.get("img_urls") if isinstance(bt0.get("img_urls"), list) else []
        if not raw_urls and bt0.get("img_url"):
            raw_urls = [bt0["img_url"]]
        sheet_urls = [
            normalize_image_url(str(u), base_url="https://www.douyin.com/")
            for u in raw_urls
            if str(u or "").strip()
        ]
        sheet_urls = [u for u in sheet_urls if u]
        if sheet_urls and _safe_int(bt0.get("img_x_len")) > 0 and _safe_int(bt0.get("img_y_len")) > 0:
            big_thumbs = {
                "urls": sheet_urls,
                "img_x_len": _safe_int(bt0.get("img_x_len")),
                "img_y_len": _safe_int(bt0.get("img_y_len")),
                "img_x_size": _safe_int(bt0.get("img_x_size")),
                "img_y_size": _safe_int(bt0.get("img_y_size")),
                "img_num": _safe_int(bt0.get("img_num")),
                "interval": max(1, _safe_int(bt0.get("interval") or 1)),
            }

    # Original creator audio track for ASR (skip unrelated trending BGM songs!)
    original_audio_urls: list[str] = []
    mus = detail.get("music") if isinstance(detail.get("music"), dict) else {}
    mus_title = str(mus.get("title") or "").strip()
    mus_author = str(mus.get("author") or "").strip()
    is_original_audio = (
        bool(mus.get("is_original_sound"))
        or bool(mus.get("is_original"))
        or (bool(author) and mus_author == author)
        or ("原声" in mus_title)
    )
    if is_original_audio and not is_note:
        pu = mus.get("play_url") if isinstance(mus.get("play_url"), dict) else {}
        for u in pu.get("url_list") or []:
            if isinstance(u, str) and u.strip().startswith(("http://", "https://")):
                original_audio_urls.append(u.strip())

    # Inline comments if embedded in detail
    inline_comments: list[str] = []
    for c in (detail.get("comment_list") or [])[:10]:
        if isinstance(c, dict):
            txt = re.sub(r"\s+", " ", str(c.get("text") or "").strip())
            if txt:
                likes = _safe_int(c.get("digg_count"))
                inline_comments.append(f"[👍{likes}] {txt[:240]}" if likes else txt[:240])

    return {
        "aweme_id": aweme_id,
        "is_note": is_note,
        "title": title,
        "desc": desc,
        "author": author,
        "tags": tags[:12],
        "duration_sec": duration_sec,
        "stats": stats,
        "chapters": chapters[:20],
        "ocr_content": ocr_content,
        "slide_images": slide_images,
        "cover_url": cover_url,
        "big_thumbs": big_thumbs,
        "original_audio_urls": original_audio_urls,
        "inline_comments": inline_comments,
    }


def _extract_html_title_sync(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "lxml")
    if soup.title and soup.title.string:
        return soup.title.string.replace(" - 抖音", "").strip()
    return ""


def _format_comments(raw_comments: list[dict[str, Any]], existing: list[str] | None = None) -> list[str]:
    out = list(existing or [])
    for c in raw_comments:
        if not isinstance(c, dict):
            continue
        txt = re.sub(r"\s+", " ", str(c.get("text") or "").strip())
        if not txt:
            continue
        likes = _safe_int(c.get("digg_count"))
        formatted = f"[👍{likes}] {txt[:240]}" if likes else txt[:240]
        if formatted not in out:
            out.append(formatted)
        if len(out) >= 10:
            break
    return out


class DouyinParser(BaseParser):
    """抖音视频与图文笔记解析器：支持口令短链解析、桌面接口拦截、关键帧拼图 Vision、原声 ASR 转写、多图笔记与离线快照。"""

    source_type = SourceType.DOUYIN

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.DOUYIN
        return host_matches_domain(url or "", "douyin.com", "iesdouyin.com")

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        raw_url = (data.raw_url or "").strip()
        extra = data.extra_meta or {}
        card_title = str(extra.get("card_title") or "").strip()
        share_hint = extract_douyin_share_title_hint(data.raw_text)
        cookie_header = sanitize_header_value(ctx.cookies.get("douyin_cookie") or "")
        if cookie_header.lower().startswith("cookie:"):
            cookie_header = cookie_header.split(":", 1)[1].strip()

        aweme_id, is_note_hint = extract_douyin_aweme_id(raw_url)
        final_url = raw_url
        aweme_detail: dict[str, Any] | None = None
        raw_comments: list[dict[str, Any]] = []
        page_title = ""
        hit_login_wall = False
        degraded_reason: str | None = None

        # Step 1: Resolve short links (v.douyin.com) and check fast HTTP SSR `_ROUTER_DATA`
        if raw_url and (not aweme_id or host_matches_domain(raw_url, "v.douyin.com", "iesdouyin.com")):
            try:
                resp = await safe_http_get(
                    get_shared_http_client(),
                    raw_url,
                    max_bytes=_MAX_DOUYIN_HTML_BYTES,
                    headers=_MOBILE_HEADERS,
                    drop_auth_on_cross_host=True,
                    timeout=15.0,
                )
                final_url = resp.url or raw_url
                resolved_id, resolved_note = extract_douyin_aweme_id(final_url)
                if resolved_id:
                    aweme_id = resolved_id
                    is_note_hint = is_note_hint or resolved_note
                if resp.status_code == 200 and resp.content:
                    aweme_detail = await asyncio.to_thread(extract_douyin_router_data, resp.text)
            except UnsafeUrlError:
                degraded_reason = "web_unsafe_url"
            except ResponseTooLargeError:
                degraded_reason = "web_response_too_large"
            except Exception as exc:
                logger.warning("Douyin short-link HTTP resolve failed for %s: %s", raw_url, exc)

        if not aweme_id and aweme_detail is None:
            fallback_title = card_title or share_hint or "抖音链接解析失败"
            return ParsedContent(
                source_type=self.source_type,
                title=fallback_title[:60],
                content=data.raw_text or raw_url or "未能从链接中识别有效的抖音作品 ID",
                meta={"url": final_url or raw_url},
                degraded_reason=degraded_reason or "douyin_invalid_url",
            )

        canonical_url = (
            f"https://www.douyin.com/note/{aweme_id}"
            if (aweme_id and is_note_hint)
            else (f"https://www.douyin.com/video/{aweme_id}" if aweme_id else final_url)
        )

        # Step 2: Playwright Desktop interception of `/aweme/v1/web/aweme/detail/` (with heavy video aborted)
        if (
            aweme_detail is None
            and aweme_id
            and ctx.settings.enable_playwright
            and degraded_reason not in ("web_unsafe_url", "web_response_too_large")
        ):
            try:
                from app.parsers.heybox_parser import _pw_manager

                _pw_manager.idle_timeout_sec = ctx.settings.playwright_idle_timeout_sec
                rendered = await _pw_manager.fetch_douyin_page(canonical_url, cookie_header=cookie_header)
                if rendered is not None:
                    page_title = (rendered.page_title or "").replace(" - 抖音", "").strip()
                    if rendered.aweme_detail:
                        aweme_detail = rendered.aweme_detail
                        raw_comments = rendered.comments or []
                    else:
                        hit_login_wall = rendered.hit_login_wall
                        if rendered.html and not page_title:
                            page_title = await asyncio.to_thread(_extract_html_title_sync, rendered.html)
            except Exception as exc:
                logger.warning("Douyin Playwright extraction failed for %s: %s", canonical_url, exc)

        # Step 3: Normalize fields + fetch multimodal media (slide images / keyframes / original-sound ASR)
        parsed_info: dict[str, Any] = {}
        if aweme_detail:
            parsed_info = await asyncio.to_thread(parse_douyin_aweme_detail, aweme_detail)
            if parsed_info.get("is_note") and aweme_id:
                canonical_url = f"https://www.douyin.com/note/{aweme_id}"

        is_note = bool(parsed_info.get("is_note") or is_note_hint)
        title = str(parsed_info.get("title") or "").strip()
        desc = str(parsed_info.get("desc") or "").strip()
        author = str(parsed_info.get("author") or "").strip()
        tags: list[str] = list(parsed_info.get("tags") or [])
        duration_sec = int(parsed_info.get("duration_sec") or 0)
        stats: dict[str, int] = dict(parsed_info.get("stats") or {})
        chapters: list[str] = list(parsed_info.get("chapters") or [])
        ocr_content = str(parsed_info.get("ocr_content") or "").strip()
        comments = _format_comments(raw_comments, parsed_info.get("inline_comments"))

        attachments: list[ImageAttachment] = []
        gallery_meta: list[dict[str, Any]] = []
        thumb_rel: str | None = None
        transcript_text = ""
        transcript_source = ""

        # 3a. Multi-image note slides vs 3b/3c/3d concurrent video media & ASR
        slide_candidates: list[ArticleImageCandidate] = list(parsed_info.get("slide_images") or [])
        audio_urls: list[str] = list(parsed_info.get("original_audio_urls") or [])

        async def _fetch_video_cover() -> tuple[list[Any], str | None]:
            cover_url = str(parsed_info.get("cover_url") or "").strip()
            if not cover_url or is_note or ctx.max_article_images <= 0:
                return [], None
            try:
                return await download_and_store_article_images(
                    candidates=[ArticleImageCandidate(url=cover_url, caption="视频封面")],
                    item_id=data.item_id,
                    media_root=ctx.media_root,
                    headers=_DESKTOP_HEADERS,
                    max_images=1,
                )
            except Exception as exc:
                logger.debug("Douyin cover download skipped: %s", exc)
                return [], None

        async def _fetch_video_sprites() -> tuple[list[ImageAttachment], list[dict[str, Any]]]:
            bt = parsed_info.get("big_thumbs")
            if is_note or ctx.max_article_images <= 0 or not (isinstance(bt, dict) and bt.get("urls")):
                return [], []
            max_sheets = min(3, max(1, ctx.max_article_images // 2))
            shared_client = get_shared_http_client()

            async def _dl_sprite(su: str) -> bytes | None:
                try:
                    sresp = await safe_http_get(
                        shared_client,
                        su,
                        max_bytes=_MAX_SPRITE_BYTES,
                        headers=_DESKTOP_HEADERS,
                        raise_on_too_large=False,
                        timeout=15.0,
                    )
                    if sresp.status_code == 200 and sresp.content:
                        return sresp.content
                except Exception as exc:
                    logger.debug("Douyin big_thumbs sprite download skipped: %s", exc)
                return None

            downloaded = await asyncio.gather(*(_dl_sprite(su) for su in bt["urls"][:max_sheets]))
            sheet_bytes = [raw for raw in downloaded if raw]
            if not sheet_bytes:
                return [], []
            partial_failure = len(sheet_bytes) < len(bt["urls"][:max_sheets])
            interval = max(1, int(bt.get("interval") or 1))
            img_num = int(bt.get("img_num") or 0)
            timestamps = [i * interval for i in range(img_num)] if (img_num > 0 and not partial_failure) else []
            return await asyncio.to_thread(
                compose_videoshot_sheets,
                sheet_bytes,
                int(bt["img_x_len"]),
                int(bt["img_y_len"]),
                int(bt["img_x_size"]),
                int(bt["img_y_size"]),
                timestamps,
                data.item_id,
                ctx.media_root,
                max_sheets,
            )

        async def _fetch_audio_asr() -> tuple[str, str]:
            if not (
                not is_note
                and audio_urls
                and (ctx.asr_config or {}).get("api_key")
                and (duration_sec <= 0 or duration_sec <= _MAX_DOUYIN_ASR_DURATION_SEC)
            ):
                return "", ""
            shared_client = get_shared_http_client()
            for au in audio_urls[:2]:
                try:
                    aresp = await safe_http_get(
                        shared_client,
                        au,
                        max_bytes=MAX_ASR_AUDIO_BYTES,
                        headers={"User-Agent": _DESKTOP_HEADERS["User-Agent"]},
                        raise_on_too_large=False,
                        timeout=30.0,
                    )
                    if aresp.status_code == 200 and aresp.content and len(aresp.content) >= 2048:
                        asr_txt, asr_err = await transcribe_audio_bytes(
                            aresp.content,
                            filename=f"douyin_{aweme_id or data.item_id}.mp3",
                            content_type="audio/mpeg",
                            asr_config=ctx.asr_config,
                            include_timestamps=True,
                        )
                        if asr_txt and not asr_err and is_meaningful_transcript_text(asr_txt):
                            return asr_txt, "asr_original_sound"
                except Exception as exc:
                    logger.debug("Douyin original-sound ASR skipped: %s", exc)
            return "", ""

        if slide_candidates and ctx.max_article_images > 0:
            stored_slides, thumb_rel = await download_and_store_article_images(
                candidates=slide_candidates,
                item_id=data.item_id,
                media_root=ctx.media_root,
                headers=_DESKTOP_HEADERS,
                max_images=ctx.max_article_images,
            )
            attachments = [img.to_attachment() for img in stored_slides]
            gallery_meta = [img.to_gallery_entry() for img in stored_slides]
        else:
            cover_res, sprite_res, audio_res = await asyncio.gather(
                _fetch_video_cover(),
                _fetch_video_sprites(),
                _fetch_audio_asr(),
                return_exceptions=True,
            )

            cover_stored: list[Any] = []
            if isinstance(cover_res, Exception):
                logger.debug("Douyin cover task failed: %s", cover_res)
            else:
                cover_stored, thumb_rel = cover_res

            shot_atts: list[ImageAttachment] = []
            shot_gallery: list[dict[str, Any]] = []
            if isinstance(sprite_res, Exception):
                logger.debug("Douyin sprite task failed: %s", sprite_res)
            else:
                shot_atts, shot_gallery = sprite_res

            if shot_atts:
                attachments = shot_atts
                gallery_meta = shot_gallery
                if not thumb_rel and shot_gallery:
                    thumb_rel = shot_gallery[0].get("path")
            elif cover_stored:
                attachments = [img.to_attachment() for img in cover_stored]
                gallery_meta = [img.to_gallery_entry() for img in cover_stored]

            if isinstance(audio_res, Exception):
                logger.debug("Douyin ASR task failed: %s", audio_res)
            else:
                transcript_text, transcript_source = audio_res

        # Fallback title & degradation detection
        if page_title in ("抖音-记录美好生活", "在抖音记录美好生活", "抖音"):
            page_title = ""
        final_title = title or card_title or share_hint or page_title or (f"抖音图文 {aweme_id}" if is_note else f"抖音视频 {aweme_id}")

        if aweme_detail is None:
            degraded_reason = degraded_reason or (
                "douyin_login_required" if hit_login_wall else "douyin_content_unavailable"
            )

        body_for_snap = "\n\n".join(
            p for p in (desc, ocr_content, "\n".join(chapters), transcript_text) if p
        )
        snapshot_rel = await save_offline_snapshot(
            item_id=data.item_id,
            media_root=ctx.media_root,
            source_type=self.source_type,
            original_url=canonical_url,
            title=final_title,
            author=author,
            body_text=body_for_snap or share_hint or (data.raw_text or ""),
            comments=comments,
            gallery=gallery_meta,
            extra={
                "aweme_id": aweme_id,
                "is_note": is_note,
                "duration": duration_sec,
                "tags": tags,
                "stats": stats,
            },
        )

        kind_label = "抖音图文笔记" if is_note else "抖音视频"
        sections = [f"{kind_label}标题：{final_title}", f"原链接：{canonical_url}"]
        meta_bits: list[str] = []
        if author:
            meta_bits.append(f"作者：{author}")
        if duration_sec > 0 and not is_note:
            meta_bits.append(f"时长：{format_timestamp(duration_sec)}")
        if stats.get("digg_count") or stats.get("collect_count"):
            meta_bits.append(
                f"互动：👍{stats.get('digg_count', 0)} | ⭐{stats.get('collect_count', 0)} | 💬{stats.get('comment_count', 0)}"
            )
        if meta_bits:
            sections.append(" | ".join(meta_bits))
        if tags:
            sections.append(f"话题标签：{' / '.join('#' + t for t in tags)}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if desc:
            sections.append(f"作品文案：\n{desc[:6000]}")
        elif share_hint and share_hint != final_title:
            sections.append(f"分享摘要：\n{share_hint}")
        if ocr_content:
            sections.append(f"画面文字识别：\n{ocr_content[:6000]}")
        if chapters:
            sections.append("官方章节大纲：\n" + "\n".join(chapters))
        if transcript_text:
            sections.append(f"原声口播语音转写（带时间戳）：\n{transcript_text[:18000]}")
        if attachments:
            if is_note:
                sections.append(
                    f"【图文配图说明】已提取并附带 {len(attachments)} 张抖音图文配图，请结合图中的攻略文字、清单与文案一并总结。"
                )
            else:
                sections.append(
                    f"【视频关键画面说明】已附带 {len(attachments)} 张视频关键帧拼图/封面，请结合画面中的字幕、产品信息、步骤与口播一并提炼。"
                )
        if comments:
            sections.append("评论区热评补充：\n" + "\n".join(f"- {c}" for c in comments[:10]))
        if degraded_reason:
            sections.append(
                "【降级提示】未能获取完整的抖音详情接口数据（可能受限流/私密作品影响），"
                "已基于分享文案与已有信息整理；可在「设置」同步抖音 Cookie 后点击重试，或直接截图投递。"
            )

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            images=attachments,
            meta={
                "aweme_id": aweme_id,
                "url": raw_url or canonical_url,
                "canonical_url": canonical_url,
                "is_note": is_note,
                "author": author,
                "duration": duration_sec,
                "tags": tags,
                "stats": stats,
                "transcript_source": transcript_source,
                "has_transcript": bool(transcript_text),
                "hot_comments_count": len(comments),
                "gallery": gallery_meta,
                "images_count": len(attachments),
                "snapshot_path": snapshot_rel,
            },
            degraded_reason=degraded_reason,
        )
