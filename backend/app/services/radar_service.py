from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from typing import Any

from lxml import html as lxml_html
from lxml import etree

from app.core.config import Settings
from app.core.db import Database
from app.core.events import EventBus
from app.core.http_client import get_shared_http_client
from app.core.net_guard import safe_http_get, validate_url_syntax
from app.core.url_norm import normalize_url
from app.models.domain import IngestPayload, new_id, utc_now_iso
from app.models.schemas import (
    RadarFeedCreateRequest,
    RadarFeedResponse,
    RadarFeedUpdateRequest,
    RadarPlatformInfo,
    RadarPlatformProbeStats,
    RadarPollResult,
    RadarQueryCreateRequest,
    RadarQueryProbeResult,
    RadarQueryResponse,
    RadarQueryUpdateRequest,
)
from app.services.item_service import ItemService
from app.services.keyword_probe import (
    KEYWORD_PROBE_PRESETS,
    PLATFORM_LABELS,
    PLATFORM_META_MAP,
    SUPPORTED_PROBE_PLATFORMS,
    ProbeCandidate,
    probe_platforms_for_keywords,
    split_probe_keywords,
)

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
    dict(name="Hacker News 首页热榜", feed_url="https://hnrss.org/frontpage",
         feed_type="rss", description="全球开发者与极客社区的高热度技术讨论、开源项目发布与行业动态",
         suggested_keywords="AI, LLM, Python, Rust, SQLite, Agent"),
    dict(name="阮一峰的网络日志（科技爱好者周刊）", feed_url="https://www.ruanyifeng.com/blog/atom.xml",
         feed_type="atom", description="高信噪比中文科技周刊，持续精选实用开源工具、深度文章与技术趋势",
         suggested_keywords="周刊, 工具, AI, 开源"),
    dict(name="少数派 (sspai)", feed_url="https://sspai.com/feed",
         feed_type="rss", description="中文数字生活、效率工具、AI 工作流与软硬件深度体验指南",
         suggested_keywords="效率, AI, 工作流, 开源, 自动化"),
    dict(name="DeepSeek-V3 Releases (GitHub)",
         feed_url="https://github.com/deepseek-ai/DeepSeek-V3/releases.atom",
         feed_type="github_releases", description="追踪 DeepSeek-V3 开源大模型仓库的最新版本发布与变更记录",
         suggested_keywords=""),
    dict(name="OpenAI Python SDK Releases (GitHub)",
         feed_url="https://github.com/openai/openai-python/releases.atom",
         feed_type="github_releases", description="追踪 OpenAI 官方 Python SDK 的新版本、API 变动与能力升级",
         suggested_keywords=""),
    dict(name="Anthropic Python SDK Releases (GitHub)",
         feed_url="https://github.com/anthropics/anthropic-sdk-python/releases.atom",
         feed_type="github_releases", description="追踪 Anthropic Claude 官方 Python SDK 版本更新与新特性",
         suggested_keywords=""),
    dict(name="Lobste.rs 技术精选", feed_url="https://lobste.rs/rss",
         feed_type="rss", description="高信噪比邀请制工程社区，聚焦系统编程、数据库、安全与底层架构",
         suggested_keywords="python, database, security, ai, linux"),
    dict(name="Simon Willison's Weblog", feed_url="https://simonwillison.net/atom/everything/",
         feed_type="atom", description="一线 AI 工程师实战笔记，高频拆解 LLM、SQLite 与开源工具生态",
         suggested_keywords="LLM, Claude, SQLite, Python, tool"),
]


def _local_name(tag: Any) -> str:
    """Return lowercased XML local name, ignoring namespaces and non-element nodes."""
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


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
        for child in by_name.get(target, ()):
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
    base = (node.get(_XML_BASE_ATTR) or "").strip() or base_url
    fields = _index_children(node) if children is None else children
    links = fields.get("link", ())

    def text_link(elements):
        for element in elements:
            if url := _normalize_http_link(_extract_elem_text(element), base):
                return url
        return ""

    if not is_atom and (url := text_link(links)):
        return url

    # Prefer alternate links. Only Atom demotes self/enclosure behind other relations.
    fallback = ""
    low_priority = ""
    for el in links:
        href = (el.get("href") or "").strip()
        if not href:
            continue
        rel = (el.get("rel") or "").strip().lower()
        if rel in ("", "alternate"):
            if url := _normalize_http_link(href, base):
                return url
        elif is_atom and rel in ("self", "enclosure"):
            low_priority = low_priority or _normalize_http_link(href, base)
        else:
            fallback = fallback or _normalize_http_link(href, base)
    if is_atom:
        return fallback or low_priority or text_link(links)
    permalinks = (el for el in fields.get("guid", ())
                  if (el.get("isPermaLink") or "true").strip().lower() != "false")
    return fallback or text_link(permalinks) or _normalize_http_link(node.get(_RDF_ABOUT_ATTR, ""), base)


def parse_feed_xml(xml_bytes: bytes, *, base_url: str | None = None) -> list[dict[str, str]]:
    """Parse RSS 2.0, Atom 1.0 / GitHub Releases, or RDF/RSS 1.0 XML bytes safely (XXE-proof)."""
    return _parse_feed_xml(xml_bytes, base_url=base_url, recover=True)[0]


def _parse_feed_xml_checked(
    xml_bytes: bytes, *, base_url: str | None = None,
) -> tuple[list[dict[str, str]], bool]:
    return _parse_feed_xml(xml_bytes, base_url=base_url, recover=False)


def _parse_feed_xml(
    xml_bytes: bytes, *, base_url: str | None, recover: bool,
) -> tuple[list[dict[str, str]], bool]:
    if not xml_bytes or not isinstance(xml_bytes, (bytes, bytearray)):
        return [], False

    raw = bytes(xml_bytes)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    raw = raw.lstrip()
    if not raw:
        return [], False

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        recover=recover,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(raw, parser=parser)
    except Exception:
        return [], False
    if root is None or (not recover and _local_name(root.tag) not in {"feed", "rss", "rdf", "channel"}):
        return [], False

    is_atom = _local_name(root.tag) == "feed"
    if is_atom:
        nodes = [child for child in root if _local_name(child.tag) == "entry"]
    else:
        nodes = [item for channel in root if _local_name(channel.tag) == "channel"
                 for item in channel if _local_name(item.tag) == "item"]
        if not nodes:
            nodes = [c for c in root if _local_name(c.tag) == "item"] or root.xpath(".//*[local-name()='item']")
        if not nodes:
            nodes = root.xpath(".//*[local-name()='entry']")
            is_atom = bool(nodes)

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

    if is_atom:
        summary_fields = ("summary", "content", "description", "encoded")
        published_fields = ("published", "updated", "pubdate", "date")
        guid_fields = ("id", "guid")
    else:
        summary_fields = ("description", "encoded", "summary", "content")
        published_fields = ("pubdate", "date", "published", "updated")
        guid_fields = ("guid", "id")

    entries: list[dict[str, str]] = []
    for node in nodes:
        children = _index_children(node)
        link = _extract_entry_link(node, is_atom=is_atom, base_url=feed_base, children=children)
        if not link:
            continue

        title = _find_first_child_text(children, ("title",), strip_html=True) or link
        summary = _find_first_child_text(children, summary_fields, strip_html=True, max_len=_SUMMARY_MAX_CHARS)
        published = _find_first_child_text(children, published_fields)
        guid = _find_first_child_text(children, guid_fields) or hashlib.sha1(f"{link}\n{title}".encode()).hexdigest()
        entries.append(dict(title=title, link=link, summary=summary, published=published, guid=guid))
    return entries, True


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
        id=row["id"], name=row["name"], feed_url=row["feed_url"], feed_type=row["feed_type"] or "rss",
        keyword_include=row["keyword_include"] or "", keyword_exclude=row["keyword_exclude"] or "",
        collection_id=row["collection_id"], is_enabled=bool(row["is_enabled"]),
        poll_interval_min=int(row["poll_interval_min"]), max_items_per_poll=int(row["max_items_per_poll"]),
        last_checked_at=row["last_checked_at"], last_status=row["last_status"] or "idle",
        last_error=row["last_error"], total_ingested=int(row["total_ingested"] or 0),
        created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _json_field(raw, default):
    try:
        value = json.loads(raw)
        return value if isinstance(value, type(default)) else default
    except (TypeError, ValueError, RecursionError):
        return default


def _row_to_query(row: Any) -> RadarQueryResponse:
    platforms = _json_field(row["platforms_json"], [])
    return RadarQueryResponse(
        id=row["id"], name=row["name"], keywords=row["keywords"] or "",
        keyword_exclude=row["keyword_exclude"] or "",
        platforms=[str(p) for p in platforms if str(p) in PLATFORM_META_MAP],
        collection_id=row["collection_id"], is_enabled=bool(row["is_enabled"]),
        poll_interval_min=int(row["poll_interval_min"] or 60),
        max_items_per_platform=int(row["max_items_per_platform"] or 5),
        last_checked_at=row["last_checked_at"], last_status=row["last_status"] or "idle",
        last_error=row["last_error"], platform_status=_json_field(row["platform_status_json"], {}),
        total_ingested=int(row["total_ingested"] or 0),
        created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _platforms_json(platforms) -> str:
    valid = [p for p in platforms if p in PLATFORM_META_MAP]
    if not valid:
        raise ValueError("至少需要选择一个探测平台")
    return json.dumps(valid, ensure_ascii=False)


class RadarService:
    """Proactive Signal Radar: manages RSS / Atom / GitHub Releases feeds & multi-platform keyword probes."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        item_service: ItemService,
        event_bus: EventBus | None = None,
        settings_service: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.item_service = item_service
        self.event_bus = event_bus or getattr(item_service, "event_bus", None)
        self.settings_service = settings_service

    def list_presets(self) -> list[dict[str, str]]:
        return [dict(preset) for preset in RADAR_PRESETS]

    async def _one(self, sql, params, *, write=False):
        async with self.db.connect() as conn:
            rows = await conn.execute_fetchall(sql, params)
            if write:
                await conn.commit()
        return next(iter(rows), None)

    async def _get_row(self, table, row_id):
        return await self._one(f"SELECT * FROM {table} WHERE id = ?", (row_id,))

    async def _delete_row(self, table, row_id) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
            await conn.commit()
            return cur.rowcount > 0

    async def _update_row(self, table, row_id, req):
        # Both the table and column names come from fixed internal choices, never request keys.
        feed = table == "radar_feeds"
        fields = req.model_fields_set
        changes: dict[str, Any] = {}
        if "name" in fields and req.name is not None:
            changes["name"] = req.name.strip()
            if not changes["name"]:
                raise ValueError("订阅源名称不能为空" if feed else "任务名称不能为空")
        if feed:
            if "keyword_include" in fields and req.keyword_include is not None:
                changes["keyword_include"] = req.keyword_include.strip()
        else:
            if "keywords" in fields and req.keywords is not None:
                if not split_probe_keywords(req.keywords):
                    raise ValueError("监控关键词不能为空")
                changes["keywords"] = req.keywords.strip()
            if "platforms" in fields and req.platforms is not None:
                changes["platforms_json"] = _platforms_json(req.platforms)
        if "keyword_exclude" in fields and req.keyword_exclude is not None:
            changes["keyword_exclude"] = req.keyword_exclude.strip()
        if "collection_id" in fields:
            changes["collection_id"] = (req.collection_id or "").strip() or None
        maximum = "max_items_per_poll" if feed else "max_items_per_platform"
        for key in ("is_enabled", "poll_interval_min", maximum):
            if key in fields and (value := getattr(req, key)) is not None:
                changes[key] = int(value)
        if not changes:
            return await self._get_row(table, row_id)
        changes["updated_at"] = utc_now_iso()
        columns = ", ".join(f"{key} = ?" for key in changes)
        return await self._one(f"UPDATE {table} SET {columns} WHERE id = ? RETURNING *",
                               (*changes.values(), row_id), write=True)

    async def _fetch_enabled_due(self, table, force_all):
        async with self.db.connect() as conn:
            rows = await conn.execute_fetchall(
                f"SELECT id, name, last_checked_at, poll_interval_min FROM {table} "
                "WHERE is_enabled = 1 ORDER BY created_at ASC"
            )
        now = datetime.now(timezone.utc)
        return [r for r in rows if force_all or _is_feed_due(
            r["last_checked_at"], int(r["poll_interval_min"] or 60), now)]

    async def list_feeds(self) -> list[RadarFeedResponse]:
        async with self.db.connect() as conn:
            rows = await conn.execute_fetchall("SELECT * FROM radar_feeds ORDER BY created_at DESC")
        return [_row_to_feed(r) for r in rows]

    async def get_feed(self, feed_id: str) -> RadarFeedResponse | None:
        row = await self._get_row("radar_feeds", feed_id)
        return _row_to_feed(row) if row else None

    async def create_feed(self, req: RadarFeedCreateRequest) -> RadarFeedResponse:
        name = (req.name or "").strip()
        if not name:
            raise ValueError("订阅源名称不能为空")

        clean_url, _ = validate_url_syntax(req.feed_url)
        now = utc_now_iso()
        try:
            row = await self._one(
                """INSERT INTO radar_feeds (
                       id, name, feed_url, feed_type, keyword_include, keyword_exclude, collection_id,
                       is_enabled, poll_interval_min, max_items_per_poll, last_status,
                       total_ingested, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'idle', 0, ?, ?) RETURNING *""",
                (new_id(), name, clean_url, req.feed_type, (req.keyword_include or "").strip(),
                 (req.keyword_exclude or "").strip(), (req.collection_id or "").strip() or None,
                 int(req.poll_interval_min), int(req.max_items_per_poll), now, now), write=True)
        except sqlite3.IntegrityError as exc:
            raise ValueError("该订阅源已存在") from exc
        return _row_to_feed(row)

    async def update_feed(
        self,
        feed_id: str,
        req: RadarFeedUpdateRequest,
    ) -> RadarFeedResponse | None:
        row = await self._update_row("radar_feeds", feed_id, req)
        return _row_to_feed(row) if row else None

    async def delete_feed(self, feed_id: str) -> bool:
        return await self._delete_row("radar_feeds", feed_id)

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
            for column, values, found in (
                ("external_msg_id", ext_msg_ids, existing_ext),
                ("canonical_url", canonical_urls, existing_canon),
            ):
                unique = list(dict.fromkeys(values))
                for i in range(0, len(unique), chunk_size):
                    chunk = unique[i:i + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = await conn.execute_fetchall(
                        f"SELECT {column} FROM items WHERE {column} IS NOT NULL AND {column} IN ({placeholders})",
                        chunk)
                    found.update(row[0] for row in rows)
        return existing_ext, existing_canon

    async def _batch_ingest_payloads(
        self, pending: list[tuple[RadarPlatformProbeStats | None, IngestPayload]], source_id: str,
    ) -> tuple[int, int, bool]:
        """Return inserted, duplicates and failure flag. Query rows also carry per-platform stats."""
        if not pending:
            return 0, 0, False
        batch = getattr(self.item_service, "ingest_batch", None)
        # Single feed items historically go through ingest, even with a batch-capable service.
        use_batch = callable(batch) and (len(pending) > 1 or pending[0][0] is not None)
        size = 10 if use_batch else 1
        inserted = duplicates = 0
        failed = False
        for start in range(0, len(pending), size):
            chunk = pending[start:start + size]
            try:
                if use_batch:
                    responses = await batch([payload for _, payload in chunk], priority=2)
                else:
                    responses = [await self.item_service.ingest(chunk[0][1], priority=2)]
                for (stats, _), response in zip(chunk, responses, strict=True):
                    if getattr(response, "deduplicated", False):
                        duplicates += 1
                        if stats is not None:
                            stats.skipped_duplicates += 1
                    else:
                        inserted += 1
                        if stats is not None:
                            stats.ingested += 1
            except Exception as exc:
                failed = True
                logger.warning("Radar ingest failed for %s: %s", source_id, type(exc).__name__)
                for stats, _ in chunk:
                    if stats is not None:
                        stats.ok = False
                        stats.error = f"入库失败: {type(exc).__name__}"
        return inserted, duplicates, failed

    async def _finish_feed(self, feed_id, etag, modified, count=0) -> None:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute(
                """UPDATE radar_feeds SET etag = ?, last_modified = ?, last_checked_at = ?,
                       last_status = 'ok', last_error = NULL, total_ingested = total_ingested + ?,
                       updated_at = ? WHERE id = ?""", (etag, modified, now, count, now, feed_id))
            await conn.commit()

    async def _record_poll_error(self, feed_id: str, error_message: str, *, ingested: int = 0) -> None:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute(
                """UPDATE radar_feeds SET last_checked_at = ?, last_status = ?, last_error = ?,
                       total_ingested = total_ingested + ?, updated_at = ? WHERE id = ?""",
                (now, "partial" if ingested > 0 else "error", error_message[:500], ingested, now, feed_id))
            await conn.commit()

    async def poll_feed(self, feed_id: str, force: bool = False) -> RadarPollResult:
        row = await self._get_row("radar_feeds", feed_id)
        if not row:
            raise LookupError("找不到该订阅源")
        feed_name = row["name"]
        limit = max(1, int(row["max_items_per_poll"] or 5))
        etag, modified = row["etag"], row["last_modified"]
        headers = {
            "User-Agent": "EchoBox-SignalRadar/4.0 (+https://github.com/echobox)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        }
        if not force:
            if etag:
                headers["If-None-Match"] = etag
            if modified:
                headers["If-Modified-Since"] = modified
        try:
            resp = await safe_http_get(get_shared_http_client(), row["feed_url"], max_bytes=_FEED_MAX_BYTES,
                                       headers=headers, timeout=20.0)
        except Exception as exc:
            message = (str(exc).strip() or type(exc).__name__)[:500]
        else:
            message = "" if resp.status_code in (200, 304) else f"订阅源请求失败 (HTTP {resp.status_code})"
        if message:
            await self._record_poll_error(feed_id, message)
            return RadarPollResult(feed_id=feed_id, feed_name=feed_name, ok=False, status="error", error=message)

        if resp.status_code == 304:
            await self._finish_feed(feed_id, resp.headers.get("etag") or etag,
                                    resp.headers.get("last-modified") or modified)
            return RadarPollResult(feed_id=feed_id, feed_name=feed_name, ok=True, status="ok", not_modified=True)

        entries, parse_ok = await asyncio.to_thread(
            _parse_feed_xml_checked, resp.content, base_url=resp.url or row["feed_url"])
        if not parse_ok:
            message = "订阅源 XML 解析失败"
            await self._record_poll_error(feed_id, message)
            return RadarPollResult(feed_id=feed_id, feed_name=feed_name, ok=False, status="error", error=message)
        include = _split_keywords(row["keyword_include"])
        exclude = _split_keywords(row["keyword_exclude"])
        prepared = []
        for entry in entries:
            if not _matches_keyword_terms(f"{entry['title']}\n{entry['summary']}", include, exclude):
                continue
            canonical = normalize_url(entry["link"])
            seed = entry["guid"] or canonical or entry["link"]
            ext_id = f"radar:{feed_id}:{hashlib.sha1(seed.encode()).hexdigest()[:16]}"
            prepared.append((entry, canonical, ext_id))
        existing_ids, existing_urls = await self._find_existing_keys(
            ext_msg_ids=[ext for _, _, ext in prepared],
            canonical_urls=[url for _, url, _ in prepared if url])

        skipped = 0
        seen: set[str] = set()
        pending: list[tuple[RadarPlatformProbeStats | None, IngestPayload]] = []
        truncated = False
        for entry, canonical, ext_id in prepared:
            key = canonical or ext_id
            if key in seen or ext_id in seen:
                skipped += 1
                continue
            seen.update((key, ext_id))
            if ext_id in existing_ids or (canonical and canonical in existing_urls):
                skipped += 1
                continue
            if len(pending) >= limit:
                truncated = True
                break
            pending.append((None, IngestPayload(
                connector="signal_radar", raw_url=entry["link"],
                raw_text=f"{entry['title']}\n{entry['link']}\n{entry['summary']}".strip(),
                user_note=f"[情报雷达 · {feed_name}]", collection_id=row["collection_id"], external_msg_id=ext_id,
            )))

        ingested, duplicates, failed = await self._batch_ingest_payloads(pending, feed_id)
        # Preserve both validators on truncation or failure so the next poll can retry unseen entries.
        error = "部分或全部条目入库失败" if failed else None
        if error:
            await self._record_poll_error(feed_id, error, ingested=ingested)
        else:
            if not truncated:
                etag, modified = resp.headers.get("etag"), resp.headers.get("last-modified")
            await self._finish_feed(feed_id, etag, modified, ingested)
        result = RadarPollResult(
            feed_id=feed_id, feed_name=feed_name, ok=not failed, error=error, fetched_entries=len(entries),
            status="ok" if not failed else "partial" if ingested > 0 else "error",
            matched_entries=len(prepared), ingested_count=ingested, skipped_duplicates=skipped + duplicates,
            not_modified=False,
        )
        if ingested and self.event_bus is not None:
            self.event_bus.publish("radar_polled", result.model_dump(exclude={"ok", "error", "not_modified"}))
        return result

    async def poll_due_feeds(self, force_all: bool = False) -> list[RadarPollResult]:
        due_rows = await self._fetch_enabled_due("radar_feeds", force_all)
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
                        status="error",
                        error=(str(exc).strip() or exc.__class__.__name__)[:500],
                    )

        results = await asyncio.gather(*(_poll_one(r["id"], r["name"]) for r in due_rows))
        return list(results)

    async def _cookies(self) -> dict[str, str]:
        if self.settings_service is None:
            return {}
        try:
            return await self.settings_service.get_cookies()
        except Exception:
            return {}

    async def list_platforms(self) -> list[RadarPlatformInfo]:
        cookies = await self._cookies()
        return [
            RadarPlatformInfo(
                id=meta["id"], label=meta["label"], icon=meta["icon"], description=meta["description"],
                needs_cookie=meta["needs_cookie"],
                cookie_configured=not meta["cookie_key"] or bool(cookies.get(meta["cookie_key"])),
            )
            for meta in SUPPORTED_PROBE_PLATFORMS
        ]

    def list_query_presets(self) -> list[dict[str, Any]]:
        return [dict(p) for p in KEYWORD_PROBE_PRESETS]

    async def list_queries(self) -> list[RadarQueryResponse]:
        async with self.db.connect() as conn:
            rows = await conn.execute_fetchall("SELECT * FROM radar_queries ORDER BY created_at DESC")
        return [_row_to_query(r) for r in rows]

    async def get_query(self, query_id: str) -> RadarQueryResponse | None:
        row = await self._get_row("radar_queries", query_id)
        return _row_to_query(row) if row else None

    async def create_query(self, req: RadarQueryCreateRequest) -> RadarQueryResponse:
        keywords = (req.keywords or "").strip()
        kw_tokens = split_probe_keywords(keywords)
        if not kw_tokens:
            raise ValueError("监控关键词不能为空")
        name = (req.name or "").strip() or " / ".join(kw_tokens[:3])[:80]
        platforms = _platforms_json(req.platforms)
        now = utc_now_iso()
        row = await self._one(
            """INSERT INTO radar_queries (
                   id, name, keywords, keyword_exclude, platforms_json, collection_id, is_enabled,
                   poll_interval_min, max_items_per_platform, last_status, platform_status_json,
                   total_ingested, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 'idle', '{}', 0, ?, ?) RETURNING *""",
            (new_id(), name, keywords, (req.keyword_exclude or "").strip(), platforms,
             (req.collection_id or "").strip() or None, int(req.poll_interval_min),
             int(req.max_items_per_platform), now, now), write=True)
        return _row_to_query(row)

    async def update_query(
        self,
        query_id: str,
        req: RadarQueryUpdateRequest,
    ) -> RadarQueryResponse | None:
        row = await self._update_row("radar_queries", query_id, req)
        return _row_to_query(row) if row else None

    async def delete_query(self, query_id: str) -> bool:
        return await self._delete_row("radar_queries", query_id)

    async def probe_query(self, query_id: str) -> RadarQueryProbeResult:
        query = await self.get_query(query_id)
        if not query:
            raise LookupError("找不到该关键词探测任务")
        cookies = await self._cookies()
        outcomes = await probe_platforms_for_keywords(
            keywords=query.keywords,
            keyword_exclude=query.keyword_exclude,
            platforms=query.platforms,
            cookies=cookies,
            max_items_per_platform=query.max_items_per_platform,
            enable_playwright=bool(getattr(self.settings, "enable_playwright", True)),
        )

        prepared: list[tuple[RadarPlatformProbeStats, ProbeCandidate, str | None, str]] = []
        stats_list = []
        for outcome in outcomes:
            stats = RadarPlatformProbeStats(
                platform=outcome.platform, ok=outcome.ok, fetched=outcome.fetched_count,
                matched=len(outcome.candidates), ingested=0, skipped_duplicates=0, error=outcome.error,
            )
            stats_list.append(stats)
            for cand in outcome.candidates:
                ext_id = f"kprobe:{cand.platform}:{cand.native_id}"
                prepared.append((stats, cand, normalize_url(cand.url), ext_id))
        existing_ids, existing_urls = await self._find_existing_keys(
            ext_msg_ids=[ext for _, _, _, ext in prepared],
            canonical_urls=[url for _, _, url, _ in prepared if url])

        now = utc_now_iso()
        for stats in stats_list:
            stats.checked_at = now
        seen: set[str] = set()
        pending: list[tuple[RadarPlatformProbeStats | None, IngestPayload]] = []
        per_platform_queued: dict[str, int] = {}
        for stats, cand, canonical, ext_id in prepared:
            key = canonical or ext_id
            if key in seen or ext_id in seen or ext_id in existing_ids or (canonical and canonical in existing_urls):
                stats.skipped_duplicates += 1
                continue
            queued = per_platform_queued.get(stats.platform, 0)
            if queued >= query.max_items_per_platform:
                continue
            per_platform_queued[stats.platform] = queued + 1
            seen.update((key, ext_id))
            label = PLATFORM_LABELS.get(stats.platform, stats.platform)
            lines = [cand.title, cand.url, f"作者：{cand.author}" if cand.author else "", cand.summary]
            pending.append((stats, IngestPayload(
                connector="keyword_radar", raw_url=cand.url, raw_text="\n".join(filter(None, lines)),
                user_note=f"[关键词探测 · {label} · {query.name}]", collection_id=query.collection_id,
                external_msg_id=ext_id,
            )))
        ingested, _, ingest_failed = await self._batch_ingest_payloads(pending, query_id)
        ok_count = sum(s.ok for s in stats_list)
        status = "ok" if ok_count == len(stats_list) else "partial" if ok_count else "error"
        if ingest_failed and status == "ok":
            status = "partial" if ingested else "error"
        messages = [f"{PLATFORM_LABELS.get(s.platform, s.platform)}: {s.error}"
                    for s in stats_list if not s.ok and s.error]
        error = "；".join(messages)[:500] or ("全部平台探测失败" if status == "error" else None)
        merged = {**query.platform_status, **{s.platform: s.model_dump() for s in stats_list}}
        finish = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute(
                """UPDATE radar_queries SET last_checked_at = ?, last_status = ?, last_error = ?,
                       platform_status_json = ?, total_ingested = total_ingested + ?, updated_at = ?
                   WHERE id = ?""",
                (finish, status, error, json.dumps(merged, ensure_ascii=False), ingested, finish, query_id))
            await conn.commit()
        result = RadarQueryProbeResult(
            query_id=query_id, query_name=query.name, ok=status != "error", status=status,
            total_fetched=sum(s.fetched for s in stats_list), total_ingested=ingested,
            skipped_duplicates=sum(s.skipped_duplicates for s in stats_list), platforms=stats_list, error=error,
        )
        if self.event_bus is not None:
            event = result.model_dump(exclude={"platforms", "error"})
            event["last_status"] = status
            self.event_bus.publish("radar_query_probed", event)
            if ingested:
                self.event_bus.publish("radar_polled", event)
        return result

    async def probe_due_queries(self, force_all: bool = False) -> list[RadarQueryProbeResult]:
        due_rows = await self._fetch_enabled_due("radar_queries", force_all)
        results: list[RadarQueryProbeResult] = []
        # Serialize across queries to respect single Playwright context & gentle rate limits
        for r in due_rows:
            try:
                results.append(await self.probe_query(r["id"]))
            except Exception as exc:
                logger.warning("Scheduled keyword probe failed for %s (%s): %s", r["id"], r["name"], exc)
                results.append(
                    RadarQueryProbeResult(
                        query_id=r["id"],
                        query_name=r["name"],
                        ok=False,
                        status="error",
                        error=(str(exc).strip() or exc.__class__.__name__)[:500],
                    )
                )
        return results
