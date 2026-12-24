from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from typing import Any

import lxml.html
import trafilatura

from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    host_matches_domain,
    safe_http_get,
    sanitize_header_value,
)
from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext
from app.parsers.media_utils import (
    ArticleImageCandidate,
    download_and_store_article_images,
    is_decorative_image_url,
    is_tiny_dimensions,
    normalize_image_dedupe_key,
    normalize_image_url,
)
from app.parsers.snapshot_utils import save_offline_snapshot

from app.parsers.browser_runtime import (
    _guard_request as _guard_request,
    _guarded_page as _guarded_page,
    _BROWSER_HEADERS as _BROWSER_HEADERS,
    RenderedHeyboxResult as RenderedHeyboxResult,
    RenderedDouyinResult as RenderedDouyinResult,
    LazyPlaywrightManager as LazyPlaywrightManager,
    _pw_manager as _pw_manager,
)

logger = logging.getLogger(__name__)


_HEYBOX_PATH_ID_RE = re.compile(r"/app/bbs/link/([0-9A-Za-z]+)", re.IGNORECASE)
_ALNUM_ID_RE = re.compile(r"^[0-9A-Za-z]+$")
_CAPTCHA_HINTS = ("滑动验证", "安全验证", "请完成验证", "captcha", "访问受限", "人机验证")
_EMPTY_SHELL_HINTS = (
    "当前内容暂时无法展示",
    "打开小黑盒 App",
    "高能玩家聚集地",
    "without JavaScript enabled",
    "enable JavaScript",
)
_JS_SHELL_BOILERPLATE = (
    "without javascript enabled",
    "please enable it to continue",
    "you need to enable javascript",
)
_MAX_HEYBOX_HTML_BYTES = 5 * 1024 * 1024
_SKIP_IMG_ANCESTOR_RE = re.compile(r"comment|reply|avatar|header|nav|footer", re.IGNORECASE)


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


def _elem_text(node: lxml.html.HtmlElement, sep: str = " ") -> str:
    return sep.join(t.strip() for t in node.itertext() if t and t.strip()).strip()


def _replace_element_with_text(elem: lxml.html.HtmlElement, replacement: str) -> None:
    parent = elem.getparent()
    if parent is None:
        return
    combined = f"{replacement}{elem.tail or ''}"
    prev = elem.getprevious()
    if prev is not None:
        prev.tail = (prev.tail or "") + combined
    else:
        parent.text = (parent.text or "") + combined
    parent.remove(elem)

def extract_heybox_link_id(url: str) -> str | None:
    if not url:
        return None
    parsed = urllib.parse.urlparse(url.strip())
    for qs_raw in (parsed.query, parsed.fragment.split("?", 1)[1] if "?" in parsed.fragment else ""):
        if not qs_raw:
            continue
        qs = urllib.parse.parse_qs(qs_raw)
        for k, vals in qs.items():
            if k.lower() in ("link_id", "linkid") and vals:
                cand = vals[0].strip()
                if cand and _ALNUM_ID_RE.fullmatch(cand):
                    return cand
    for path_src in (parsed.path, parsed.fragment):
        m = _HEYBOX_PATH_ID_RE.search(path_src or "")
        if m and _ALNUM_ID_RE.fullmatch(m.group(1)):
            return m.group(1)
    return None


def canonicalize_heybox_url(url: str) -> tuple[str, str | None]:
    """Convert any HeyBox share/mobile URL with link_id into canonical PC web URL."""
    link_id = extract_heybox_link_id(url)
    if link_id and host_matches_domain(url or "", "xiaoheihe.cn", "heybox.cn"):
        return f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}", link_id
    return url, link_id


def _safe_int(val: Any) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return 0


def _register_image_candidate(
    raw_url: str,
    caption: str,
    width: int,
    height: int,
    seen_keys: dict[str, int],
    images: list[ArticleImageCandidate],
) -> tuple[int | None, bool]:
    """Register deduplicated article image; returns (1-based index or None, is_new)."""
    url = normalize_image_url(raw_url, base_url="https://www.xiaoheihe.cn/")
    if not url or is_decorative_image_url(url) or is_tiny_dimensions(width, height):
        return None, False
    key = normalize_image_dedupe_key(url)
    existing_idx = seen_keys.get(key)
    if existing_idx is not None:
        if caption and not images[existing_idx - 1].caption:
            images[existing_idx - 1].caption = caption[:120]
        return existing_idx, False
    images.append(
        ArticleImageCandidate(
            url=url,
            caption=caption[:120],
            width=width,
            height=height,
        )
    )
    idx = len(images)
    seen_keys[key] = idx
    return idx, True


def _extract_rich_text_and_images(
    raw_text: Any,
    seen_keys: dict[str, int],
    images: list[ArticleImageCandidate],
) -> str:
    """Convert HeyBox serialized JSON rich-text/HTML into clean text with inline [配图N] markers."""
    if raw_text is None:
        return ""
    if isinstance(raw_text, str):
        stripped = raw_text.strip()
        if not stripped:
            return ""
        if stripped.startswith("[") or stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                return _extract_rich_text_and_images(parsed, seen_keys, images)
            except json.JSONDecodeError:
                pass
        if "<p" in stripped or "<div" in stripped or "<br" in stripped or "<img" in stripped:
            doc = _parse_lxml_html(stripped)
            if doc is None:
                return stripped
            for img in list(doc.xpath(".//img" if doc.tag != "img" else ".")):
                img_url = str(
                    img.get("data-original") or img.get("data-src") or img.get("src") or ""
                ).strip()
                caption = str(
                    img.get("data-description") or img.get("alt") or img.get("title") or ""
                ).strip()
                w = _safe_int(img.get("data-width") or img.get("width"))
                h = _safe_int(img.get("data-height") or img.get("height"))
                idx, _ = _register_image_candidate(img_url, caption, w, h, seen_keys, images)
                if idx is not None:
                    marker = f"\n[配图{idx}: {caption}]\n" if caption else f"\n[配图{idx}]\n"
                elif caption:
                    marker = f"[图片说明: {caption}]"
                else:
                    marker = ""
                if img is doc:
                    return marker.strip()
                _replace_element_with_text(img, marker)
            text = _elem_text(doc, "\n")
            return re.sub(r"\n{3,}", "\n\n", text)
        return stripped

    if isinstance(raw_text, list):
        parts: list[str] = []
        for item in raw_text:
            if isinstance(item, str):
                if item.strip():
                    parts.append(item.strip())
            elif isinstance(item, dict):
                itype = str(item.get("type", "")).lower()
                if itype in ("img", "image"):
                    img_url = str(
                        item.get("origin_url")
                        or item.get("original")
                        or item.get("url")
                        or item.get("src")
                        or ""
                    ).strip()
                    caption = str(
                        item.get("desc") or item.get("description") or item.get("alt") or ""
                    ).strip()
                    w = _safe_int(item.get("width"))
                    h = _safe_int(item.get("height"))
                    idx, is_new = _register_image_candidate(img_url, caption, w, h, seen_keys, images)
                    if idx is not None and is_new:
                        parts.append(f"[配图{idx}: {caption}]" if caption else f"[配图{idx}]")
                    elif idx is None and caption:
                        parts.append(f"[图片说明: {caption}]")
                    continue
                for key in ("text", "content", "title", "value", "desc"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        nested = _extract_rich_text_and_images(val, seen_keys, images)
                        if nested:
                            parts.append(nested)
                        break
                    if isinstance(val, list):
                        nested = _extract_rich_text_and_images(val, seen_keys, images)
                        if nested:
                            parts.append(nested)
                            break
        return "\n".join(parts)

    if isinstance(raw_text, dict):
        return _extract_rich_text_and_images(
            raw_text.get("text") or raw_text.get("content") or "",
            seen_keys,
            images,
        )

    return str(raw_text).strip()


def _flatten_heybox_rich_text(raw_text: Any) -> str:
    """Convert HeyBox serialized JSON rich-text blocks or HTML/plain string into clean text."""
    return _extract_rich_text_and_images(raw_text, {}, [])


def _extract_from_link_tree_json_with_images(
    tree_json: dict[str, Any],
) -> tuple[str, str, list[str], str, str | None, str | None, list[ArticleImageCandidate]]:
    """Parse HeyBox `bbs/app/link/tree` JSON response including deduplicated article images.

    Returns: (title, body, comments, author, degraded_reason, api_message, image_candidates)
    """
    status = str(tree_json.get("status") or "").lower()
    msg = str(tree_json.get("msg") or "").strip()
    result = tree_json.get("result") if isinstance(tree_json.get("result"), dict) else {}

    if status == "show_captcha" or "captcha" in status:
        return "", "", [], "", "heybox_captcha_required", msg or "小黑盒触发安全验证（需在设置页配置你的小黑盒 Cookie 后重试）", []

    if status != "ok":
        failed_msg = str(result.get("failed_msg") or msg or "小黑盒返回内容不可访问").strip()
        return "", "", [], "", "heybox_post_unavailable", failed_msg, []

    link = result.get("link") if isinstance(result.get("link"), dict) else {}
    title = str(link.get("title") or "").strip()
    author = str(((link.get("user") or {}) if isinstance(link.get("user"), dict) else {}).get("username") or "").strip()

    seen_keys: dict[str, int] = {}
    images: list[ArticleImageCandidate] = []
    body = _extract_rich_text_and_images(link.get("text"), seen_keys, images)
    if len(body) < 15:
        desc = _extract_rich_text_and_images(link.get("description"), seen_keys, images)
        if len(desc) > len(body):
            body = desc

    # Also harvest standalone image arrays if present on certain post schemas
    for list_key in ("imgs", "images", "img_list", "pics"):
        raw_imgs = link.get(list_key)
        if isinstance(raw_imgs, list):
            for entry in raw_imgs:
                if isinstance(entry, str):
                    _register_image_candidate(entry, "", 0, 0, seen_keys, images)
                elif isinstance(entry, dict):
                    u = str(entry.get("origin_url") or entry.get("url") or entry.get("src") or "").strip()
                    cap = str(entry.get("desc") or entry.get("description") or "").strip()
                    _register_image_candidate(
                        u, cap, _safe_int(entry.get("width")), _safe_int(entry.get("height")), seen_keys, images
                    )

    # Extract top comments (handles both flat items and HeyBox's grouped `comment` lists)
    comments: list[str] = []
    raw_comments = result.get("comments") or []
    if isinstance(raw_comments, list):
        for group in raw_comments:
            entries = []
            if isinstance(group, dict):
                if isinstance(group.get("comment"), list):
                    entries.extend(group["comment"])
                else:
                    entries.append(group)
            for c in entries:
                if not isinstance(c, dict):
                    continue
                ctext = _flatten_heybox_rich_text(c.get("text") or c.get("content"))
                ctext = re.sub(r"\s+", " ", ctext).strip()
                if not ctext:
                    continue
                likes = c.get("up") or c.get("like_num") or c.get("likes") or 0
                formatted = f"[👍{likes}] {ctext[:240]}" if likes else ctext[:240]
                if formatted not in comments:
                    comments.append(formatted)
                if len(comments) >= 10:
                    break
            if len(comments) >= 10:
                break

    return title, body.strip(), comments, author, None, None, images


def _extract_from_link_tree_json(
    tree_json: dict[str, Any],
) -> tuple[str, str, list[str], str, str | None, str | None]:
    """Backward-compatible wrapper returning (title, body, comments, author, degraded_reason, api_message)."""
    title, body, comments, author, degraded, api_msg, _ = _extract_from_link_tree_json_with_images(tree_json)
    return title, body, comments, author, degraded, api_msg


def _extract_images_from_doc(
    doc: lxml.html.HtmlElement,
    base_url: str = "https://www.xiaoheihe.cn/",
) -> list[ArticleImageCandidate]:
    containers = doc.xpath(
        ".//article | .//main | "
        ".//*[contains(concat(' ', normalize-space(@class), ' '), ' post-content ') "
        "or contains(concat(' ', normalize-space(@class), ' '), ' article-content ') "
        "or contains(concat(' ', normalize-space(@class), ' '), ' link-content ')]"
    )
    if containers:
        container = containers[0]
    else:
        bodies = doc.xpath(".//body")
        container = bodies[0] if bodies else doc

    seen_keys: dict[str, int] = {}
    images: list[ArticleImageCandidate] = []
    for img in container.xpath(".//img"):
        # Skip comment-section images when scanning whole body
        if any(_SKIP_IMG_ANCESTOR_RE.search(anc.get("class") or "") for anc in img.iterancestors()):
            continue
        raw_url = ""
        for attr in ("data-original", "data-src", "src"):
            val = str(img.get(attr) or "").strip()
            if val and not val.lower().startswith("data:"):
                raw_url = val
                break
        if not raw_url:
            continue
        url = normalize_image_url(raw_url, base_url=base_url)
        caption = str(img.get("data-description") or img.get("alt") or "").strip()
        w = _safe_int(img.get("data-width") or img.get("width"))
        h = _safe_int(img.get("data-height") or img.get("height"))
        _register_image_candidate(url, caption, w, h, seen_keys, images)
    return images


def _extract_html_images(html: str, base_url: str = "https://www.xiaoheihe.cn/") -> list[ArticleImageCandidate]:
    """Extract deduplicated article images from rendered HTML as fallback."""
    doc = _parse_lxml_html(html)
    if doc is None:
        return []
    return _extract_images_from_doc(doc, base_url=base_url)


def _extract_from_collection_json(
    detail_json: dict[str, Any] | None,
    links_json: dict[str, Any] | None,
) -> tuple[str, str, str, list[ArticleImageCandidate]]:
    """Parse HeyBox `article_collection` JSON responses into title, formatted directory body, author, images."""
    detail = (detail_json or {}).get("result") if isinstance((detail_json or {}).get("result"), dict) else {}
    links_res = (links_json or {}).get("result") if isinstance((links_json or {}).get("result"), dict) else {}

    title = str(detail.get("title") or "").strip()
    if title and not title.startswith("小黑盒合集"):
        title = f"小黑盒合集：{title}"
    hb_info = detail.get("heybox_info") if isinstance(detail.get("heybox_info"), dict) else {}
    author = str(hb_info.get("username") or "").strip()
    count = detail.get("count")

    seen_keys: dict[str, int] = {}
    images: list[ArticleImageCandidate] = []
    cover_url = str(detail.get("image_url") or "").strip()
    if cover_url:
        _register_image_candidate(cover_url, title or "合集封面", 0, 0, seen_keys, images)

    lines: list[str] = []
    if count:
        lines.append(f"合集共收录 {count} 篇帖子：")
    desc = str(detail.get("description") or detail.get("desc") or "").strip()
    if desc:
        lines.append(desc)

    articles = links_res.get("articles") or links_res.get("links") or []
    if isinstance(articles, list):
        for idx, art in enumerate(articles[:50], start=1):
            if not isinstance(art, dict):
                continue
            art_title = str(art.get("title") or "").strip()
            art_id = str(art.get("linkid") or art.get("link_id") or "").strip()
            art_desc = str(art.get("description") or "").strip()
            topics = [
                str(t.get("name") or "").strip()
                for t in (art.get("topics") or [])
                if isinstance(t, dict) and t.get("name")
            ]
            topic_suffix = f"（{' / '.join(topics[:2])}）" if topics else ""
            link_url = f"https://www.xiaoheihe.cn/app/bbs/link/{art_id}" if art_id else ""
            if art_title:
                entry = f"{idx}. {art_title}{topic_suffix}"
                if link_url:
                    entry += f"\n   链接：{link_url}"
                if art_desc and art_desc != art_title:
                    entry += f"\n   简介：{art_desc[:160]}"
                lines.append(entry)

    return title, "\n".join(lines).strip(), author, images


def _parse_heybox_html_with_images(
    html: str,
    base_url: str = "https://www.xiaoheihe.cn/",
    *,
    extract_images: bool = True,
) -> tuple[str, str, list[str], bool, list[ArticleImageCandidate]]:
    """Single-pass lxml extraction of (title, body, hot_comments, hit_captcha, images) from HeyBox HTML."""
    doc = _parse_lxml_html(html)
    if doc is None:
        return "", "", [], False, []

    title = ""
    og_vals = doc.xpath(".//meta[@property='og:title']/@content")
    if og_vals and str(og_vals[0]).strip():
        title = str(og_vals[0]).strip()
    else:
        t_vals = doc.xpath(".//title/text()")
        if t_vals and str(t_vals[0]).strip():
            title = str(t_vals[0]).strip()

    # Strip <noscript> before extraction so Vue/SPA JS-required warnings are never mistaken for article body
    for ns in doc.xpath(".//noscript"):
        ns.drop_tree()

    images = _extract_images_from_doc(doc, base_url=base_url) if extract_images else []

    body = trafilatura.extract(doc, include_comments=False, favor_precision=False) or ""
    if len(body) < 40:
        p_nodes = doc.xpath(
            ".//p | .//*[contains(concat(' ', normalize-space(@class), ' '), ' post-content ') "
            "or contains(concat(' ', normalize-space(@class), ' '), ' article-content ')]"
        )
        paragraphs = [_elem_text(p, " ") for p in p_nodes]
        body = "\n".join(p for p in paragraphs if len(p) > 4)

    body_low = body.strip().lower()
    if any(hint in body_low for hint in _JS_SHELL_BOILERPLATE) and len(body.strip()) < 220:
        body = ""

    comments: list[str] = []
    comment_nodes = doc.xpath(
        ".//*[contains(@class, 'comment') or contains(@class, 'reply')]//p "
        "| .//*[contains(concat(' ', normalize-space(@class), ' '), ' comment-content ') "
        "or contains(concat(' ', normalize-space(@class), ' '), ' comment-text ')]"
    )
    for node in comment_nodes:
        txt = _elem_text(node, " ")
        if 4 <= len(txt) <= 240 and txt not in comments:
            comments.append(txt)
        if len(comments) >= 10:
            break

    # Check captcha hints on visible text only (after stripping scripts/styles) and only when body is short
    for noisy in doc.xpath(".//script | .//style"):
        noisy.drop_tree()
    visible_text = _elem_text(doc, " ")
    visible_low = visible_text.lower()
    has_hint = any(hint in visible_low or hint in visible_text for hint in _CAPTCHA_HINTS)
    hit_captcha = has_hint and len(body.strip()) < 120

    return title, body.strip(), comments, hit_captcha, images


def _parse_heybox_html(html: str) -> tuple[str, str, list[str], bool]:
    """Extract (title, body, hot_comments, hit_captcha) from HeyBox HTML."""
    title, body, comments, hit_captcha, _ = _parse_heybox_html_with_images(html, extract_images=False)
    return title, body, comments, hit_captcha


def _remap_body_image_markers(
    body: str,
    candidates: list[ArticleImageCandidate],
    stored_images: list[Any],
) -> str:
    """Keep inline [配图N] markers in sync with the final downloaded/kept image indices."""
    if not body or not candidates:
        return body
    stored_by_key = {
        normalize_image_dedupe_key(img.source_url): idx
        for idx, img in enumerate(stored_images, start=1)
        if getattr(img, "source_url", "")
    }
    old_to_new: dict[int, int] = {}
    for old_idx, cand in enumerate(candidates, start=1):
        norm = normalize_image_url(cand.url)
        if not norm:
            continue
        new_idx = stored_by_key.get(normalize_image_dedupe_key(norm))
        if new_idx is not None:
            old_to_new[old_idx] = new_idx

    def _repl(m: re.Match[str]) -> str:
        old_i = int(m.group(1))
        cap = m.group(2) or ""
        new_i = old_to_new.get(old_i)
        if new_i is None:
            return f"[图片说明{cap}]" if cap else ""
        return f"[配图{new_i}{cap}]"

    return re.sub(r"\[配图(\d+)(:[^\]]*)?\]", _repl, body)


def _clean_dom_inner_text(text: str) -> str:
    """Strip HeyBox H5 shell boilerplate from body.innerText."""
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    filtered = [ln for ln in lines if ln not in ("App 内打开", "小黑盒", "高能玩家聚集地", "打开看看", "打开小黑盒 App")]
    cleaned = "\n".join(filtered).strip()
    if any(h in cleaned for h in _EMPTY_SHELL_HINTS) and len(cleaned) < 80:
        return ""
    return cleaned


class HeyboxParser(BaseParser):
    """Parses HeyBox (小黑盒) shared web cards via HTTP fast path + Playwright JSON/DOM extraction."""

    source_type = SourceType.HEYBOX

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.HEYBOX
        return host_matches_domain(url or "", "xiaoheihe.cn", "heybox.cn")

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        raw_url = (data.raw_url or "").strip()
        url, link_id = canonicalize_heybox_url(raw_url)
        extra = data.extra_meta or {}
        card_title = extra.get("card_title") or ""
        card_desc = extra.get("card_description") or ""
        cookie_header = sanitize_header_value(ctx.cookies.get("heybox_cookie") or "")
        if cookie_header.lower().startswith("cookie:"):
            cookie_header = cookie_header.split(":", 1)[1].strip()

        headers = dict(_BROWSER_HEADERS)
        if cookie_header and host_matches_domain(url, "xiaoheihe.cn", "heybox.cn"):
            headers["Cookie"] = cookie_header

        title, body, comments, author = "", "", [], ""
        image_candidates: list[ArticleImageCandidate] = []
        hit_captcha = False
        degraded_reason: str | None = None
        api_message: str | None = None

        # Step 1: Fast HTTP Path (SSRF-safe & stream-capped; drops Cookie on cross-host redirects)
        if url:
            try:
                resp = await safe_http_get(
                    get_shared_http_client(),
                    url,
                    max_bytes=_MAX_HEYBOX_HTML_BYTES,
                    headers=headers,
                    drop_auth_on_cross_host=True,
                    timeout=15.0,
                )
                if resp.status_code == 200 and resp.content:
                    html_txt = resp.text
                    title, body, comments, hit_captcha, parsed_imgs = await asyncio.to_thread(
                        _parse_heybox_html_with_images,
                        html_txt,
                        url,
                    )
                    if len(body) >= 80 and not hit_captcha:
                        image_candidates = parsed_imgs
            except Exception as exc:
                logger.warning("HeyBox fast fetch error for %s: %s", url, exc)

        # Step 2: Lazy Playwright SPA render + official link/tree JSON interception
        if url and (len(body) < 80 or hit_captcha) and ctx.settings.enable_playwright:
            _pw_manager.idle_timeout_sec = ctx.settings.playwright_idle_timeout_sec
            rendered = await _pw_manager.fetch_heybox_page(url, cookie_header=cookie_header)
            if rendered is not None:
                if rendered.tree_json:
                    (
                        j_title,
                        j_body,
                        j_comments,
                        j_author,
                        j_degraded,
                        j_msg,
                        j_images,
                    ) = await asyncio.to_thread(_extract_from_link_tree_json_with_images, rendered.tree_json)
                    if j_degraded:
                        degraded_reason = j_degraded
                        api_message = j_msg
                        if j_degraded == "heybox_captcha_required":
                            hit_captcha = True
                    else:
                        title = j_title or title or rendered.page_title
                        body = j_body or body
                        comments = j_comments or comments
                        author = j_author or author
                        image_candidates = j_images or image_candidates
                        hit_captcha = False
                elif rendered.collection_detail_json or rendered.collection_links_json:
                    c_title, c_body, c_author, c_images = await asyncio.to_thread(
                        _extract_from_collection_json,
                        rendered.collection_detail_json,
                        rendered.collection_links_json,
                    )
                    title = c_title or title or rendered.page_title
                    body = c_body or body
                    author = c_author or author
                    image_candidates = c_images or image_candidates
                    hit_captcha = False

                # DOM backup if tree_json/collection_json didn't yield body/images and wasn't explicitly failed/captcha
                if len(body) < 40 and not image_candidates and not degraded_reason:
                    pw_title, pw_body, pw_comments, pw_captcha, dom_images = await asyncio.to_thread(
                        _parse_heybox_html_with_images,
                        rendered.html,
                        url,
                    )
                    dom_text = _clean_dom_inner_text(rendered.inner_text)
                    best_body = pw_body if len(pw_body) >= len(dom_text) else dom_text
                    if len(best_body) > len(body) or dom_images:
                        title = pw_title or rendered.page_title or title
                        body = best_body or body
                        comments = pw_comments or comments
                        image_candidates = dom_images or image_candidates
                        hit_captcha = pw_captcha

        # Step 3: Download & compress article images locally (NEVER send heybox_cookie to image CDNs!)
        stored_images = []
        thumb_rel: str | None = None
        if image_candidates and not hit_captcha and not degraded_reason and ctx.max_article_images > 0:
            img_headers = dict(_BROWSER_HEADERS)
            img_headers["Referer"] = "https://www.xiaoheihe.cn/"
            stored_images, thumb_rel = await download_and_store_article_images(
                candidates=image_candidates,
                item_id=data.item_id,
                media_root=ctx.media_root,
                headers=img_headers,
                max_images=ctx.max_article_images,
            )
            if body and image_candidates:
                body = _remap_body_image_markers(body, image_candidates, stored_images)

        final_title = title or card_title or "小黑盒帖子"
        sections = [f"帖子标题：{final_title}", f"原帖链接：{url}"]
        if author:
            sections.append(f"作者：{author}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")

        if (len(body) >= 20 or stored_images) and not hit_captcha and not degraded_reason:
            if body:
                sections.append(f"帖子正文：\n{body[:15000]}")
            if stored_images:
                sections.append(
                    f"【文章配图说明】已提取并附带 {len(stored_images)} 张压缩配图"
                    f"（对应正文中的 [配图1]~[配图{len(stored_images)}]），"
                    "请结合图片中的文字、数值、界面截图与正文一并总结。"
                )
        else:
            degraded_reason = degraded_reason or (
                "heybox_captcha_required" if hit_captcha else "heybox_content_unavailable"
            )
            reason_line = f"小黑盒接口提示：{api_message}\n" if api_message else ""
            fallback_text = card_desc or data.raw_text or "未能获取完整正文。"
            sections.append(
                f"【降级摘要依据】{reason_line}"
                f"卡片简介/原始输入：\n{fallback_text}\n"
                "提示：若目标帖子需要登录或触发小黑盒安全验证，请在「设置」页填入你的小黑盒 Cookie 后点击重试，或直接截图投递。"
            )

        if comments:
            sections.append("评论区热评：\n" + "\n".join(f"- {c}" for c in comments[:10]))

        gallery_meta = [img.to_gallery_entry() for img in stored_images]
        snapshot_rel = await save_offline_snapshot(
            item_id=data.item_id,
            media_root=ctx.media_root,
            source_type=self.source_type,
            original_url=url,
            title=final_title,
            author=author,
            body_text=body if not hit_captcha else "",
            comments=comments,
            gallery=gallery_meta,
            extra={"link_id": link_id},
        )

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            images=[img.to_attachment() for img in stored_images],
            meta={
                "link_id": link_id,
                "url": raw_url or url,
                "canonical_url": url,
                "author": author,
                "hot_comments_count": len(comments),
                "hit_captcha": hit_captcha,
                "api_message": api_message,
                "gallery": gallery_meta,
                "images_count": len(stored_images),
                "images_total_found": len(image_candidates),
                "snapshot_path": snapshot_rel,
            },
            degraded_reason=degraded_reason,
        )
