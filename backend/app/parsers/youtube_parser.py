from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    ResponseTooLargeError,
    UnsafeUrlError,
    host_matches_domain,
    safe_http_get,
)
from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext
from app.parsers.bilibili_parser import format_timestamp, merge_subtitle_segments
from app.parsers.media_utils import ArticleImageCandidate, download_and_store_article_images
from app.parsers.snapshot_utils import save_offline_snapshot

logger = logging.getLogger(__name__)

_YT_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
_MAX_YT_BYTES = 10 * 1024 * 1024

_YT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}


def extract_youtube_video_id(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path or ""
    if host == "youtu.be":
        seg = path.strip("/").split("/")[0] if path.strip("/") else ""
        return seg if _YT_ID_RE.fullmatch(seg) else None
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        if path.startswith("/watch"):
            v = (urllib.parse.parse_qs(parsed.query).get("v") or [""])[0].strip()
            return v if _YT_ID_RE.fullmatch(v) else None
        for pref in ("/shorts/", "/embed/", "/live/", "/v/"):
            if path.startswith(pref):
                seg = path[len(pref) :].split("/")[0]
                return seg if _YT_ID_RE.fullmatch(seg) else None
    return None


def extract_player_response_json(html_text: str) -> dict[str, Any] | None:
    marker = "ytInitialPlayerResponse"
    idx = (html_text or "").find(marker)
    if idx == -1:
        return None
    brace_pos = html_text.find("{", idx)
    if brace_pos == -1:
        return None
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(html_text, brace_pos)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def parse_youtube_caption_xml(xml_text: str) -> str:
    """Convert YouTube timedtext XML into timestamped ~25s paragraphs."""
    if not xml_text or "<" not in xml_text:
        return ""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return ""
    entries: list[dict[str, Any]] = []
    for node in root.findall(".//text"):
        txt = html.unescape("".join(node.itertext())).replace("\n", " ").strip()
        if not txt:
            continue
        try:
            start = float(node.attrib.get("start") or 0.0)
        except ValueError:
            start = 0.0
        entries.append({"from": start, "content": txt})
    return merge_subtitle_segments(entries, window_sec=25)


def parse_youtube_caption_json3(raw_text: str) -> str:
    try:
        data = json.loads(raw_text)
    except Exception:
        return ""
    entries: list[dict[str, Any]] = []
    for ev in (data.get("events") or []) if isinstance(data, dict) else []:
        if not isinstance(ev, dict):
            continue
        segs = ev.get("segs") or []
        txt = "".join(str(s.get("utf8") or "") for s in segs if isinstance(s, dict)).replace("\n", " ").strip()
        if not txt:
            continue
        start_ms = float(ev.get("tStartMs") or 0.0)
        entries.append({"from": start_ms / 1000.0, "content": txt})
    return merge_subtitle_segments(entries, window_sec=25)


class YouTubeParser(BaseParser):
    """YouTube 视频解析器：提取标题/频道/简介、多语言字幕时间轴与封面图。"""

    source_type = SourceType.YOUTUBE

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.YOUTUBE
        return host_matches_domain(url or "", "youtube.com", "youtu.be")

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        raw_url = (data.raw_url or "").strip()
        vid = extract_youtube_video_id(raw_url)
        if not vid:
            return ParsedContent(
                source_type=self.source_type,
                title="YouTube 链接解析失败",
                content=data.raw_text or raw_url or "未能识别有效的 YouTube 视频 ID",
                meta={"url": raw_url},
                degraded_reason="youtube_invalid_url",
            )

        watch_url = f"https://www.youtube.com/watch?v={vid}"
        title = ""
        author = ""
        desc = ""
        duration = 0
        keywords: list[str] = []
        subtitle_text = ""
        thumb_url = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        degraded_reason: str | None = None

        try:
            client = get_shared_http_client()
            # 1. Watch page HTML -> ytInitialPlayerResponse (metadata + captions)
            resp = await safe_http_get(
                client,
                watch_url,
                max_bytes=_MAX_YT_BYTES,
                headers=_YT_HEADERS,
                timeout=18.0,
            )
            player_resp = (
                await asyncio.to_thread(extract_player_response_json, resp.text)
                if resp.status_code == 200 and resp.content
                else None
            )
            if player_resp:
                vd = player_resp.get("videoDetails") or {}
                title = str(vd.get("title") or "").strip()
                author = str(vd.get("author") or "").strip()
                desc = str(vd.get("shortDescription") or "").strip()
                try:
                    duration = int(vd.get("lengthSeconds") or 0)
                except (TypeError, ValueError):
                    duration = 0
                raw_kw = vd.get("keywords") or []
                if isinstance(raw_kw, list):
                    keywords = [str(k).strip() for k in raw_kw if str(k).strip()][:10]

                tracks = (
                    ((player_resp.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}).get(
                        "captionTracks"
                    )
                    or []
                )
                if isinstance(tracks, list) and tracks:
                    # Prefer Chinese, then English, then first available track
                    chosen = tracks[0]
                    for lang_pref in ("zh-Hans", "zh-CN", "zh", "zh-Hant", "en"):
                        hit = next(
                            (
                                tr
                                for tr in tracks
                                if isinstance(tr, dict)
                                and str(tr.get("languageCode") or "").lower().startswith(lang_pref.lower())
                            ),
                            None,
                        )
                        if hit:
                            chosen = hit
                            break
                    cap_url = str((chosen or {}).get("baseUrl") or "").strip()
                    if cap_url:
                        try:
                            cap_resp = await safe_http_get(
                                client,
                                cap_url,
                                max_bytes=4 * 1024 * 1024,
                                headers=_YT_HEADERS,
                                raise_on_too_large=False,
                                timeout=18.0,
                            )
                            if cap_resp.status_code == 200 and cap_resp.content:
                                txt = cap_resp.text.strip()
                                if txt.startswith("{"):
                                    subtitle_text = await asyncio.to_thread(parse_youtube_caption_json3, txt)
                                else:
                                    subtitle_text = await asyncio.to_thread(parse_youtube_caption_xml, txt)
                        except Exception as exc:
                            logger.debug("YouTube caption fetch skipped for %s: %s", vid, exc)

            # 2. oEmbed fallback if title still empty
            if not title:
                oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(watch_url, safe='')}&format=json"
                try:
                    oe = await safe_http_get(
                        client,
                        oembed_url,
                        max_bytes=512 * 1024,
                        headers=_YT_HEADERS,
                        timeout=18.0,
                    )
                    if oe.status_code == 200 and oe.content:
                        oe_json = json.loads(oe.text)
                        title = str(oe_json.get("title") or "").strip()
                        author = author or str(oe_json.get("author_name") or "").strip()
                        if oe_json.get("thumbnail_url"):
                            thumb_url = str(oe_json["thumbnail_url"])
                except Exception:
                    pass
        except UnsafeUrlError:
            degraded_reason = "web_unsafe_url"
        except ResponseTooLargeError:
            degraded_reason = "web_response_too_large"
        except Exception as exc:
            logger.warning("YouTubeParser fetch failed for %s: %s", vid, exc)
            degraded_reason = "youtube_fetch_error"

        # Download cover thumbnail for card & optional gallery
        thumb_rel: str | None = None
        if ctx.max_article_images > 0 and degraded_reason != "youtube_fetch_error":
            try:
                stored, thumb_rel = await download_and_store_article_images(
                    candidates=[ArticleImageCandidate(url=thumb_url, caption="视频封面")],
                    item_id=data.item_id,
                    media_root=ctx.media_root,
                    max_images=1,
                )
            except Exception:
                stored = []
        else:
            stored = []

        if not subtitle_text and not degraded_reason:
            degraded_reason = "youtube_no_subtitle"

        final_title = title or f"YouTube 视频 {vid}"
        body_for_snap = "\n\n".join(p for p in (desc, subtitle_text) if p)
        snapshot_rel = await save_offline_snapshot(
            item_id=data.item_id,
            media_root=ctx.media_root,
            source_type=self.source_type,
            original_url=watch_url,
            title=final_title,
            author=author,
            body_text=body_for_snap,
            gallery=[img.to_gallery_entry() for img in stored],
            extra={"youtube_id": vid, "duration": duration},
        )

        sections = [
            f"YouTube 视频标题：{final_title}",
            f"频道：{author or '未知'} | 时长：{format_timestamp(duration)} | Video ID：{vid}",
            f"视频链接：{watch_url}",
        ]
        if keywords:
            sections.append(f"关键词：{' / '.join(keywords[:10])}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if desc:
            sections.append(f"视频简介：\n{desc[:2500]}")
        if subtitle_text:
            sections.append(f"带时间戳字幕内容：\n{subtitle_text[:18000]}")
        else:
            sections.append("【说明】未获取到该 YouTube 视频的可用字幕（可能无字幕或服务器网络无法直连 YouTube），已基于已有信息概括。")

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            meta={
                "youtube_id": vid,
                "url": watch_url,
                "author": author,
                "duration": duration,
                "has_subtitle": bool(subtitle_text),
                "gallery": [img.to_gallery_entry() for img in stored],
                "snapshot_path": snapshot_rel,
            },
            degraded_reason=degraded_reason,
        )
