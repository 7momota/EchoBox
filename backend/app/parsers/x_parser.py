from __future__ import annotations

import json
import logging
import re
import urllib.parse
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
from app.parsers.media_utils import ArticleImageCandidate, download_and_store_article_images
from app.parsers.snapshot_utils import save_offline_snapshot

logger = logging.getLogger(__name__)

_X_STATUS_RE = re.compile(r"/([^/]+)/status/(\d+)", re.IGNORECASE)
_MAX_X_BYTES = 6 * 1024 * 1024
_X_HEADERS = {
    "User-Agent": "EchoBox/3.0 (+https://github.com/echobox)",
    "Accept": "application/json, text/plain, */*",
}


def extract_x_status(url: str | None) -> tuple[str | None, str | None]:
    if not url:
        return None, None
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return None, None
    m = _X_STATUS_RE.search(parsed.path or "")
    if not m:
        return None, None
    return m.group(1), m.group(2)


class XParser(BaseParser):
    """X (Twitter) 推文与长文解析器：通过 FxTwitter / Syndication 公共接口抓取正文、引用推文与配图。"""

    source_type = SourceType.X

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.X
        return host_matches_domain(url or "", "x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com")

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        raw_url = (data.raw_url or "").strip()
        user, tweet_id = extract_x_status(raw_url)
        if not tweet_id:
            return ParsedContent(
                source_type=self.source_type,
                title="X 推文链接解析失败",
                content=data.raw_text or raw_url or "未能从链接中提取推文 ID",
                meta={"url": raw_url},
                degraded_reason="x_invalid_url",
            )

        canonical_url = f"https://x.com/{user or 'i'}/status/{tweet_id}"
        author_name = ""
        author_handle = user or ""
        tweet_text = ""
        quote_text = ""
        article_title = ""
        created_at = ""
        likes = 0
        retweets = 0
        image_candidates: list[ArticleImageCandidate] = []
        degraded_reason: str | None = None

        try:
            client = get_shared_http_client()
            # Tier 1: FxTwitter API (supports long posts, X Articles, quotes & media cleanly)
            fx_url = f"https://api.fxtwitter.com/{user or 'i'}/status/{tweet_id}"
            try:
                resp = await safe_http_get(
                    client,
                    fx_url,
                    max_bytes=_MAX_X_BYTES,
                    headers=_X_HEADERS,
                    timeout=16.0,
                )
                if resp.status_code == 200 and resp.content:
                    payload = json.loads(resp.text)
                    tweet = (payload.get("tweet") or {}) if isinstance(payload, dict) else {}
                    if isinstance(tweet, dict) and (tweet.get("text") or tweet.get("article") or tweet.get("media")):
                        author_obj = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
                        author_name = str(author_obj.get("name") or "").strip()
                        author_handle = str(author_obj.get("screen_name") or author_handle).strip()
                        created_at = str(tweet.get("created_at") or "").strip()
                        likes = int(tweet.get("likes") or 0)
                        retweets = int(tweet.get("retweets") or 0)
                        tweet_text = str(tweet.get("text") or "").strip()

                        # X Article (long-form post)
                        art = tweet.get("article")
                        if isinstance(art, dict):
                            article_title = str(art.get("title") or "").strip()
                            art_blocks = []
                            for b in (art.get("content") or {}).get("blocks") or []:
                                if isinstance(b, dict) and str(b.get("text") or "").strip():
                                    art_blocks.append(str(b["text"]).strip())
                            if art_blocks:
                                tweet_text = "\n\n".join(art_blocks)

                        # Media photos / video thumbnails
                        media = tweet.get("media") if isinstance(tweet.get("media"), dict) else {}
                        for ph in media.get("photos") or []:
                            if isinstance(ph, dict) and ph.get("url"):
                                image_candidates.append(
                                    ArticleImageCandidate(
                                        url=str(ph["url"]),
                                        caption=str(ph.get("altText") or "").strip()[:120],
                                        width=int(ph.get("width") or 0),
                                        height=int(ph.get("height") or 0),
                                    )
                                )
                        if not image_candidates:
                            for vid in media.get("videos") or []:
                                if isinstance(vid, dict) and vid.get("thumbnail_url"):
                                    image_candidates.append(
                                        ArticleImageCandidate(url=str(vid["thumbnail_url"]), caption="视频封面")
                                    )

                        # Quoted tweet
                        qt = tweet.get("quote")
                        if isinstance(qt, dict) and qt.get("text"):
                            q_author = (qt.get("author") or {}).get("screen_name") or ""
                            quote_text = f"引用 @{q_author}：{str(qt['text']).strip()}"
            except Exception as exc:
                logger.debug("FxTwitter tier skipped for %s: %s", tweet_id, exc)

            # Tier 2: Twitter Syndication fallback
            if not tweet_text and not image_candidates:
                syn_url = f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&lang=zh-cn"
                try:
                    sresp = await safe_http_get(
                        client,
                        syn_url,
                        max_bytes=_MAX_X_BYTES,
                        headers=_X_HEADERS,
                        timeout=16.0,
                    )
                    if sresp.status_code == 200 and sresp.content:
                        sdata = json.loads(sresp.text)
                        if isinstance(sdata, dict):
                            tweet_text = str(sdata.get("text") or "").strip()
                            uobj = sdata.get("user") if isinstance(sdata.get("user"), dict) else {}
                            author_name = author_name or str(uobj.get("name") or "").strip()
                            author_handle = str(uobj.get("screen_name") or author_handle).strip()
                            for ph in sdata.get("photos") or []:
                                if isinstance(ph, dict) and ph.get("url"):
                                    image_candidates.append(ArticleImageCandidate(url=str(ph["url"])))
                except Exception as exc:
                    logger.debug("Twitter syndication tier skipped for %s: %s", tweet_id, exc)
        except UnsafeUrlError:
            degraded_reason = "web_unsafe_url"
        except ResponseTooLargeError:
            degraded_reason = "web_response_too_large"
        except Exception as exc:
            logger.warning("XParser failed for %s: %s", tweet_id, exc)
            degraded_reason = "x_fetch_error"

        stored_images = []
        thumb_rel: str | None = None
        if image_candidates and ctx.max_article_images > 0:
            stored_images, thumb_rel = await download_and_store_article_images(
                candidates=image_candidates,
                item_id=data.item_id,
                media_root=ctx.media_root,
                max_images=ctx.max_article_images,
            )

        if not tweet_text and not stored_images:
            degraded_reason = degraded_reason or "x_content_unavailable"
            tweet_text = data.raw_text or "未能抓取该 X 推文内容（可能受限于服务器网络环境或原帖已删除）。"

        author_label = f"{author_name} (@{author_handle})" if author_name and author_handle else (f"@{author_handle}" if author_handle else "X 用户")
        first_line = (tweet_text.splitlines()[0].strip() if tweet_text else "")[:36]
        final_title = article_title or (f"{author_label}: {first_line}" if first_line else f"X 推文 {tweet_id}")[:60]

        body_full = tweet_text + (f"\n\n{quote_text}" if quote_text else "")
        gallery_meta = [img.to_gallery_entry() for img in stored_images]
        snapshot_rel = await save_offline_snapshot(
            item_id=data.item_id,
            media_root=ctx.media_root,
            source_type=self.source_type,
            original_url=canonical_url,
            title=final_title,
            author=author_label,
            body_text=body_full,
            gallery=gallery_meta,
            extra={"tweet_id": tweet_id, "likes": likes, "retweets": retweets, "created_at": created_at},
        )

        sections = [
            f"推文作者：{author_label}",
            f"原推文链接：{canonical_url}",
        ]
        if likes or retweets:
            sections.append(f"互动数据：❤️ {likes} | 🔁 {retweets}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if article_title:
            sections.append(f"文章标题：{article_title}")
        sections.append(f"推文正文：\n{body_full[:16000]}")
        if stored_images:
            sections.append(
                f"【推文配图说明】已提取并附带 {len(stored_images)} 张推文配图，请结合图中文字/图表与正文一并总结。"
            )

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            thumb_path=thumb_rel,
            images=[img.to_attachment() for img in stored_images],
            meta={
                "tweet_id": tweet_id,
                "url": canonical_url,
                "author": author_label,
                "likes": likes,
                "retweets": retweets,
                "gallery": gallery_meta,
                "images_count": len(stored_images),
                "images_total_found": len(image_candidates),
                "snapshot_path": snapshot_rel,
            },
            degraded_reason=degraded_reason,
        )
