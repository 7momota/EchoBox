from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from typing import Any

import httpx
import lxml.html

from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    ResponseTooLargeError,
    UnsafeUrlError,
    host_matches_domain,
    safe_http_get,
    sanitize_header_value,
    validate_public_url,
)
from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext
from app.parsers.media_utils import (
    ArticleImageCandidate,
    download_and_store_article_images,
    normalize_image_url,
)
from app.parsers.snapshot_utils import save_offline_snapshot

logger = logging.getLogger(__name__)

_XHS_NOTE_ID_RE = re.compile(r"/(?:explore|discovery/item|notes)/([0-9a-fA-F]{16,32})")
_INITIAL_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", re.DOTALL)
_MAX_XHS_BYTES = 8 * 1024 * 1024

_XHS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://www.xiaohongshu.com/",
}


def _parse_lxml_html(html_text: str) -> lxml.html.HtmlElement | None:
    if not html_text or not html_text.strip():
        return None
    raw = html_text.encode("utf-8", errors="replace")
    parser = lxml.html.HTMLParser(encoding="utf-8", recover=True, remove_comments=True)
    try:
        doc = lxml.html.fromstring(raw, parser=parser)
    except Exception:
        return None
    return doc if isinstance(doc, lxml.html.HtmlElement) else None


async def _resolve_xhs_short_link(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    max_hops: int = 5,
) -> str:
    """Resolve xhslink.com short-link redirects without downloading full target HTML twice."""
    current = await validate_public_url(url)
    for _ in range(max_hops):
        if host_matches_domain(current, "xiaohongshu.com"):
            return current
        async with client.stream(
            "GET",
            current,
            headers=headers,
            follow_redirects=False,
            timeout=12.0,
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    return str(resp.url) or current
                next_url = urllib.parse.urljoin(str(resp.url), loc.strip())
                current = await validate_public_url(next_url)
                continue
            return str(resp.url) or current
    return current


def extract_xhs_note_id(url: str) -> str | None:
    if not url:
        return None
    m = _XHS_NOTE_ID_RE.search(url)
    return m.group(1) if m else None


def _parse_xhs_initial_state(html_text: str) -> dict[str, Any] | None:
    """Safely extract window.__INITIAL_STATE__ JSON (replacing JS bare `undefined` with `null`)."""
    m = _INITIAL_STATE_RE.search(html_text or "")
    if not m:
        return None
    raw = m.group(1).strip().rstrip(";")
    # Replace bare JS `undefined` values (e.g. `"foo":undefined` or `[undefined]`) without touching strings
    cleaned = re.sub(r"(?<=[:\[,\s])undefined(?=[,\]\}\s])", "null", raw)
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def extract_xhs_note_from_html(
    html_text: str,
    final_url: str,
) -> tuple[str, str, str, list[str], list[ArticleImageCandidate], list[str], bool]:
    """Extract (title, body, author, tags, image_candidates, comments, hit_login_wall) from Xiaohongshu HTML."""
    title = ""
    body = ""
    author = ""
    tags: list[str] = []
    images: list[ArticleImageCandidate] = []
    comments: list[str] = []
    hit_login_wall = False

    state = _parse_xhs_initial_state(html_text)
    if state:
        note_section = state.get("note") if isinstance(state.get("note"), dict) else {}
        detail_map = note_section.get("noteDetailMap") if isinstance(note_section.get("noteDetailMap"), dict) else {}
        note_obj: dict[str, Any] | None = None
        note_id = extract_xhs_note_id(final_url)
        if note_id and isinstance(detail_map.get(note_id), dict):
            entry = detail_map[note_id]
            note_obj = entry.get("note") if isinstance(entry.get("note"), dict) else entry
            raw_comments = (entry.get("comments") or {}).get("list") if isinstance(entry.get("comments"), dict) else []
            if isinstance(raw_comments, list):
                for c in raw_comments[:10]:
                    if isinstance(c, dict):
                        ctext = str(c.get("content") or "").strip()
                        likes = c.get("likeCount") or c.get("like_count") or 0
                        if ctext:
                            comments.append(f"[👍{likes}] {ctext[:220]}" if likes else ctext[:220])
        elif detail_map:
            first_entry = next(iter(detail_map.values()))
            if isinstance(first_entry, dict):
                note_obj = first_entry.get("note") if isinstance(first_entry.get("note"), dict) else first_entry

        if not note_obj and isinstance(note_section.get("note"), dict):
            note_obj = note_section["note"]

        if isinstance(note_obj, dict) and (note_obj.get("title") or note_obj.get("desc") or note_obj.get("imageList")):
            title = str(note_obj.get("title") or "").strip()
            body = str(note_obj.get("desc") or "").strip()
            user = note_obj.get("user") if isinstance(note_obj.get("user"), dict) else {}
            author = str(user.get("nickname") or user.get("nickName") or "").strip()
            for t in note_obj.get("tagList") or []:
                if isinstance(t, dict) and str(t.get("name") or "").strip():
                    tags.append(str(t["name"]).strip())
            for img in note_obj.get("imageList") or []:
                if not isinstance(img, dict):
                    continue
                img_url = str(
                    img.get("urlDefault")
                    or img.get("urlPre")
                    or img.get("url")
                    or (img.get("infoList")[0].get("url") if isinstance(img.get("infoList"), list) and img.get("infoList") else "")
                    or ""
                ).strip()
                norm = normalize_image_url(img_url, base_url=final_url)
                if norm:
                    images.append(
                        ArticleImageCandidate(
                            url=norm,
                            width=int(img.get("width") or 0),
                            height=int(img.get("height") or 0),
                        )
                    )

    # Fallback to meta / og tags only when __INITIAL_STATE__ left fields missing
    if not title or not body or not images:
        doc = _parse_lxml_html(html_text or "")
        if doc is not None:
            if not title:
                og_vals = doc.xpath(".//meta[@name='og:title' or @property='og:title']/@content")
                if og_vals and str(og_vals[0]).strip():
                    title = str(og_vals[0]).replace(" - 小红书", "").strip()
                else:
                    t_vals = doc.xpath(".//title/text()")
                    if t_vals and str(t_vals[0]).strip():
                        title = str(t_vals[0]).replace(" - 小红书", "").strip()
            if not body:
                desc_vals = doc.xpath(".//meta[@name='description' or @property='og:description']/@content")
                if desc_vals and str(desc_vals[0]).strip():
                    body = str(desc_vals[0]).strip()
            if not images:
                for raw_img in doc.xpath(".//meta[@name='og:image' or @property='og:image']/@content"):
                    u = normalize_image_url(str(raw_img or ""), base_url=final_url)
                    if u:
                        images.append(ArticleImageCandidate(url=u))

            if not body and not images:
                for noisy in doc.xpath(".//script | .//style | .//noscript"):
                    noisy.drop_tree()
                vis = " ".join(t.strip() for t in doc.itertext() if t and t.strip())
                if any(k in vis for k in ("登录后查看", "扫码登录", "安全限制", "当前笔记暂时无法浏览", "验证码")):
                    hit_login_wall = True

    return title, body, author, tags[:10], images, comments, hit_login_wall


class XiaohongshuParser(BaseParser):
    """Xiaohongshu (小红书)图文笔记解析器：支持 xhslink 短链、__INITIAL_STATE__ 多图 Vision 识图与离线快照。"""

    source_type = SourceType.XIAOHONGSHU

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.XIAOHONGSHU
        return host_matches_domain(url or "", "xiaohongshu.com", "xhslink.com")

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        url = (data.raw_url or "").strip()
        extra = data.extra_meta or {}
        card_title = str(extra.get("card_title") or "").strip()
        cookie_header = sanitize_header_value(ctx.cookies.get("xiaohongshu_cookie") or "")
        if cookie_header.lower().startswith("cookie:"):
            cookie_header = cookie_header.split(":", 1)[1].strip()

        req_headers = dict(_XHS_HEADERS)
        if cookie_header and host_matches_domain(url, "xiaohongshu.com"):
            req_headers["Cookie"] = cookie_header

        final_url = url
        title, body, author = "", "", ""
        tags: list[str] = []
        image_candidates: list[ArticleImageCandidate] = []
        comments: list[str] = []
        hit_login_wall = False
        degraded_reason: str | None = None

        if url:
            try:
                client = get_shared_http_client()
                fetch_url = url
                # When cookie is configured on an xhslink.com short link, resolve redirect headers
                # first so we never download the unauthenticated target HTML body twice.
                if cookie_header and not req_headers.get("Cookie") and host_matches_domain(url, "xhslink.com"):
                    fetch_url = await _resolve_xhs_short_link(client, url, req_headers)
                    if host_matches_domain(fetch_url, "xiaohongshu.com"):
                        req_headers["Cookie"] = cookie_header

                resp = await safe_http_get(
                    client,
                    fetch_url,
                    max_bytes=_MAX_XHS_BYTES,
                    headers=req_headers,
                    drop_auth_on_cross_host=True,
                    timeout=18.0,
                )
                final_url = resp.url or fetch_url
                # Safety fallback if an unexpected redirect landed on xiaohongshu.com without cookie
                if (
                    cookie_header
                    and not req_headers.get("Cookie")
                    and host_matches_domain(final_url, "xiaohongshu.com")
                ):
                    auth_headers = {**_XHS_HEADERS, "Cookie": cookie_header}
                    resp = await safe_http_get(
                        client,
                        final_url,
                        max_bytes=_MAX_XHS_BYTES,
                        headers=auth_headers,
                        drop_auth_on_cross_host=True,
                        timeout=18.0,
                    )
                    final_url = resp.url or final_url

                if resp.status_code == 200 and resp.content:
                    (
                        title,
                        body,
                        author,
                        tags,
                        image_candidates,
                        comments,
                        hit_login_wall,
                    ) = await asyncio.to_thread(extract_xhs_note_from_html, resp.text, final_url)
                else:
                    degraded_reason = f"xiaohongshu_http_{resp.status_code}"
            except UnsafeUrlError:
                degraded_reason = "web_unsafe_url"
            except ResponseTooLargeError:
                degraded_reason = "web_response_too_large"
            except Exception as exc:
                logger.warning("XiaohongshuParser HTTP fetch failed for %s: %s", url, exc)
                degraded_reason = "xiaohongshu_fetch_error"

        # Optional Playwright fallback when HTTP shell hit login/JS gate
        if (
            final_url
            and (len(body) < 20 and not image_candidates)
            and ctx.settings.enable_playwright
            and degraded_reason not in ("web_unsafe_url", "web_response_too_large")
        ):
            try:
                from app.parsers.heybox_parser import _pw_manager

                _pw_manager.idle_timeout_sec = ctx.settings.playwright_idle_timeout_sec
                rendered_html = await _pw_manager.fetch_rendered_html(
                    final_url,
                    cookie_header=cookie_header,
                    cookie_domain=".xiaohongshu.com",
                )
                if rendered_html:
                    pw_t, pw_b, pw_a, pw_tags, pw_imgs, pw_c, pw_wall = await asyncio.to_thread(
                        extract_xhs_note_from_html, rendered_html, final_url
                    )
                    if pw_b or pw_imgs:
                        title = pw_t or title
                        body = pw_b or body
                        author = pw_a or author
                        tags = pw_tags or tags
                        image_candidates = pw_imgs or image_candidates
                        comments = pw_c or comments
                        hit_login_wall = pw_wall
                        degraded_reason = None
            except Exception as exc:
                logger.debug("Xiaohongshu Playwright fallback skipped: %s", exc)

        stored_images = []
        thumb_rel: str | None = None
        if image_candidates and ctx.max_article_images > 0:
            stored_images, thumb_rel = await download_and_store_article_images(
                candidates=image_candidates,
                item_id=data.item_id,
                media_root=ctx.media_root,
                headers={"Referer": "https://www.xiaohongshu.com/"},
                max_images=ctx.max_article_images,
            )

        if not body and not stored_images:
            degraded_reason = degraded_reason or (
                "xiaohongshu_login_required" if hit_login_wall else "xiaohongshu_content_unavailable"
            )
            body = data.raw_text or "未能获取完整小红书图文内容（建议在设置中同步小红书 Cookie 后重试，或直接分享截图）。"

        final_title = title or card_title or (body.splitlines()[0][:36] if body else "小红书笔记")
        gallery_meta = [img.to_gallery_entry() for img in stored_images]
        snapshot_rel = await save_offline_snapshot(
            item_id=data.item_id,
            media_root=ctx.media_root,
            source_type=self.source_type,
            original_url=final_url,
            title=final_title,
            author=author,
            body_text=body,
            comments=comments,
            gallery=gallery_meta,
            extra={"tags": tags, "note_id": extract_xhs_note_id(final_url)},
        )

        sections = [f"小红书笔记标题：{final_title}", f"原笔记链接：{final_url}"]
        if author:
            sections.append(f"博主：{author}")
        if tags:
            sections.append(f"话题标签：{' / '.join('#' + t for t in tags)}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if body:
            sections.append(f"笔记正文：\n{body[:15000]}")
        if stored_images:
            sections.append(
                f"【图文配图说明】已提取并附带 {len(stored_images)} 张笔记配图，请结合图片中的攻略文字、清单与正文一并提炼。"
            )
        if comments:
            sections.append("热门评论补充：\n" + "\n".join(f"- {c}" for c in comments[:10]))

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            images=[img.to_attachment() for img in stored_images],
            meta={
                "note_id": extract_xhs_note_id(final_url),
                "url": final_url,
                "author": author,
                "tags": tags,
                "hot_comments_count": len(comments),
                "gallery": gallery_meta,
                "images_count": len(stored_images),
                "images_total_found": len(image_candidates),
                "snapshot_path": snapshot_rel,
            },
            degraded_reason=degraded_reason,
        )
