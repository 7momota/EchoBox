from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import httpx
from lxml import html as lxml_html
from lxml import etree

from app.core.config import Settings
from app.core.db import Database
from app.core.events import EventBus
from app.core.http_client import get_shared_http_client
from app.core.net_guard import (
    ResponseTooLargeError,
    UnsafeUrlError,
    safe_http_get,
    validate_url_syntax,
)
from app.core.url_norm import normalize_url
from app.models.domain import IngestPayload, new_id, utc_now_iso
from app.models.schemas import (
    RadarFeedCreateRequest,
    RadarFeedResponse,
    RadarFeedUpdateRequest,
    RadarPollResult,
)
from app.services.item_service import ItemService

logger = logging.getLogger(__name__)

_FEED_MAX_BYTES = 3 * 1024 * 1024  # 3 MB hard cap for RSS/Atom XML responses
_SUMMARY_MAX_CHARS = 600
_POLL_CONCURRENCY = 3

_KEYWORD_SPLIT_RE = re.compile(r"[,，|;；\r\n]+")
_WHITESPACE_RE = re.compile(r"\s+")
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>|<!--.*?-->", re.DOTALL)

_XML_BASE_ATTR = "{http://www.w3.org/XML/1998/namespace}base"
_RDF_ABOUT_ATTR = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"

RADAR_PRESETS: list[dict[str, str]] = [
    {
        "name": "Hacker News 首页热榜",
        "feed_url": "https://hnrss.org/frontpage",
        "feed_type": "rss",
        "description": "全球开发者与极客社区的高热度技术讨论、开源项目发布与行业动态",
        "suggested_keywords": "AI, LLM, Python, Rust, SQLite, Agent",
    },
    {
        "name": "阮一峰的网络日志（科技爱好者周刊）",
        "feed_url": "https://www.ruanyifeng.com/blog/atom.xml",
        "feed_type": "atom",
        "description": "高信噪比中文科技周刊，持续精选实用开源工具、深度文章与技术趋势",
        "suggested_keywords": "周刊, 工具, AI, 开源",
    },
    {
        "name": "少数派 (sspai)",
        "feed_url": "https://sspai.com/feed",
        "feed_type": "rss",
        "description": "中文数字生活、效率工具、AI 工作流与软硬件深度体验指南",
        "suggested_keywords": "效率, AI, 工作流, 开源, 自动化",
    },
    {
        "name": "DeepSeek-V3 Releases (GitHub)",
        "feed_url": "https://github.com/deepseek-ai/DeepSeek-V3/releases.atom",
        "feed_type": "github_releases",
        "description": "追踪 DeepSeek-V3 开源大模型仓库的最新版本发布与变更记录",
        "suggested_keywords": "",
    },
    {
        "name": "OpenAI Python SDK Releases (GitHub)",
        "feed_url": "https://github.com/openai/openai-python/releases.atom",
        "feed_type": "github_releases",
        "description": "追踪 OpenAI 官方 Python SDK 的新版本、API 变动与能力升级",
        "suggested_keywords": "",
    },
    {
        "name": "Anthropic Python SDK Releases (GitHub)",
        "feed_url": "https://github.com/anthropics/anthropic-sdk-python/releases.atom",
        "feed_type": "github_releases",
        "description": "追踪 Anthropic Claude 官方 Python SDK 版本更新与新特性",
        "suggested_keywords": "",
    },
    {
        "name": "Lobste.rs 技术精选",
        "feed_url": "https://lobste.rs/rss",
        "feed_type": "rss",
        "description": "高信噪比邀请制工程社区，聚焦系统编程、数据库、安全与底层架构",
        "suggested_keywords": "python, database, security, ai, linux",
    },
    {
        "name": "Simon Willison's Weblog",
        "feed_url": "https://simonwillison.net/atom/everything/",
        "feed_type": "atom",
        "description": "一线 AI 工程师实战笔记，高频拆解 LLM、SQLite 与开源工具生态",
        "suggested_keywords": "LLM, Claude, SQLite, Python, tool",
    },
]


def _local_name(tag: Any) -> str:
    """Return lowercased XML local name, ignoring namespaces and non-element nodes."""
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


_SIMPLE_MARKUP = re.compile(r"(?:[^<]+|</?(?:p|br|div|b|i|em|strong|span|ul|ol|li)\s*/?>)*+", re.I)


def _strip_html_text(raw: str, max_len: int | None = None) -> str:
    """Remove HTML markup cleanly from feed fragments and collapse whitespace."""
    if not raw:
        return ""
    if "<" not in raw and "&" not in raw:
        clean = " ".join(raw.split())
        return clean[:max_len].rstrip() if max_len is not None else clean
    text = raw
    # Handle double-escaped HTML fragments (common in some RSS feeds)
    if "&lt;" in text and not _HTML_TAG_RE.search(text):
        unescaped = html.unescape(text)
        if _HTML_TAG_RE.search(unescaped):
            text = unescaped

    if "<" in text and _SIMPLE_MARKUP.fullmatch(text):
        text = _HTML_TAG_RE.sub(" ", text)
        if "&" not in text:
            clean = " ".join(text.split())
            return clean[:max_len].rstrip() if max_len is not None else clean
        text = html.unescape(text)
    elif _HTML_TAG_RE.search(text):
        try:
            tree = lxml_html.fragment_fromstring(text, create_parent="div")
            for hidden in tree.iter("script", "style", "noscript"):
                if hidden.tail:
                    hidden.tail = " " + hidden.tail
            etree.strip_elements(tree, "script", "style", "noscript", with_tail=False)
            text = " ".join(tree.itertext())
        except (etree.ParserError, ValueError):
            return ""

    text = html.unescape(text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if max_len is not None and len(text) > max_len:
        text = text[:max_len].rstrip()
    return text


def _extract_elem_text(el: Any, *, strip_html: bool = False, max_len: int | None = None) -> str:
    """Safely extract text from an lxml element without expanding XML entities."""
    if el is None:
        return ""

    has_child_elements = len(el) and any(isinstance(c.tag, str) for c in el)
    if has_child_elements:
        parts: list[str] = []
        if el.text:
            parts.append(el.text)
        for child in el:
            if isinstance(child.tag, str):
                if _local_name(child.tag) in ("script", "style", "noscript"):
                    if child.tail:
                        parts.append(child.tail)
                    continue
                parts.append(etree.tostring(child, encoding="unicode", method="html"))
            elif child.tail:
                # Ignore Entity / Comment / PI payloads; preserve surrounding tail text
                parts.append(child.tail)
        raw = " ".join(parts)
    else:
        raw = "".join(el.itertext()) if len(el) else (el.text or "")

    raw = raw.strip()
    if not raw:
        return ""

    if strip_html:
        return _strip_html_text(raw, max_len=max_len)

    cleaned = " ".join(html.unescape(raw).split())
    if max_len is not None and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def _find_first_child_text(
    node: Any,
    local_names: tuple[str, ...],
    *,
    strip_html: bool = False,
    max_len: int | None = None,
) -> str:
    """Return the first non-empty direct child matching the requested priority."""
    by_name = node if isinstance(node, dict) else _index_children(node)
    for target in local_names:
        if target not in by_name:
            continue
        for child in by_name[target]:
            val = _extract_elem_text(child, strip_html=strip_html, max_len=max_len)
            if val:
                return val
    return ""


def _index_children(node: Any) -> dict[str, list[Any]]:
    by_name: dict[str, list[Any]] = {}
    for child in node:
        lname = _local_name(child.tag)
        by_name.setdefault(lname, []).append(child)
    return by_name


def _normalize_http_link(candidate: str, base_url: str | None = None) -> str:
    s = (candidate or "").strip()
    if not s:
        return ""
    if base_url and not urllib.parse.urlparse(s).scheme:
        s = urllib.parse.urljoin(base_url, s)
    try:
        parsed = urllib.parse.urlparse(s)
    except Exception:
        return ""
    if (parsed.scheme or "").lower() in ("http", "https") and parsed.netloc:
        return s
    return ""


def _extract_entry_link(node: Any, *, is_atom: bool, base_url: str | None = None, children=None) -> str:
    entry_base = (node.attrib.get(_XML_BASE_ATTR) or "").strip() or base_url
    link_elems = (children if children is not None else _index_children(node)).get("link", ())

    if is_atom:
        # 1. Atom <link rel="alternate" href="..."/> (empty rel defaults to alternate in RFC 4287)
        for el in link_elems:
            rel = (el.attrib.get("rel") or "").strip().lower()
            href = (el.attrib.get("href") or "").strip()
            if href and rel in ("", "alternate"):
                resolved = _normalize_http_link(href, entry_base)
                if resolved:
                    return resolved
        # 2. Any non-self/non-enclosure <link href="..."/>
        for el in link_elems:
            rel = (el.attrib.get("rel") or "").strip().lower()
            href = (el.attrib.get("href") or "").strip()
            if href and rel not in ("self", "enclosure"):
                resolved = _normalize_http_link(href, entry_base)
                if resolved:
                    return resolved
        # 3. Any remaining <link href="..."/>
        for el in link_elems:
            href = (el.attrib.get("href") or "").strip()
            if href:
                resolved = _normalize_http_link(href, entry_base)
                if resolved:
                    return resolved
        # 4. Text fallback inside <link>
        for el in link_elems:
            resolved = _normalize_http_link(_extract_elem_text(el), entry_base)
            if resolved:
                return resolved
    else:
        # 1. RSS 2.0 / RSS 1.0 <link>https://...</link>
        for el in link_elems:
            resolved = _normalize_http_link(_extract_elem_text(el), entry_base)
            if resolved:
                return resolved
        # 2. Embedded Atom <link href="..."/> inside RSS item
        for el in link_elems:
            rel = (el.attrib.get("rel") or "").strip().lower()
            href = (el.attrib.get("href") or "").strip()
            if href and rel in ("", "alternate"):
                resolved = _normalize_http_link(href, entry_base)
                if resolved:
                    return resolved
        for el in link_elems:
            href = (el.attrib.get("href") or "").strip()
            if href:
                resolved = _normalize_http_link(href, entry_base)
                if resolved:
                    return resolved
        # 3. <guid> when it is a permalink URL
        for child in node:
            if _local_name(child.tag) == "guid":
                if (child.attrib.get("isPermaLink") or "true").strip().lower() != "false":
                    resolved = _normalize_http_link(_extract_elem_text(child), entry_base)
                    if resolved:
                        return resolved
        # 4. RDF / RSS 1.0 <item rdf:about="https://...">
        about = (node.attrib.get(_RDF_ABOUT_ATTR) or "").strip()
        if about:
            resolved = _normalize_http_link(about, entry_base)
            if resolved:
                return resolved

    return ""


def parse_feed_xml(xml_bytes: bytes, *, base_url: str | None = None) -> list[dict[str, str]]:
    """Parse RSS 2.0, Atom 1.0 / GitHub Releases, or RDF/RSS 1.0 XML bytes safely (XXE-proof)."""
    if not xml_bytes or not isinstance(xml_bytes, (bytes, bytearray)):
        return []

    raw = bytes(xml_bytes)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    raw = raw.lstrip()
    if not raw:
        return []

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        recover=True,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(raw, parser=parser)
    except Exception:
        return []
    if root is None:
        return []

    root_tag = _local_name(root.tag)
    is_atom = root_tag == "feed"

    nodes: list[Any] = []
    if is_atom:
        nodes = [c for c in root if _local_name(c.tag) == "entry"]
    else:
        # RSS 2.0: <rss><channel><item>...</item></channel></rss>
        channels = [c for c in root if _local_name(c.tag) == "channel"]
        for ch in channels:
            nodes.extend(c for c in ch if _local_name(c.tag) == "item")
        # RDF / RSS 1.0: <rdf:RDF><channel/><item/>...</rdf:RDF> or root <channel>
        if not nodes:
            nodes = [c for c in root if _local_name(c.tag) == "item"]
        # Fallback for wrapped/non-standard feeds
        if not nodes:
            nodes = list(root.xpath(".//*[local-name()='item']"))
        if not nodes:
            nodes = list(root.xpath(".//*[local-name()='entry']"))
            if nodes:
                is_atom = True

    feed_base = (root.attrib.get(_XML_BASE_ATTR) or "").strip() or base_url
    if not feed_base and is_atom:
        for child in root:
            if _local_name(child.tag) == "link":
                href = (child.attrib.get("href") or "").strip()
                rel = (child.attrib.get("rel") or "").strip().lower()
                if href.startswith(("http://", "https://")) and rel in ("", "alternate", "self"):
                    feed_base = href
                    if rel in ("", "alternate"):
                        break

    summary_fields = ("summary", "content", "description", "encoded") if is_atom else ("description", "encoded", "summary", "content")
    published_fields = ("published", "updated", "pubdate", "date") if is_atom else ("pubdate", "date", "published", "updated")
    guid_fields = ("id", "guid") if is_atom else ("guid", "id")

    entries: list[dict[str, str]] = []
    for node in nodes:
        children = _index_children(node)
        link = _extract_entry_link(node, is_atom=is_atom, base_url=feed_base, children=children)
        if not link:
            continue

        title = _find_first_child_text(children, ("title",), strip_html=True) or link
        summary = _find_first_child_text(
            children,
            summary_fields,
            strip_html=True,
            max_len=_SUMMARY_MAX_CHARS,
        )
        published = _find_first_child_text(children, published_fields, strip_html=False)
        guid = _find_first_child_text(children, guid_fields, strip_html=False)
        if not guid:
            guid = hashlib.sha1(f"{link}\n{title}".encode("utf-8")).hexdigest()

        entries.append(
            {
                "title": title,
                "link": link,
                "summary": summary,
                "published": published,
                "guid": guid,
            }
        )

    return entries


def _split_keywords(expr: str | None) -> list[str]:
    if not expr:
        return []
    return [tok.strip().lower() for tok in _KEYWORD_SPLIT_RE.split(expr) if tok.strip()]


def _matches_keyword_terms(
    text: str,
    include_terms: list[str],
    exclude_terms: list[str],
) -> bool:
    """Evaluate pre-split case-insensitive include (OR) and exclude (NOT ANY) keyword rules."""
    if not include_terms and not exclude_terms:
        return True
    haystack = (text or "").lower()
    if include_terms and not any(term in haystack for term in include_terms):
        return False
    if exclude_terms and any(term in haystack for term in exclude_terms):
        return False
    return True


def matches_keyword_filters(text: str, include_expr: str, exclude_expr: str) -> bool:
    """Evaluate case-insensitive include (OR) and exclude (NOT ANY) keyword rules."""
    return _matches_keyword_terms(
        text,
        _split_keywords(include_expr),
        _split_keywords(exclude_expr),
    )


def _is_feed_due(last_checked_at: str | None, poll_interval_min: int, now_dt: datetime) -> bool:
    if not last_checked_at:
        return True
    try:
        raw = last_checked_at.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        checked_dt = datetime.fromisoformat(raw)
        if checked_dt.tzinfo is None:
            checked_dt = checked_dt.replace(tzinfo=timezone.utc)
        elapsed_sec = (now_dt - checked_dt).total_seconds()
        return elapsed_sec >= max(1, int(poll_interval_min)) * 60
    except Exception:
        return True


def _row_to_feed(row: Any) -> RadarFeedResponse:
    return RadarFeedResponse(
        id=row["id"],
        name=row["name"],
        feed_url=row["feed_url"],
        feed_type=row["feed_type"] or "rss",
        keyword_include=row["keyword_include"] or "",
        keyword_exclude=row["keyword_exclude"] or "",
        collection_id=row["collection_id"],
        is_enabled=bool(row["is_enabled"]),
        poll_interval_min=int(row["poll_interval_min"]),
        max_items_per_poll=int(row["max_items_per_poll"]),
        last_checked_at=row["last_checked_at"],
        last_status=row["last_status"] or "idle",
        last_error=row["last_error"],
        total_ingested=int(row["total_ingested"] or 0),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class RadarService:
    """Proactive Signal Radar: manages RSS / Atom / GitHub Releases feeds and auto-ingests matching items."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        item_service: ItemService,
        event_bus: EventBus | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.item_service = item_service
        self.event_bus = event_bus or getattr(item_service, "event_bus", None)

    def list_presets(self) -> list[dict[str, str]]:
        return [dict(preset) for preset in RADAR_PRESETS]

    async def list_feeds(self) -> list[RadarFeedResponse]:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT *
                FROM radar_feeds
                ORDER BY created_at DESC
                """
            )
            rows = await cur.fetchall()
        return [_row_to_feed(r) for r in rows]

    async def get_feed(self, feed_id: str) -> RadarFeedResponse | None:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM radar_feeds WHERE id = ?",
                (feed_id,),
            )
            row = await cur.fetchone()
        return _row_to_feed(row) if row else None

    async def create_feed(self, req: RadarFeedCreateRequest) -> RadarFeedResponse:
        name = (req.name or "").strip()
        if not name:
            raise ValueError("订阅源名称不能为空")

        clean_url, _ = validate_url_syntax(req.feed_url)
        keyword_include = (req.keyword_include or "").strip()
        keyword_exclude = (req.keyword_exclude or "").strip()
        collection_id = (req.collection_id or "").strip() or None
        feed_id = new_id()
        now = utc_now_iso()

        try:
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    INSERT INTO radar_feeds (
                        id, name, feed_url, feed_type, keyword_include, keyword_exclude,
                        collection_id, is_enabled, poll_interval_min, max_items_per_poll,
                        last_status, total_ingested, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'idle', 0, ?, ?)
                    """,
                    (
                        feed_id,
                        name,
                        clean_url,
                        req.feed_type,
                        keyword_include,
                        keyword_exclude,
                        collection_id,
                        int(req.poll_interval_min),
                        int(req.max_items_per_poll),
                        now,
                        now,
                    ),
                )
                await conn.commit()
                cur = await conn.execute(
                    "SELECT * FROM radar_feeds WHERE id = ?",
                    (feed_id,),
                )
                row = await cur.fetchone()
        except sqlite3.IntegrityError as exc:
            raise ValueError("该订阅源已存在") from exc

        return _row_to_feed(row)

    async def update_feed(
        self,
        feed_id: str,
        req: RadarFeedUpdateRequest,
    ) -> RadarFeedResponse | None:
        fields_set = req.model_fields_set
        updates: list[str] = []
        params: list[Any] = []

        if "name" in fields_set and req.name is not None:
            clean_name = req.name.strip()
            if not clean_name:
                raise ValueError("订阅源名称不能为空")
            updates.append("name = ?")
            params.append(clean_name)
        if "keyword_include" in fields_set and req.keyword_include is not None:
            updates.append("keyword_include = ?")
            params.append(req.keyword_include.strip())
        if "keyword_exclude" in fields_set and req.keyword_exclude is not None:
            updates.append("keyword_exclude = ?")
            params.append(req.keyword_exclude.strip())
        if "collection_id" in fields_set:
            updates.append("collection_id = ?")
            params.append((req.collection_id or "").strip() or None)
        if "is_enabled" in fields_set and req.is_enabled is not None:
            updates.append("is_enabled = ?")
            params.append(1 if req.is_enabled else 0)
        if "poll_interval_min" in fields_set and req.poll_interval_min is not None:
            updates.append("poll_interval_min = ?")
            params.append(int(req.poll_interval_min))
        if "max_items_per_poll" in fields_set and req.max_items_per_poll is not None:
            updates.append("max_items_per_poll = ?")
            params.append(int(req.max_items_per_poll))

        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM radar_feeds WHERE id = ?",
                (feed_id,),
            )
            existing = await cur.fetchone()
            if not existing:
                return None

            if not updates:
                return _row_to_feed(existing)

            now = utc_now_iso()
            updates.append("updated_at = ?")
            params.append(now)
            params.append(feed_id)

            await conn.execute(
                f"UPDATE radar_feeds SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            await conn.commit()

            cur = await conn.execute(
                "SELECT * FROM radar_feeds WHERE id = ?",
                (feed_id,),
            )
            row = await cur.fetchone()

        return _row_to_feed(row) if row else None

    async def delete_feed(self, feed_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "DELETE FROM radar_feeds WHERE id = ?",
                (feed_id,),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def _find_existing_keys(
        self,
        *,
        ext_msg_ids: list[str],
        canonical_urls: list[str],
    ) -> tuple[set[str], set[str]]:
        """Batch-check existing items via 2 separate IN queries hitting partial indexes."""
        existing_ext: set[str] = set()
        existing_canon: set[str] = set()
        if not ext_msg_ids and not canonical_urls:
            return existing_ext, existing_canon

        chunk_size = 400
        async with self.db.connect() as conn:
            if ext_msg_ids:
                unique_exts = list(dict.fromkeys(ext_msg_ids))
                for i in range(0, len(unique_exts), chunk_size):
                    chunk = unique_exts[i : i + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = await conn.execute(
                        f"SELECT external_msg_id FROM items "
                        f"WHERE external_msg_id IS NOT NULL AND external_msg_id IN ({placeholders})",
                        chunk,
                    )
                    for row in await cur.fetchall():
                        existing_ext.add(row[0])

            if canonical_urls:
                unique_urls = list(dict.fromkeys(canonical_urls))
                for i in range(0, len(unique_urls), chunk_size):
                    chunk = unique_urls[i : i + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = await conn.execute(
                        f"SELECT canonical_url FROM items "
                        f"WHERE canonical_url IS NOT NULL AND canonical_url IN ({placeholders})",
                        chunk,
                    )
                    for row in await cur.fetchall():
                        existing_canon.add(row[0])

        return existing_ext, existing_canon

    async def _record_poll_error(self, feed_id: str, error_message: str) -> None:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute(
                """
                UPDATE radar_feeds
                SET last_checked_at = ?,
                    last_status = 'error',
                    last_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (now, error_message[:500], now, feed_id),
            )
            await conn.commit()

    async def poll_feed(self, feed_id: str, force: bool = False) -> RadarPollResult:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM radar_feeds WHERE id = ?",
                (feed_id,),
            )
            row = await cur.fetchone()

        if not row:
            raise LookupError("找不到该订阅源")

        feed_name: str = row["name"]
        feed_url: str = row["feed_url"]
        keyword_include: str = row["keyword_include"] or ""
        keyword_exclude: str = row["keyword_exclude"] or ""
        collection_id: str | None = row["collection_id"]
        max_items_per_poll: int = max(1, int(row["max_items_per_poll"] or 5))
        prev_etag: str | None = row["etag"]
        prev_last_modified: str | None = row["last_modified"]

        req_headers: dict[str, str] = {
            "User-Agent": "EchoBox-SignalRadar/4.0 (+https://github.com/echobox)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        }
        if not force:
            if prev_etag:
                req_headers["If-None-Match"] = prev_etag
            if prev_last_modified:
                req_headers["If-Modified-Since"] = prev_last_modified

        try:
            resp = await safe_http_get(
                get_shared_http_client(),
                feed_url,
                max_bytes=_FEED_MAX_BYTES,
                headers=req_headers,
                timeout=20.0,
            )
        except (UnsafeUrlError, ResponseTooLargeError, httpx.HTTPError, Exception) as exc:
            err_msg = str(exc).strip() or exc.__class__.__name__
            await self._record_poll_error(feed_id, err_msg)
            return RadarPollResult(
                feed_id=feed_id,
                feed_name=feed_name,
                ok=False,
                error=err_msg[:500],
            )

        now = utc_now_iso()

        if resp.status_code == 304:
            new_etag = resp.headers.get("etag") or prev_etag
            new_last_mod = resp.headers.get("last-modified") or prev_last_modified
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    UPDATE radar_feeds
                    SET etag = ?,
                        last_modified = ?,
                        last_checked_at = ?,
                        last_status = 'ok',
                        last_error = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (new_etag, new_last_mod, now, now, feed_id),
                )
                await conn.commit()
            return RadarPollResult(
                feed_id=feed_id,
                feed_name=feed_name,
                ok=True,
                not_modified=True,
            )

        if resp.status_code != 200:
            err_msg = f"订阅源请求失败 (HTTP {resp.status_code})"
            await self._record_poll_error(feed_id, err_msg)
            return RadarPollResult(
                feed_id=feed_id,
                feed_name=feed_name,
                ok=False,
                error=err_msg,
            )

        entries = await asyncio.to_thread(parse_feed_xml, resp.content, base_url=resp.url or feed_url)
        fetched_entries = len(entries)

        include_terms = _split_keywords(keyword_include)
        exclude_terms = _split_keywords(keyword_exclude)
        matched = [
            entry
            for entry in entries
            if _matches_keyword_terms(
                f"{entry['title']}\n{entry['summary']}",
                include_terms,
                exclude_terms,
            )
        ]
        matched_entries = len(matched)

        prepared: list[tuple[dict[str, str], str | None, str]] = []
        all_ext_ids: list[str] = []
        all_canon_urls: list[str] = []
        for entry in matched:
            link = entry["link"]
            canonical = normalize_url(link)
            dedup_seed = entry["guid"] or canonical or link
            sha1_16 = hashlib.sha1(dedup_seed.encode("utf-8")).hexdigest()[:16]
            ext_msg_id = f"radar:{feed_id}:{sha1_16}"
            prepared.append((entry, canonical, ext_msg_id))
            all_ext_ids.append(ext_msg_id)
            if canonical:
                all_canon_urls.append(canonical)

        existing_ext_ids, existing_canon_urls = await self._find_existing_keys(
            ext_msg_ids=all_ext_ids,
            canonical_urls=all_canon_urls,
        )

        ingested_count = 0
        skipped_duplicates = 0
        seen_in_batch: set[str] = set()

        for entry, canonical, ext_msg_id in prepared:
            if ingested_count >= max_items_per_poll:
                break

            batch_key = canonical or ext_msg_id
            if batch_key in seen_in_batch or ext_msg_id in seen_in_batch:
                skipped_duplicates += 1
                continue
            seen_in_batch.add(batch_key)
            seen_in_batch.add(ext_msg_id)

            if ext_msg_id in existing_ext_ids or (canonical and canonical in existing_canon_urls):
                skipped_duplicates += 1
                continue

            link = entry["link"]
            title = entry["title"]
            summary = entry["summary"]

            payload = IngestPayload(
                connector="signal_radar",
                raw_url=link,
                raw_text=f"{title}\n{link}\n{summary}".strip(),
                user_note=f"[情报雷达 · {feed_name}]",
                collection_id=collection_id,
                external_msg_id=ext_msg_id,
            )
            try:
                ingest_res = await self.item_service.ingest(payload, priority=2)
            except Exception as exc:
                logger.warning(
                    "Radar feed %s (%s) failed to ingest %s: %s",
                    feed_id,
                    feed_name,
                    link,
                    exc,
                )
                continue

            if ingest_res.deduplicated:
                skipped_duplicates += 1
            else:
                ingested_count += 1

        new_etag = resp.headers.get("etag")
        new_last_mod = resp.headers.get("last-modified")
        finish_now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute(
                """
                UPDATE radar_feeds
                SET etag = ?,
                    last_modified = ?,
                    last_checked_at = ?,
                    last_status = 'ok',
                    last_error = NULL,
                    total_ingested = total_ingested + ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_etag, new_last_mod, finish_now, ingested_count, finish_now, feed_id),
            )
            await conn.commit()

        if ingested_count > 0 and self.event_bus is not None:
            self.event_bus.publish(
                "radar_polled",
                {
                    "feed_id": feed_id,
                    "feed_name": feed_name,
                    "fetched_entries": fetched_entries,
                    "matched_entries": matched_entries,
                    "ingested_count": ingested_count,
                    "skipped_duplicates": skipped_duplicates,
                },
            )

        return RadarPollResult(
            feed_id=feed_id,
            feed_name=feed_name,
            ok=True,
            fetched_entries=fetched_entries,
            matched_entries=matched_entries,
            ingested_count=ingested_count,
            skipped_duplicates=skipped_duplicates,
            not_modified=False,
        )

    async def poll_due_feeds(self, force_all: bool = False) -> list[RadarPollResult]:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT id, name, last_checked_at, poll_interval_min
                FROM radar_feeds
                WHERE is_enabled = 1
                ORDER BY created_at ASC
                """
            )
            rows = await cur.fetchall()

        now_dt = datetime.now(timezone.utc)
        due_rows = [
            r
            for r in rows
            if force_all or _is_feed_due(r["last_checked_at"], int(r["poll_interval_min"] or 60), now_dt)
        ]
        if not due_rows:
            return []

        sem = asyncio.Semaphore(_POLL_CONCURRENCY)

        async def _poll_one(feed_id: str, feed_name: str) -> RadarPollResult:
            async with sem:
                try:
                    return await self.poll_feed(feed_id, force=False)
                except Exception as exc:
                    logger.warning(
                        "Radar scheduled poll failed for %s (%s): %s",
                        feed_id,
                        feed_name,
                        exc,
                    )
                    return RadarPollResult(
                        feed_id=feed_id,
                        feed_name=feed_name,
                        ok=False,
                        error=(str(exc).strip() or exc.__class__.__name__)[:500],
                    )

        results = await asyncio.gather(*(_poll_one(r["id"], r["name"]) for r in due_rows))
        return list(results)
