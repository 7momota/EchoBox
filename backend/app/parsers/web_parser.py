from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import urllib.parse

import httpx
import lxml.html
from PIL import Image, UnidentifiedImageError
import trafilatura

from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    ResponseTooLargeError,
    UnsafeUrlError,
    host_matches_domain,
    safe_http_get,
)
from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext
from app.parsers.image_parser import ImageParser
from app.parsers.media_utils import (
    ArticleImageCandidate,
    download_and_store_article_images,
    is_decorative_image_url,
    is_tiny_dimensions,
    normalize_image_dedupe_key,
    normalize_image_url,
)
from app.parsers.snapshot_utils import save_offline_snapshot

logger = logging.getLogger(__name__)

MAX_WEB_DOWNLOAD_BYTES = 12 * 1024 * 1024  # 12 MB (also covers direct image URLs)
_WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_BINARY_CT_PREFIXES = ("application/pdf", "application/zip", "application/octet-stream", "video/", "audio/")
_META_CHARSET_RE = re.compile(rb'charset=["\']?\s*([a-zA-Z0-9._-]+)', re.IGNORECASE)
_WECHAT_CAPTCHA_HINTS = ("环境异常", "wappoc_appmsgcaptcha", "完成验证后即可继续访问")
_WECHAT_DELETED_HINTS = (
    "此内容因违规无法查看",
    "该内容已被发布者删除",
    "该公众号已被封禁",
    "此内容发送失败无法查看",
    "该内容暂时无法查看",
)
_WX_JS_TITLE_RE = re.compile(
    r"""(?:var\s+|window\.)msg_title\s*=\s*(?:htmlDecode\(\s*)?(['"])(.*?)\1""",
    re.DOTALL,
)
_WX_JS_DESC_RE = re.compile(
    r"""(?:var\s+|window\.)msg_desc\s*=\s*(?:htmlDecode\(\s*)?(['"])(.*?)\1""",
    re.DOTALL,
)
_WX_JS_NICKNAME_RE = re.compile(
    r"""(?:var\s+|window\.)nickname\s*=\s*(?:htmlDecode\(\s*)?(['"])(.*?)\1""",
    re.DOTALL,
)
_WX_PIC_LIST_RE = re.compile(r"""picture_page_info_list\s*=\s*\[(.*?)\]\s*;""", re.DOTALL)
_WX_CDN_URL_RE = re.compile(r"""cdn_url\s*:\s*(['"])(https?:[^'"]+)\1""")


def _decode_html_bytes(raw_bytes: bytes, content_type: str = "") -> str:
    ct_low = (content_type or "").lower()
    if "charset=" in ct_low:
        enc = ct_low.split("charset=", 1)[1].split(";", 1)[0].strip().strip("\"'")
        if enc:
            try:
                return raw_bytes.decode(enc, errors="replace")
            except LookupError:
                pass
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        pass
    m = _META_CHARSET_RE.search(raw_bytes[:4096])
    if m:
        enc = m.group(1).decode("ascii", errors="ignore").strip()
        if enc:
            try:
                return raw_bytes.decode(enc, errors="replace")
            except LookupError:
                pass
    for fallback_enc in ("gb18030", "utf-8"):
        try:
            return raw_bytes.decode(fallback_enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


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


def _unescape_wx_js(raw: str) -> str:
    cleaned = (
        raw.replace("\\x26", "&")
        .replace("\\/", "/")
        .replace("\\n", "\n")
        .replace("\\r", "")
        .replace("\\'", "'")
        .replace('\\"', '"')
    )
    return html_lib.unescape(cleaned).strip()


def _prefer_wechat_webp_url(url: str) -> tuple[str, str]:
    """Rewrite mmbiz.qpic.cn image URLs to request lightweight tp=webp while retaining original fallback."""
    if not host_matches_domain(url, "mmbiz.qpic.cn"):
        return url, ""
    parsed = urllib.parse.urlparse(url)
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    for k, v in pairs:
        if k.lower() == "tp" and v.lower() == "webp":
            return url, ""
    new_pairs = [(k, v) for k, v in pairs if k.lower() != "tp"]
    new_pairs.append(("tp", "webp"))
    webp_url = urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(new_pairs)))
    return webp_url, url


def _extract_wechat_inline_js_fallback(
    html_text: str,
    base_url: str,
    seen_keys: set[str],
    existing_count: int,
) -> tuple[str, str, str, list[ArticleImageCandidate]]:
    js_title = ""
    js_author = ""
    js_desc = ""
    extra_imgs: list[ArticleImageCandidate] = []

    m_title = _WX_JS_TITLE_RE.search(html_text)
    if m_title:
        js_title = _unescape_wx_js(m_title.group(2))
    m_nick = _WX_JS_NICKNAME_RE.search(html_text)
    if m_nick:
        js_author = _unescape_wx_js(m_nick.group(2))
    m_desc = _WX_JS_DESC_RE.search(html_text)
    if m_desc:
        js_desc = _unescape_wx_js(m_desc.group(2))

    m_pics = _WX_PIC_LIST_RE.search(html_text)
    if m_pics and existing_count < 12:
        for m_url in _WX_CDN_URL_RE.finditer(m_pics.group(1)):
            raw_u = _unescape_wx_js(m_url.group(2))
            norm = normalize_image_url(raw_u, base_url=base_url)
            if not norm or is_decorative_image_url(norm):
                continue
            key = normalize_image_dedupe_key(norm)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            pref_url, fb_url = _prefer_wechat_webp_url(norm)
            extra_imgs.append(ArticleImageCandidate(url=pref_url, fallback_url=fb_url))
            if existing_count + len(extra_imgs) >= 12:
                break

    return js_title, js_author, js_desc, extra_imgs


def _extract_html_sync(
    html_text: str,
    final_url: str,
    is_wechat_mp: bool,
    initial_title: str,
) -> tuple[str, str, str, list[ArticleImageCandidate], str | None]:
    doc = _parse_lxml_html(html_text)
    title = initial_title
    body = ""
    author = ""
    candidates: list[ArticleImageCandidate] = []
    wechat_degraded: str | None = None

    if doc is not None:
        candidates = WebParser._extract_article_images(
            doc,
            base_url=final_url,
            is_wechat_mp=is_wechat_mp,
        )
        has_js_content_node = False
        if is_wechat_mp:
            t_nodes = doc.xpath(".//*[@id='activity-name']")
            if t_nodes:
                t_val = _elem_text(t_nodes[0], " ")
                if t_val:
                    title = t_val
            a_nodes = doc.xpath(".//*[@id='js_name']")
            if a_nodes:
                a_val = _elem_text(a_nodes[0], " ")
                if a_val:
                    author = a_val
            c_nodes = doc.xpath(".//*[@id='js_content']")
            if c_nodes:
                has_js_content_node = True
                content_node = c_nodes[0]
                for noisy in content_node.xpath(".//script | .//style | .//noscript"):
                    noisy.drop_tree()
                body = _elem_text(content_node, "\n")

        if not title:
            og_vals = doc.xpath(".//meta[@property='og:title']/@content")
            if og_vals and str(og_vals[0]).strip():
                title = str(og_vals[0]).strip()
            else:
                t_vals = doc.xpath(".//title/text()")
                if t_vals and str(t_vals[0]).strip():
                    title = str(t_vals[0]).strip()
    else:
        has_js_content_node = False

    js_imgs: list[ArticleImageCandidate] = []
    if is_wechat_mp and (not title or not author or len(body.strip()) < 40 or not candidates):
        seen_keys = {normalize_image_dedupe_key(c.url) for c in candidates}
        js_title, js_author, js_desc, js_imgs = _extract_wechat_inline_js_fallback(
            html_text,
            base_url=final_url,
            seen_keys=seen_keys,
            existing_count=len(candidates),
        )
        if not title and js_title:
            title = js_title
        if not author and js_author:
            author = js_author
        if len(body.strip()) < 40 and js_desc:
            body = js_desc
        if js_imgs:
            candidates.extend(js_imgs)

    has_real_wechat_media = bool(js_imgs) or (has_js_content_node and bool(candidates))
    if is_wechat_mp and len(body.strip()) < 40 and not has_real_wechat_media:
        if any(hint in html_text for hint in _WECHAT_CAPTCHA_HINTS):
            wechat_degraded = "wechat_mp_captcha"
        elif any(hint in html_text for hint in _WECHAT_DELETED_HINTS):
            wechat_degraded = "wechat_mp_deleted"

    if wechat_degraded:
        candidates = []
    elif len(body.strip()) < 40:
        extracted = trafilatura.extract(doc if doc is not None else html_text, include_links=False)
        if extracted:
            body = extracted

    return title, author, body, candidates, wechat_degraded


def _extract_html_bytes_sync(
    raw_bytes: bytes,
    content_type: str,
    final_url: str,
    is_wechat_mp: bool,
    initial_title: str,
) -> tuple[str, str, str, list[ArticleImageCandidate], str | None]:
    html_text = _decode_html_bytes(raw_bytes, content_type)
    return _extract_html_sync(html_text, final_url, is_wechat_mp, initial_title)


class WebParser(BaseParser):
    """Generic web article & WeChat Official Account extractor with SSRF & stream protection."""

    source_type = SourceType.WEB

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type and explicit_source_type != SourceType.WEB:
            return False
        return bool(url)

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        url = (data.raw_url or "").strip()
        extra = data.extra_meta or {}
        card_title = extra.get("card_title") or ""
        card_desc = extra.get("card_description") or ""
        domain = urllib.parse.urlparse(url).netloc if url else ""

        title = card_title
        body = ""
        author = ""
        is_wechat_mp = host_matches_domain(url, "mp.weixin.qq.com")
        final_url = url
        image_candidates: list[ArticleImageCandidate] = []
        degraded_reason: str | None = None

        if url:
            try:
                req_headers = dict(_WEB_HEADERS)
                if host_matches_domain(url, "max-c.com", "xiaoheihe.cn"):
                    req_headers["Referer"] = "https://www.xiaoheihe.cn/"
                elif is_wechat_mp:
                    req_headers["Referer"] = "https://mp.weixin.qq.com/"
                resp = await safe_http_get(
                    get_shared_http_client(),
                    url,
                    max_bytes=MAX_WEB_DOWNLOAD_BYTES,
                    headers=req_headers,
                    timeout=18.0,
                )
                final_url = resp.url or url
                domain = urllib.parse.urlparse(final_url).netloc or domain
                # Re-check WeChat MP after short-link redirects!
                is_wechat_mp = host_matches_domain(final_url, "mp.weixin.qq.com")
                ct = (resp.headers.get("content-type") or "").lower()

                if resp.status_code == 200 and ct.startswith("image/") and "svg" not in ct and resp.content:
                    # Direct image URL (e.g. .webp / .png / .jpg) -> route directly to Vision pipeline
                    img_parser = ImageParser()
                    try:
                        rel_media, rel_thumb, img_b64, size_bytes, width, height = await asyncio.to_thread(
                            img_parser._save_and_compress,
                            resp.content,
                            data.item_id,
                            ctx.media_root,
                            data.media_path,
                        )
                    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError):
                        degraded_reason = "image_invalid"
                    else:
                        note_lines = [f"图片链接：{final_url}"]
                        if data.user_note:
                            note_lines.append(f"用户批注：{data.user_note}")
                        else:
                            note_lines.append("请仔细识别并结构化总结这张图片中的所有关键文字与信息。")
                        return ParsedContent(
                            source_type=SourceType.IMAGE,
                            title=data.user_note[:36] if data.user_note else (card_title or "网络图片情报"),
                            content="\n".join(note_lines),
                            meta={
                                "domain": domain,
                                "url": final_url,
                                "width": width,
                                "height": height,
                                "format": "webp",
                                "size_bytes": size_bytes,
                            },
                            media_path=rel_media,
                            thumb_path=rel_thumb,
                            image_base64=img_b64,
                            image_mime="image/webp",
                        )
                elif resp.status_code == 200 and any(ct.startswith(p) for p in _BINARY_CT_PREFIXES):
                    degraded_reason = "web_binary_unsupported"
                elif resp.status_code == 200 and resp.content:
                    title, author, body, image_candidates, wx_degraded = await asyncio.to_thread(
                        _extract_html_bytes_sync,
                        resp.content,
                        ct,
                        final_url,
                        is_wechat_mp,
                        title,
                    )
                    if wx_degraded:
                        degraded_reason = wx_degraded
                else:
                    degraded_reason = f"web_http_{resp.status_code}"
            except UnsafeUrlError as exc:
                logger.warning("WebParser blocked unsafe URL %s: %s", url, exc)
                degraded_reason = "web_unsafe_url"
            except ResponseTooLargeError:
                degraded_reason = "web_response_too_large"
            except Exception as exc:
                logger.warning("WebParser failed for %s: %s", url, exc)
                degraded_reason = "web_fetch_error"

        stored_images = []
        thumb_rel: str | None = None
        if image_candidates and not degraded_reason and ctx.max_article_images > 0:
            img_headers = dict(_WEB_HEADERS)
            if is_wechat_mp:
                img_headers["Referer"] = "https://mp.weixin.qq.com/"
            elif final_url:
                try:
                    # Percent-encode Unicode URLs cleanly to valid ASCII Referer header
                    img_headers["Referer"] = str(httpx.URL(final_url))
                except Exception:
                    pass
            stored_images, thumb_rel = await download_and_store_article_images(
                candidates=image_candidates,
                item_id=data.item_id,
                media_root=ctx.media_root,
                headers=img_headers,
                max_images=ctx.max_article_images,
            )

        if len(body.strip()) < 40 and not stored_images:
            degraded_reason = degraded_reason or "web_content_restricted"
            body = card_desc or data.raw_text or "未能抓取完整网页正文（目标站点可能存在登录墙或反爬）。"

        final_title = title or domain or "网页链接"
        gallery_meta = [img.to_gallery_entry() for img in stored_images]
        snapshot_rel = (
            await save_offline_snapshot(
                item_id=data.item_id,
                media_root=ctx.media_root,
                source_type=self.source_type,
                original_url=final_url,
                title=final_title,
                author=author,
                body_text=body,
                gallery=gallery_meta,
                extra={"domain": domain, "is_wechat_mp": is_wechat_mp},
            )
            if (not degraded_reason or stored_images)
            else None
        )
        sections = [f"网页标题：{final_title}", f"链接地址：{final_url}"]
        if author:
            sections.append(f"公众号/作者：{author}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if body.strip():
            sections.append(f"正文内容：\n{body[:16000]}")
        if stored_images:
            sections.append(
                f"【文章配图说明】已提取并附带 {len(stored_images)} 张文章配图，请结合图片中的文字、图表与正文一并总结。"
            )

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            images=[img.to_attachment() for img in stored_images],
            meta={
                "domain": domain,
                "url": final_url,
                "author": author,
                "is_wechat_mp": is_wechat_mp,
                "gallery": gallery_meta,
                "images_count": len(stored_images),
                "images_total_found": len(image_candidates),
                "snapshot_path": snapshot_rel,
            },
            degraded_reason=degraded_reason,
        )

    @staticmethod
    def _extract_article_images(
        doc: lxml.html.HtmlElement,
        base_url: str,
        is_wechat_mp: bool = False,
    ) -> list[ArticleImageCandidate]:
        candidates: list[ArticleImageCandidate] = []
        seen_keys: set[str] = set()
        if is_wechat_mp:
            matches = doc.xpath(".//*[@id='js_content']")
        else:
            matches = doc.xpath(
                ".//article | .//main | "
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' article-content ') "
                "or contains(concat(' ', normalize-space(@class), ' '), ' post-content ') "
                "or contains(concat(' ', normalize-space(@class), ' '), ' rich_media_content ')]"
            )
        container = matches[0] if matches else None
        used_body_fallback = container is None
        if used_body_fallback:
            bodies = doc.xpath(".//body")
            container = bodies[0] if bodies else doc

        def _parse_int(val: object) -> int:
            try:
                return int(float(str(val).replace("px", "").strip()))
            except (TypeError, ValueError):
                return 0

        if container is not None:
            for img in container.xpath(".//img"):
                if used_body_fallback and any(
                    anc.tag in ("nav", "header", "footer", "aside") for anc in img.iterancestors()
                ):
                    continue
                raw = ""
                for attr in ("data-original", "data-src", "src"):
                    v = str(img.get(attr) or "").strip()
                    if v and not v.lower().startswith("data:"):
                        raw = v
                        break
                norm = normalize_image_url(raw, base_url=base_url)
                if not norm or is_decorative_image_url(norm):
                    continue
                w = _parse_int(img.get("data-w") or img.get("width"))
                h = _parse_int(img.get("data-h") or img.get("height"))
                raw_ratio = str(img.get("data-ratio") or "").strip()
                if raw_ratio and ((w > 0 and h <= 0) or (h > 0 and w <= 0)):
                    try:
                        ratio = float(raw_ratio)
                        if ratio > 0:
                            if w > 0 and h <= 0:
                                h = max(1, int(round(w * ratio)))
                            elif h > 0 and w <= 0:
                                w = max(1, int(round(h / ratio)))
                    except (TypeError, ValueError):
                        pass
                if is_tiny_dimensions(w, h):
                    continue
                key = normalize_image_dedupe_key(norm)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                cap = str(img.get("alt") or img.get("title") or "").strip()
                pref_url, fb_url = _prefer_wechat_webp_url(norm)
                candidates.append(
                    ArticleImageCandidate(url=pref_url, caption=cap, width=w, height=h, fallback_url=fb_url)
                )
                if len(candidates) >= 12:
                    break
        if not candidates:
            og_imgs = doc.xpath(".//meta[@property='og:image']/@content")
            if og_imgs:
                norm = normalize_image_url(str(og_imgs[0]), base_url=base_url)
                if norm and not is_decorative_image_url(norm):
                    pref_url, fb_url = _prefer_wechat_webp_url(norm)
                    candidates.append(ArticleImageCandidate(url=pref_url, fallback_url=fb_url))
        return candidates
