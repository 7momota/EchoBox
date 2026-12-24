from __future__ import annotations

import asyncio
import json
import logging
import re

import lxml.html
import trafilatura

from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    ResponseTooLargeError,
    UnsafeUrlError,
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
    normalize_image_dedupe_key,
    normalize_image_url,
)
from app.parsers.snapshot_utils import save_offline_snapshot

logger = logging.getLogger(__name__)

_ZHIHU_ANS_RE = re.compile(r"/question/(\d+)/answer/(\d+)")
_ZHIHU_ARTICLE_RE = re.compile(r"zhuanlan\.zhihu\.com/p/(\d+)")
_MAX_ZHIHU_BYTES = 10 * 1024 * 1024

_ZHIHU_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://www.zhihu.com/",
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


def _extract_rich_node_and_images(
    root: lxml.html.HtmlElement,
    base_url: str,
) -> tuple[str, list[ArticleImageCandidate]]:
    images: list[ArticleImageCandidate] = []
    seen: set[str] = set()
    for img in list(root.xpath(".//img" if root.tag != "img" else ".")):
        raw = str(
            img.get("data-original")
            or img.get("data-actualsrc")
            or img.get("data-src")
            or img.get("src")
            or ""
        ).strip()
        if not raw or raw.startswith("data:"):
            if img is root:
                return "", images
            _replace_element_with_text(img, "")
            continue
        norm = normalize_image_url(raw, base_url=base_url)
        if not norm or is_decorative_image_url(norm):
            if img is root:
                return "", images
            _replace_element_with_text(img, "")
            continue
        key = normalize_image_dedupe_key(norm)
        if key not in seen:
            seen.add(key)
            cap = str(img.get("alt") or "").strip()[:120]
            images.append(ArticleImageCandidate(url=norm, caption=cap))
            idx = len(images)
            marker = f"\n[配图{idx}: {cap}]\n" if cap else f"\n[配图{idx}]\n"
            if img is root:
                return marker.strip(), images
            _replace_element_with_text(img, marker)
        else:
            if img is root:
                return "", images
            _replace_element_with_text(img, "")
    for noisy in root.xpath(".//script | .//style | .//noscript"):
        noisy.drop_tree()
    text = _elem_text(root, "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip(), images


def _extract_rich_html_and_images(html_fragment: str, base_url: str) -> tuple[str, list[ArticleImageCandidate]]:
    doc = _parse_lxml_html(html_fragment or "")
    if doc is None:
        return "", []
    return _extract_rich_node_and_images(doc, base_url)


def extract_zhihu_from_html(
    html_text: str,
    final_url: str,
) -> tuple[str, str, str, int, list[ArticleImageCandidate], bool]:
    """Parse Zhihu answer or Zhuanlan article HTML (js-initialData + single-pass lxml DOM fallback)."""
    doc = _parse_lxml_html(html_text or "")
    if doc is None:
        return "", "", "", 0, [], False

    title = ""
    body = ""
    author = ""
    voteups = 0
    images: list[ArticleImageCandidate] = []

    # 1. Try <script id="js-initialData" type="text/json">
    script_nodes = doc.xpath(".//script[@id='js-initialData']")
    if script_nodes:
        raw_json = script_nodes[0].text or script_nodes[0].text_content() or ""
        if raw_json.strip():
            try:
                init_data = json.loads(raw_json)
                entities = (
                    ((init_data.get("initialState") or {}).get("entities") or {})
                    if isinstance(init_data, dict)
                    else {}
                )
                ans_m = _ZHIHU_ANS_RE.search(final_url)
                art_m = _ZHIHU_ARTICLE_RE.search(final_url)

                if ans_m:
                    aid = ans_m.group(2)
                    ans_map = entities.get("answers") or {}
                    ans = ans_map.get(aid) or (next(iter(ans_map.values())) if ans_map else None)
                    if isinstance(ans, dict):
                        q = ans.get("question") if isinstance(ans.get("question"), dict) else {}
                        title = str(q.get("title") or "").strip()
                        author = str((ans.get("author") or {}).get("name") or "").strip()
                        voteups = int(ans.get("voteupCount") or ans.get("voteup_count") or 0)
                        body, images = _extract_rich_html_and_images(str(ans.get("content") or ""), final_url)
                elif art_m:
                    pid = art_m.group(1)
                    art_map = entities.get("articles") or {}
                    art = art_map.get(pid) or (next(iter(art_map.values())) if art_map else None)
                    if isinstance(art, dict):
                        title = str(art.get("title") or "").strip()
                        author = str((art.get("author") or {}).get("name") or "").strip()
                        voteups = int(art.get("voteupCount") or art.get("voteup_count") or 0)
                        body, images = _extract_rich_html_and_images(str(art.get("content") or ""), final_url)
            except Exception:
                pass

    # 2. DOM selectors fallback (single-pass lxml, zero HTML re-serialization)
    if not title:
        h1_nodes = doc.xpath(
            ".//h1[contains(concat(' ', normalize-space(@class), ' '), ' QuestionHeader-title ') "
            "or contains(concat(' ', normalize-space(@class), ' '), ' Post-Title ')]"
        )
        if h1_nodes:
            title = _elem_text(h1_nodes[0], " ")
        if not title:
            og_vals = doc.xpath(".//meta[@property='og:title']/@content")
            if og_vals and str(og_vals[0]).strip():
                title = str(og_vals[0]).strip()
        if not title:
            t_vals = doc.xpath(".//title/text()")
            if t_vals and str(t_vals[0]).strip():
                title = str(t_vals[0]).replace(" - 知乎", "").strip()

    if len(body) < 40:
        rich_nodes = doc.xpath(
            ".//*[contains(concat(' ', normalize-space(@class), ' '), ' RichContent-inner ')]"
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' RichText ')] "
            "| .//*[contains(concat(' ', normalize-space(@class), ' '), ' Post-RichTextContainer ')]"
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' RichText ')] "
            "| .//article"
        )
        if rich_nodes:
            body, imgs2 = _extract_rich_node_and_images(rich_nodes[0], final_url)
            if imgs2 and not images:
                images = imgs2
    if len(body) < 40:
        body = trafilatura.extract(doc, include_links=False) or body

    hit_login = False
    if len(body.strip()) < 40 and not images:
        for noisy in doc.xpath(".//script | .//style | .//noscript"):
            noisy.drop_tree()
        vis = _elem_text(doc, " ")
        if any(k in vis for k in ("登录知乎", "安全验证", "请求存在异常", "验证码")):
            hit_login = True

    return title, body.strip(), author, voteups, images, hit_login


class ZhihuParser(BaseParser):
    """Zhihu (知乎回答 / 专栏文章) 解析器：支持 API v4、js-initialData、多图 Vision 与离线快照。"""

    source_type = SourceType.ZHIHU

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.ZHIHU
        return host_matches_domain(url or "", "zhihu.com")

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        url = (data.raw_url or "").strip()
        extra = data.extra_meta or {}
        card_title = str(extra.get("card_title") or "").strip()
        cookie_header = sanitize_header_value(ctx.cookies.get("zhihu_cookie") or "")
        if cookie_header.lower().startswith("cookie:"):
            cookie_header = cookie_header.split(":", 1)[1].strip()

        req_headers = dict(_ZHIHU_HEADERS)
        if cookie_header and host_matches_domain(url, "zhihu.com"):
            req_headers["Cookie"] = cookie_header

        final_url = url
        title, body, author = "", "", ""
        voteups = 0
        image_candidates: list[ArticleImageCandidate] = []
        hit_login = False
        degraded_reason: str | None = None

        # Step 1: Fast Zhihu public JSON API for answers / articles
        ans_m = _ZHIHU_ANS_RE.search(url)
        art_m = _ZHIHU_ARTICLE_RE.search(url)
        if ans_m or art_m:
            try:
                api_url = (
                    f"https://www.zhihu.com/api/v4/answers/{ans_m.group(2)}"
                    "?include=content,voteup_count,author.name,question.title"
                    if ans_m
                    else f"https://zhuanlan.zhihu.com/api/articles/{art_m.group(1)}"
                )
                resp = await safe_http_get(
                    get_shared_http_client(),
                    api_url,
                    max_bytes=_MAX_ZHIHU_BYTES,
                    headers=req_headers,
                    drop_auth_on_cross_host=True,
                    timeout=15.0,
                )
                if resp.status_code == 200 and resp.content:
                    payload = json.loads(resp.text)
                    if isinstance(payload, dict) and payload.get("content"):
                        q_info = payload.get("question") if isinstance(payload.get("question"), dict) else {}
                        title = str(payload.get("title") or q_info.get("title") or "").strip()
                        author = str((payload.get("author") or {}).get("name") or "").strip()
                        voteups = int(payload.get("voteup_count") or 0)
                        body, image_candidates = await asyncio.to_thread(
                            _extract_rich_html_and_images, str(payload["content"]), url
                        )
            except Exception as exc:
                logger.debug("Zhihu API fast path skipped for %s: %s", url, exc)

        # Step 2: HTML fetch fallback
        if url and len(body) < 40:
            try:
                resp = await safe_http_get(
                    get_shared_http_client(),
                    url,
                    max_bytes=_MAX_ZHIHU_BYTES,
                    headers=req_headers,
                    drop_auth_on_cross_host=True,
                    timeout=18.0,
                )
                final_url = resp.url or url
                if resp.status_code == 200 and resp.content:
                    h_title, h_body, h_author, h_votes, h_imgs, hit_login = await asyncio.to_thread(
                        extract_zhihu_from_html, resp.text, final_url
                    )
                    if len(h_body) > len(body) or h_imgs:
                        title = h_title or title
                        body = h_body or body
                        author = h_author or author
                        voteups = h_votes or voteups
                        image_candidates = h_imgs or image_candidates
                elif resp.status_code in (401, 403):
                    hit_login = True
                    degraded_reason = f"zhihu_http_{resp.status_code}"
                else:
                    degraded_reason = f"zhihu_http_{resp.status_code}"
            except UnsafeUrlError:
                degraded_reason = "web_unsafe_url"
            except ResponseTooLargeError:
                degraded_reason = "web_response_too_large"
            except Exception as exc:
                logger.warning("ZhihuParser fetch failed for %s: %s", url, exc)
                degraded_reason = "zhihu_fetch_error"

        # Step 3: Optional Playwright fallback when login/anti-bot wall blocks HTTP
        if (
            final_url
            and len(body) < 40
            and not image_candidates
            and ctx.settings.enable_playwright
            and degraded_reason not in ("web_unsafe_url", "web_response_too_large")
        ):
            try:
                from app.parsers.heybox_parser import _pw_manager

                _pw_manager.idle_timeout_sec = ctx.settings.playwright_idle_timeout_sec
                rendered_html = await _pw_manager.fetch_rendered_html(
                    final_url,
                    cookie_header=cookie_header,
                    cookie_domain=".zhihu.com",
                )
                if rendered_html:
                    p_t, p_b, p_a, p_v, p_imgs, p_login = await asyncio.to_thread(
                        extract_zhihu_from_html, rendered_html, final_url
                    )
                    if len(p_b) > len(body) or p_imgs:
                        title = p_t or title
                        body = p_b or body
                        author = p_a or author
                        voteups = p_v or voteups
                        image_candidates = p_imgs or image_candidates
                        hit_login = p_login
                        degraded_reason = None
            except Exception as exc:
                logger.debug("Zhihu Playwright fallback skipped: %s", exc)

        stored_images = []
        thumb_rel: str | None = None
        if image_candidates and ctx.max_article_images > 0:
            stored_images, thumb_rel = await download_and_store_article_images(
                candidates=image_candidates,
                item_id=data.item_id,
                media_root=ctx.media_root,
                headers={"Referer": "https://www.zhihu.com/"},
                max_images=ctx.max_article_images,
            )

        if len(body.strip()) < 30 and not stored_images:
            degraded_reason = degraded_reason or ("zhihu_login_required" if hit_login else "zhihu_content_unavailable")
            body = data.raw_text or "未能抓取完整知乎正文（触发知乎登录墙或反爬，建议在设置中同步知乎 Cookie 后重试）。"

        final_title = title or card_title or "知乎回答/文章"
        gallery_meta = [img.to_gallery_entry() for img in stored_images]
        snapshot_rel = await save_offline_snapshot(
            item_id=data.item_id,
            media_root=ctx.media_root,
            source_type=self.source_type,
            original_url=final_url,
            title=final_title,
            author=author,
            body_text=body,
            gallery=gallery_meta,
            extra={"voteups": voteups},
        )

        sections = [f"知乎标题：{final_title}", f"原链接：{final_url}"]
        meta_parts = []
        if author:
            meta_parts.append(f"作者：{author}")
        if voteups:
            meta_parts.append(f"赞同：{voteups}")
        if meta_parts:
            sections.append(" | ".join(meta_parts))
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if body:
            sections.append(f"正文内容：\n{body[:16000]}")
        if stored_images:
            sections.append(
                f"【文章配图说明】已提取并附带 {len(stored_images)} 张知乎配图，请结合图片中的图表数据与正文一并总结。"
            )

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            images=[img.to_attachment() for img in stored_images],
            meta={
                "url": final_url,
                "author": author,
                "voteups": voteups,
                "gallery": gallery_meta,
                "images_count": len(stored_images),
                "images_total_found": len(image_candidates),
                "snapshot_path": snapshot_rel,
            },
            degraded_reason=degraded_reason,
        )
