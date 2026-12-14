from __future__ import annotations

import asyncio
import base64
import logging
import urllib.parse

import httpx
from bs4 import BeautifulSoup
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


def _extract_html_sync(
    html_text: str,
    final_url: str,
    is_wechat_mp: bool,
    initial_title: str,
) -> tuple[str, str, str, list[ArticleImageCandidate]]:
    soup = BeautifulSoup(html_text, "lxml")
    title = initial_title
    body = ""
    author = ""
    if is_wechat_mp:
        t_node = soup.select_one("#activity-name")
        if t_node and t_node.get_text(strip=True):
            title = t_node.get_text(" ", strip=True)
        a_node = soup.select_one("#js_name")
        if a_node and a_node.get_text(strip=True):
            author = a_node.get_text(" ", strip=True)
        content_node = soup.select_one("#js_content")
        if content_node:
            # Strip hidden CSS/JS blocks before extracting visible text
            for noisy in content_node.find_all(["script", "style", "noscript"]):
                noisy.decompose()
            body = content_node.get_text("\n", strip=True)
    if not title:
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and og.get("content"):
            title = str(og["content"]).strip()
        elif soup.title and soup.title.string:
            title = soup.title.string.strip()
    if len(body.strip()) < 40:
        body = trafilatura.extract(html_text, include_links=False) or body
    candidates = WebParser._extract_article_images(
        soup,
        base_url=final_url,
        is_wechat_mp=is_wechat_mp,
    )
    return title, author, body, candidates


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
                        rel_media, rel_thumb, webp_bytes, width, height = await asyncio.to_thread(
                            img_parser._save_and_compress,
                            resp.content,
                            data.item_id,
                            ctx.media_root,
                            data.media_path,
                        )
                    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError):
                        degraded_reason = "image_invalid"
                    else:
                        img_b64 = base64.b64encode(webp_bytes).decode("ascii")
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
                                "size_bytes": len(webp_bytes),
                            },
                            media_path=rel_media,
                            thumb_path=rel_thumb,
                            image_base64=img_b64,
                            image_mime="image/webp",
                        )
                elif resp.status_code == 200 and any(ct.startswith(p) for p in _BINARY_CT_PREFIXES):
                    degraded_reason = "web_binary_unsupported"
                elif resp.status_code == 200 and resp.content:
                    title, author, body, image_candidates = await asyncio.to_thread(
                        _extract_html_sync,
                        resp.text,
                        final_url,
                        is_wechat_mp,
                        title,
                    )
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
        soup: BeautifulSoup,
        base_url: str,
        is_wechat_mp: bool = False,
    ) -> list[ArticleImageCandidate]:
        candidates: list[ArticleImageCandidate] = []
        seen_keys: set[str] = set()
        selector = "#js_content" if is_wechat_mp else "article, main, .article-content, .post-content, .rich_media_content"
        container = soup.select_one(selector)
        used_body_fallback = container is None
        if used_body_fallback:
            container = soup.body

        def _parse_int(val: object) -> int:
            try:
                return int(float(str(val).replace("px", "").strip()))
            except (TypeError, ValueError):
                return 0

        if container:
            for img in container.find_all("img"):
                if used_body_fallback and img.find_parent(["nav", "header", "footer", "aside"]):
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
                if is_tiny_dimensions(w, h):
                    continue
                key = normalize_image_dedupe_key(norm)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                cap = str(img.get("alt") or img.get("title") or "").strip()
                candidates.append(ArticleImageCandidate(url=norm, caption=cap, width=w, height=h))
                if len(candidates) >= 12:
                    break
        if not candidates:
            og_img = soup.find("meta", attrs={"property": "og:image"})
            if og_img and og_img.get("content"):
                norm = normalize_image_url(str(og_img["content"]), base_url=base_url)
                if norm and not is_decorative_image_url(norm):
                    candidates.append(ArticleImageCandidate(url=norm))
        return candidates
