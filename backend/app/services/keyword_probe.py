from __future__ import annotations

import asyncio
import email.utils
import hashlib
import html
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlparse

from app.core.http_client import get_shared_http_client
from app.core.net_guard import safe_http_get, sanitize_header_value
from app.core.url_norm import normalize_url
from app.parsers.bilibili_parser import _sanitize_bili_cookies, parse_bilibili_cookie_input
from app.parsers.common import DESKTOP_CHROME_UA, clean_cookie_header, make_headers, parse_lxml_html, safe_int

logger = logging.getLogger(__name__)

_HTTP_PROBE_CONCURRENCY = 3
_MAX_SEARCH_KEYWORDS = 5
_MAX_PROBE_HTTP_BYTES = 2 * 1024 * 1024  # 2 MB cap per search/news HTTP response
_BUVID_TTL_SEC = 12 * 3600.0

_KEYWORD_SPLIT_RE = re.compile(r"[,，|;；\r\n]+")
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>|<!--.*?-->", re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")
_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_CSGO_ARTICLE_ID_RE = re.compile(r"/article/details/(?:[0-9A-Za-z_-]+/)?(\d+)", re.IGNORECASE)
_HEYBOX_LINK_RE = re.compile(r"/app/bbs/link/([0-9A-Za-z]+)", re.IGNORECASE)
_ALNUM_ID_RE = re.compile(r"^[0-9A-Za-z_-]+$")
_DATE_FULL_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?")
_DATE_SHORT_RE = re.compile(r"(?<!\d)(\d{1,2})[-/.](\d{1,2})(?!\d)")
_REL_MIN_RE = re.compile(r"(\d+)\s*分钟前")
_REL_HOUR_RE = re.compile(r"(\d+)\s*小时前")
_REL_DAY_RE = re.compile(r"(\d+)\s*天前")
_INITIAL_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", re.DOTALL)

_PWA_BROAD_KEYWORDS = frozenset("完美世界 完美竞技 完美平台 pwa 完美世界竞技平台 cs2 csgo cs".split())

_CSGO_BASE_URL = "https://www.csgo.com.cn"
_NEWS_INDEX = f"{_CSGO_BASE_URL}/news/index.html"
_NOTICE_URL = _CSGO_BASE_URL + "/news/listbytag?t={}&s=20&page=1&e=0"
_PERFECTWORLD_ENDPOINTS = (
    ("news_index", _NEWS_INDEX),
    ("gamenews", f"{_CSGO_BASE_URL}/news/gamenews/index.html"),
    ("gameevent", f"{_CSGO_BASE_URL}/news/gameevent/index.html"),
    ("pwa_notice", _NOTICE_URL.format(quote("完美平台公告"))),
    ("general_notice", _NOTICE_URL.format(quote("公告"))),
)

SUPPORTED_PROBE_PLATFORMS: list[dict[str, Any]] = [
    dict(id="heybox", label="小黑盒", icon="🎮", description="小黑盒社区热门帖子、游戏资讯、攻略与史低动态",
         needs_cookie=False, cookie_key="heybox_cookie"),
    dict(id="perfectworld", label="完美世界", icon="🎯", description="完美世界竞技平台公告、CS2 国服新闻与赛事官方动态",
         needs_cookie=False, cookie_key=""),
    dict(id="bilibili", label="B站", icon="📺", description="Bilibili 最新发布投稿视频与技术/游戏 UP 主动态",
         needs_cookie=False, cookie_key="bilibili_sessdata"),
    dict(id="xiaohongshu", label="小红书", icon="📕", description="小红书最新图文笔记与经验分享（建议在设置中配置小红书 Cookie）",
         needs_cookie=True, cookie_key="xiaohongshu_cookie"),
    dict(id="douyin", label="抖音", icon="🎵", description="抖音最新短视频与图文动态（触发风控时需配置抖音 Cookie）",
         needs_cookie=True, cookie_key="douyin_cookie"),
]
PLATFORM_META_MAP: dict[str, dict[str, Any]] = {p["id"]: p for p in SUPPORTED_PROBE_PLATFORMS}
PLATFORM_LABELS: dict[str, str] = {p["id"]: str(p["label"]) for p in SUPPORTED_PROBE_PLATFORMS}

KEYWORD_PROBE_PRESETS: list[dict[str, Any]] = [
    dict(name="CS2 & 完美世界竞技赛事/更新", keywords="CS2, 完美平台, 完美世界, 更新, Major",
         keyword_exclude="代练, 菠菜, 抽奖", platforms=["perfectworld", "heybox", "bilibili", "douyin"],
         poll_interval_min=60, max_items_per_platform=5,
         description="追踪 CS2 版本更新、完美世界竞技平台官方公告、赛事动态与战术攻略"),
    dict(name="小黑盒热门游戏/史低攻略", keywords="史低, 喜加一, 攻略, 评测, Steam",
         keyword_exclude="广告, 抽奖, 代购", platforms=["heybox", "bilibili", "xiaohongshu"],
         poll_interval_min=60, max_items_per_platform=5,
         description="聚合小黑盒社区与视频平台的 Steam 史低情报、新作评测与硬核攻略"),
    dict(name="AI Agent & 开源工具热讯", keywords="AI Agent, MCP, Claude, DeepSeek, 开源",
         keyword_exclude="卖课, 训练营, 推广", platforms=["bilibili", "xiaohongshu", "douyin"],
         poll_interval_min=60, max_items_per_platform=5,
         description="追踪大模型、AI Agent、MCP 协议与高星开源工具的最新实战分享"),
    dict(name="数码显卡与装机动态", keywords="RTX 5070, 显卡, 装机, NAS, 评测",
         keyword_exclude="回收, 推广, 软广", platforms=["bilibili", "heybox", "xiaohongshu", "douyin"],
         poll_interval_min=120, max_items_per_platform=5,
         description="监控显卡评测、高性价比装机方案、外设与 NAS 折腾动态"),
]
_CN = timezone(timedelta(hours=8))
# Lightweight cached Bilibili buvid3/buvid4 (process-scoped, auto-refreshed on 412)
_bili_buvid_cache: tuple[float, dict[str, str]] | None = None


@dataclass
class ProbeCandidate:
    platform: str
    native_id: str
    title: str
    url: str
    summary: str = ""
    author: str = ""
    published_ts: int = 0


@dataclass
class PlatformProbeOutcome:
    platform: str
    ok: bool
    candidates: list[ProbeCandidate] = field(default_factory=list)
    error: str | None = None
    fetched_count: int = 0


def split_probe_keywords(expr: str | None) -> list[str]:
    unique: dict[str, str] = {}
    for token in _KEYWORD_SPLIT_RE.split(expr or ""):
        if word := token.strip():
            unique.setdefault(word.lower(), word)
    return list(unique.values())


def _clean_text(raw: Any, max_len: int | None = None) -> str:
    text = "" if raw is None else str(raw)
    if "<" in text:
        text = _HTML_TAG_RE.sub("", text)
    if "&" in text:
        text = html.unescape(text)
    if "<" in text:
        text = _HTML_TAG_RE.sub("", text)
    return _WHITESPACE_RE.sub(" ", text).strip()[:max_len].rstrip()


def _parse_timestamp(value: Any, *, now_ts: int | None = None) -> int:
    """Unix seconds/ms, Chinese relative dates, ISO or RFC dates."""
    if value is None:
        return 0
    raw = value if isinstance(value, (int, float)) else str(value).strip()
    if isinstance(raw, (int, float)) or raw.isdigit():
        ts = int(raw)
        return max(0, ts // 1000 if ts > 100_000_000_000 else ts)
    if not raw:
        return 0
    now = int(time.time() if now_ts is None else now_ts)
    if raw == "刚刚":
        return now
    for pattern, seconds in ((_REL_MIN_RE, 60), (_REL_HOUR_RE, 3600)):
        if match := pattern.search(raw):
            return max(0, now - int(match[1]) * seconds)
    for day, offset in (("昨天", 1), ("前天", 2)):
        if day in raw:
            return max(0, now - offset * 86400)
    if match := _REL_DAY_RE.search(raw):
        return max(0, now - int(match[1]) * 86400)
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
        return max(0, int((dt if dt.tzinfo else dt.replace(tzinfo=_CN)).timestamp()))
    except ValueError:
        pass
    if match := _DATE_FULL_RE.search(raw):
        try:
            return max(0, int(datetime(*map(int, match.groups("0")), tzinfo=_CN).timestamp()))
        except ValueError:
            pass
    if match := _DATE_SHORT_RE.search(raw):
        try:
            today = datetime.fromtimestamp(now, _CN)
            dt = datetime(today.year, int(match[1]), int(match[2]), tzinfo=_CN)
            if dt > today + timedelta(days=2):
                dt = dt.replace(year=today.year - 1)
            return max(0, int(dt.timestamp()))
        except ValueError:
            pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        return max(0, int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()))
    except Exception:
        return 0


def _dict(value, default=None) -> dict:
    return value if isinstance(value, dict) else ({} if default is None else default)


def _rows(*sources):
    """Use the first list, including an explicitly empty list."""
    for source in sources:
        if isinstance(source, list):
            return (item for item in source if isinstance(item, dict))
    return iter(())


def _first(row, *keys):
    return next((row[key] for key in keys if row.get(key)), "")


def _newest(items) -> list[ProbeCandidate]:
    return sorted(items, key=lambda c: c.published_ts, reverse=True)


def _excluded(cand, terms):
    if not terms:
        return False
    text = f"{cand.title}\n{cand.summary}\n{cand.author}".lower()
    return any(term in text for term in terms)


def _select_keywords(
    keywords: list[str], *, max_count: int = _MAX_SEARCH_KEYWORDS, offset: int = 0,
) -> list[str]:
    if len(keywords) <= max_count:
        return keywords
    return [keywords[(offset + i) % len(keywords)] for i in range(max_count)]


def _finalize(candidates, terms, limit):
    by_id: dict[str, ProbeCandidate] = {}
    urls: set[str] = set()
    for cand in candidates:
        if not cand.url or not cand.native_id or cand.native_id in by_id or _excluded(cand, terms):
            continue
        url = normalize_url(cand.url) or cand.url
        if url not in urls:
            urls.add(url)
            by_id[cand.native_id] = cand
    return _newest(by_id.values())[:max(1, int(limit))]


def _safe_json_loads(raw: bytes | str) -> Any:
    try:
        return json.loads(raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw)
    except (ValueError, TypeError, RecursionError):
        return None


def parse_bilibili_search_json(payload: Any) -> list[ProbeCandidate]:
    payload = _dict(payload)
    if payload.get("code") not in (0, "0", None):
        return []
    videos: dict[str, ProbeCandidate] = {}
    for entry in _rows(_dict(payload.get("data")).get("result")):
        group = entry.get("data") if entry.get("result_type") == "video" else None
        for item in _rows(group, [entry]):
            bvid = str(item.get("bvid") or "").strip()
            if not bvid and (match := _BVID_RE.search(str(item.get("arcurl") or ""))):
                bvid = match[1]
            if bvid and bvid not in videos:
                videos[bvid] = ProbeCandidate(
                    "bilibili", bvid, _clean_text(item.get("title") or "", 200) or f"B站视频 {bvid}",
                    f"https://www.bilibili.com/video/{bvid}", _clean_text(item.get("description") or "", 400),
                    _clean_text(item.get("author") or "", 80), _parse_timestamp(_first(item, "pubdate", "senddate")),
                )
    return _newest(videos.values())


def _normalize_csgo_url(raw: str, base_url: str = _CSGO_BASE_URL) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    elif not url.startswith(("http://", "https://")):
        url = urljoin(base_url, url)
    parsed = urlparse(url)
    return url if parsed.scheme.lower() in ("http", "https") and parsed.netloc else ""


def _article_id(url, normalized):
    match = _CSGO_ARTICLE_ID_RE.search(url)
    return match[1] if match else hashlib.sha1(normalized.encode()).hexdigest()[:16]


def parse_perfectworld_list_json(payload: Any, *, source_tag: str = "") -> list[ProbeCandidate]:
    payload = _dict(payload)
    if payload.get("code") not in (None, 0, "0", 200, "200"):
        return []
    data = payload.get("data")
    fields = _dict(data)
    articles: dict[str, ProbeCandidate] = {}
    for item in _rows(data, *(fields.get(k) for k in ("list", "items", "rows", "news", "records"))):
        title = _clean_text(_first(item, "title", "name"), 200)
        url = _normalize_csgo_url(str(_first(item, "url", "link", "jump_url", "detail_url")))
        if not url or not title or (key := normalize_url(url) or url) in articles:
            continue
        nid = str(_first(item, "id", "news_id", "article_id")).strip() or _article_id(url, key)
        articles[key] = ProbeCandidate(
            "perfectworld", nid, title, url,
            _clean_text(_first(item, "summary", "desc", "description", "digest"), 400),
            _clean_text(_first(item, "author", "source") or source_tag or "完美世界电竞", 80),
            _parse_timestamp(_first(item, "publish_time", "pub_time", "create_time", "update_time", "date")),
        )
    return _newest(articles.values())


def _article_date(node):
    for child in node.xpath(".//*[contains(@class,'date') or contains(@class,'time') "
                            "or self::time or self::span or self::em]"):
        date = _clean_text(" ".join(child.itertext()))
        if (_DATE_FULL_RE.search(date) or _DATE_SHORT_RE.fullmatch(date)) and (ts := _parse_timestamp(date)):
            return ts
    match = _DATE_FULL_RE.search(_clean_text(" ".join(node.itertext())))
    return _parse_timestamp(match[0]) if match else 0


def _article_text(node, xpath, length, skip=""):
    for child in node.xpath(xpath):
        text = _clean_text(" ".join(child.itertext()), length)
        if text and text != skip and not _DATE_FULL_RE.fullmatch(text):
            return text
    return ""


def parse_perfectworld_index_html(html_text: str, *, base_url: str = _NEWS_INDEX) -> list[ProbeCandidate]:
    doc = parse_lxml_html(html_text)
    if doc is None:
        return []
    path = "//a[contains(@href,'/article/details/')]"
    containers = doc.xpath(f"//li[.{path}]")
    articles: dict[str, ProbeCandidate] = {}
    for node in containers or doc.xpath(path):
        anchor = node.xpath("." + path)[0] if containers else node
        url = _normalize_csgo_url(anchor.get("href"), base_url)
        if not url or (key := normalize_url(url) or url) in articles:
            continue
        title = _clean_text(anchor.get("title"), 200) or _article_text(
            node, ".//*[self::h1 or self::h2 or self::h3 or self::h4 or contains(@class,'tit')]", 200)
        title = _DATE_FULL_RE.sub("", title or _clean_text(" ".join(anchor.itertext()), 200)).strip(" -|·")
        if title:
            summary = _article_text(node, ".//p | .//*[contains(@class,'desc') or contains(@class,'summary')]",
                                    400, title)
            articles[key] = ProbeCandidate("perfectworld", _article_id(url, key), title, url,
                                           summary, "CSGO国服官网", _article_date(node))
    return _newest(articles.values())


_HEYBOX_POST = "https://www.xiaoheihe.cn/app/bbs/link/"


def parse_heybox_search_json(payload: Any) -> list[ProbeCandidate]:
    payload = _dict(payload)
    result = _dict(payload.get("result"), payload)
    posts: dict[str, ProbeCandidate] = {}
    for item in _rows(result.get("items"), result.get("links"), result.get("list"), payload.get("items")):
        if "type" in item and str(item["type"] or "").strip().lower() != "link":
            continue
        info = _dict(item.get("info"), item)
        nid = str(_first(info, "linkid", "link_id") or _first(item, "linkid", "link_id")).strip()
        if not _ALNUM_ID_RE.fullmatch(nid) or nid in posts:
            continue
        user = _dict(info.get("user"))
        posts[nid] = ProbeCandidate(
            "heybox", nid, _clean_text(info.get("title") or "", 200) or f"小黑盒帖子 {nid}", _HEYBOX_POST + nid,
            _clean_text(_first(info, "description", "desc", "text"), 400),
            _clean_text(_first(user, "username", "nickname") or info.get("username") or "", 80),
            _parse_timestamp(_first(info, "create_at", "modify_at", "create_time") or item.get("create_at") or 0),
        )
    return _newest(posts.values())


def _parse_heybox_search_html(html_text: str) -> list[ProbeCandidate]:
    doc = parse_lxml_html(html_text) if html_text and "/app/bbs/link/" in html_text else None
    if doc is None:
        return []
    posts: dict[str, ProbeCandidate] = {}
    for anchor in doc.xpath("//a[contains(@href,'/app/bbs/link/')]"):
        match = _HEYBOX_LINK_RE.search(anchor.get("href"))
        if match and match[1] not in posts:
            title = _clean_text(anchor.get("title") or " ".join(anchor.itertext()), 200)
            if title:
                posts[match[1]] = ProbeCandidate("heybox", match[1], title, _HEYBOX_POST + match[1])
    return list(posts.values())


def parse_xhs_search_json(payload: Any) -> list[ProbeCandidate]:
    payload = _dict(payload)
    feeds = _dict(payload.get("search")).get("feeds")
    items = _rows(_dict(payload.get("data")).get("items"), payload.get("items"), feeds,
                  *(_dict(feeds).get(k) for k in ("_value", "value", "items", "list")))
    notes: dict[str, ProbeCandidate] = {}
    for item in items:
        if str(item.get("model_type") or "").strip().lower() not in ("", "note"):
            continue
        card = _dict(item.get("note_card"), item)
        nid = str(_first(item, "id", "note_id") or _first(card, "note_id", "id")).strip()
        if not _ALNUM_ID_RE.fullmatch(nid) or nid in notes:
            continue
        url = f"https://www.xiaohongshu.com/explore/{nid}"
        if token := str(item.get("xsec_token") or card.get("xsec_token") or "").strip():
            url += "?xsec_token=" + quote(token, safe="")
        title = _clean_text(_first(card, "display_title", "title", "desc"), 200) or f"小红书笔记 {nid}"
        desc = _clean_text(card.get("desc") or "", 360)
        parts = [desc] if desc and desc != title else []
        if liked := str(_dict(card.get("interact_info")).get("liked_count") or "").strip():
            parts.append(f"点赞 {liked}")
        ts = _parse_timestamp(card.get("time") or item.get("time") or card.get("last_update_time") or 0)
        if not ts:
            for tag in _rows(card.get("corner_tag_info")):
                if tag.get("type") == "publish_time" and (ts := _parse_timestamp(tag.get("text") or "")):
                    break
        author = _clean_text(_first(_dict(card.get("user")), "nickname", "nick_name"), 80)
        notes[nid] = ProbeCandidate("xiaohongshu", nid, title, url, " · ".join(parts)[:400], author, ts)
    return _newest(notes.values())


def _parse_xhs_search_html(html_text: str) -> list[ProbeCandidate]:
    match = _INITIAL_STATE_RE.search(html_text or "")
    if not match:
        return []
    cleaned = re.sub(r"(?<=[:\[,\s])undefined(?=[,\]\}\s])", "null", match[1].strip().rstrip(";"))
    return parse_xhs_search_json(_safe_json_loads(cleaned))


def parse_douyin_search_json(payload: Any) -> list[ProbeCandidate]:
    payload = _dict(payload)
    videos: dict[str, ProbeCandidate] = {}
    for entry in _rows(payload.get("data"), payload.get("aweme_list")):
        nested = [entry.get("aweme_info"), *_rows(entry.get("aweme_list")),
                  _dict(entry.get("aweme_mix_info")).get("aweme_info")]
        for aw in [item for item in nested if isinstance(item, dict)] or [entry]:
            nid = str(aw.get("aweme_id") or "").strip()
            if not nid.isdigit() or nid in videos:
                continue
            desc = _clean_text(_first(aw, "desc", "preview_title"), 360)
            kind = "note" if safe_int(aw.get("aweme_type")) == 68 else "video"
            videos[nid] = ProbeCandidate(
                "douyin", nid, desc[:120].rstrip() or f"抖音作品 {nid}", f"https://www.douyin.com/{kind}/{nid}",
                desc, _clean_text(_dict(aw.get("author")).get("nickname") or "", 80),
                _parse_timestamp(aw.get("create_time") or 0),
            )
    return _newest(videos.values())


def _error(exc, limit=200):
    return (str(exc).strip() or type(exc).__name__)[:limit]


async def _fetch(sem, url, headers):
    async with sem:
        return await safe_http_get(get_shared_http_client(), url, max_bytes=_MAX_PROBE_HTTP_BYTES,
                                   headers=headers, timeout=15.0)


async def _get_lightweight_bilibili_buvid(force_spi: bool = False) -> dict[str, str]:
    global _bili_buvid_cache
    now = time.monotonic()
    if not force_spi and _bili_buvid_cache and now < _bili_buvid_cache[0]:
        return _bili_buvid_cache[1].copy()
    values = {}
    if force_spi:
        try:
            resp = await safe_http_get(
                get_shared_http_client(), "https://api.bilibili.com/x/frontend/finger/spi",
                max_bytes=256 * 1024, timeout=10.0,
                headers={"User-Agent": DESKTOP_CHROME_UA, "Referer": "https://www.bilibili.com/",
                         "Accept": "application/json, text/plain, */*"})
            data = _dict(_dict(_safe_json_loads(resp.content)).get("data"))
            if data.get("b_3"):
                values["buvid3"] = sanitize_header_value(str(data["b_3"]))
                if data.get("b_4") and (b4 := sanitize_header_value(str(data["b_4"]))):
                    values["buvid4"] = b4
        except Exception as exc:
            logger.debug("Bilibili spi buvid bootstrap skipped: %s", type(exc).__name__)
    if not values:
        values["buvid3"] = f"{str(uuid.uuid4()).upper()}12345infoc"
    _bili_buvid_cache = now + _BUVID_TTL_SEC, values
    return values.copy()


async def probe_bilibili(
    keywords: list[str], *, cookie_raw: str = "", exclude_terms: list[str] = (),
    limit: int = 5, http_sem: asyncio.Semaphore | None = None,
) -> PlatformProbeOutcome:
    if not keywords:
        return PlatformProbeOutcome("bilibili", True)
    sem = http_sem or asyncio.Semaphore(_HTTP_PROBE_CONCURRENCY)
    cookies = _sanitize_bili_cookies(parse_bilibili_cookie_input(cookie_raw))
    if not cookies.get("buvid3"):
        cookies.update(await _get_lightweight_bilibili_buvid(force_spi=False))
    headers = make_headers("https://search.bilibili.com/", {
        "Origin": "https://search.bilibili.com", "Accept": "application/json, text/plain, */*"})

    async def search(kw):
        qs = urlencode(dict(search_type="video", order="pubdate", keyword=kw, page=1, page_size=15))
        url = f"https://api.bilibili.com/x/web-interface/search/type?{qs}"
        local = cookies.copy()
        for attempt in range(2):
            cookie = "; ".join(f"{k}={v}" for k, v in local.items() if k and v)
            try:
                resp = await _fetch(sem, url, headers | ({"Cookie": cookie} if cookie else {}))
            except Exception as exc:
                return _error(exc)
            payload = _safe_json_loads(resp.content)
            code = _dict(payload).get("code")
            if attempt == 0 and (resp.status_code == 412 or code == -412):
                local.update(await _get_lightweight_bilibili_buvid(force_spi=True))
                continue
            if resp.status_code != 200:
                return f"B站搜索接口返回 HTTP {resp.status_code}"
            if not isinstance(payload, dict):
                return "B站搜索返回格式异常"
            if code not in (0, "0", None):
                msg = _clean_text(_first(payload, "message", "msg"), 120)
                return f"B站搜索返回错误 (code={code}{f': {msg}' if msg else ''})"
            return parse_bilibili_search_json(payload)

    results = await asyncio.gather(*(search(kw) for kw in _select_keywords(keywords)))
    if all(isinstance(result, str) for result in results):
        return PlatformProbeOutcome("bilibili", False, error=results[0])
    raw = [item for result in results if isinstance(result, list) for item in result]
    return PlatformProbeOutcome("bilibili", True, _finalize(raw, exclude_terms, limit), fetched_count=len(raw))


async def probe_perfectworld(
    keywords: list[str], *, exclude_terms: list[str] = (), limit: int = 5,
    http_sem: asyncio.Semaphore | None = None,
) -> PlatformProbeOutcome:
    sem = http_sem or asyncio.Semaphore(_HTTP_PROBE_CONCURRENCY)
    headers = make_headers(_NEWS_INDEX, {"Accept": "application/json, text/html, */*;q=0.8"})

    async def fetch(kind, url):
        try:
            resp = await _fetch(sem, url, headers)
        except Exception as exc:
            return f"{kind}:{_error(exc)}"
        if resp.status_code != 200:
            return f"{kind}:HTTP {resp.status_code}"
        if kind in ("news_index", "gamenews", "gameevent"):
            return parse_perfectworld_index_html(resp.text, base_url=resp.url or url)
        payload = _safe_json_loads(resp.content)
        if not isinstance(payload, dict):
            return f"{kind}:响应 JSON 解析失败"
        tag = "完美平台公告" if kind == "pwa_notice" else "CSGO公告"
        return parse_perfectworld_list_json(payload, source_tag=tag)

    results = await asyncio.gather(*(fetch(*entry) for entry in _PERFECTWORLD_ENDPOINTS))
    errors = [result for result in results if isinstance(result, str)]
    if len(errors) == len(results):
        return PlatformProbeOutcome("perfectworld", False, error=f"完美世界官网探测失败（{'; '.join(errors[:2])}）")
    merged: dict[str, ProbeCandidate] = {}
    for result in results:
        if isinstance(result, str):
            continue
        for item in result:
            first = merged.setdefault(normalize_url(item.url) or item.url, item)
            first.summary = first.summary or item.summary
            first.published_ts = first.published_ts or item.published_ts

    include = [k.lower() for k in keywords if k.strip()]
    exclude = [k.lower() for k in exclude_terms if k.strip()]
    broad = not include or any(k in _PWA_BROAD_KEYWORDS or any(t in k for t in ("完美世界", "完美竞技", "完美平台"))
                               for k in include)
    matched = []
    for item in merged.values():
        if not _excluded(item, exclude):
            text = f"{item.title}\n{item.summary}".lower() if not broad else ""
            if broad or any(k in text for k in include):
                matched.append(item)
    final = _newest(matched)[:max(1, int(limit))]
    return PlatformProbeOutcome("perfectworld", True, final, fetched_count=len(merged))


async def _probe_playwright_search(
    platform, keywords, *, build_url, cookie_raw, cookie_domain, url_substrings, timeout_sec,
    capture_html, parse_json, parse_html=None, detect_wall=None, missing_cookie_msg=None,
    wall_msg=None, exclude_terms=(), limit=5, enable_playwright=True,
) -> PlatformProbeOutcome:
    if not keywords:
        return PlatformProbeOutcome(platform, True)
    label = PLATFORM_LABELS[platform]
    if not enable_playwright:
        return PlatformProbeOutcome(platform, False, error=f"服务端未启用 Playwright，暂无法探测{label}关键词搜索")
    from app.parsers.browser_runtime import _pw_manager

    fetch = getattr(_pw_manager, "fetch_intercepted_json", None)
    if not callable(fetch):
        return PlatformProbeOutcome(platform, False, error=f"浏览器接口拦截能力不可用，暂无法探测{label}搜索")
    cookie = clean_cookie_header(cookie_raw)
    raw: list[ProbeCandidate] = []
    hit_wall = had_success = False
    last_error = None
    for kw in _select_keywords(keywords):
        try:
            result = await fetch(build_url(kw), cookie_header=cookie, cookie_domain=cookie_domain,
                                 url_substrings=url_substrings, timeout_sec=timeout_sec, capture_html=capture_html)
        except Exception as exc:
            last_error = _error(exc)
            continue
        if result is None:
            last_error = f"{label}浏览器探测返回空响应"
            continue
        had_success = True
        # Runtime returns ([(response_url, payload)], html). Tests may supply bare payloads.
        responses, page = result if isinstance(result, tuple) else (result, "")
        before = len(raw)
        for entry in responses:
            payload = entry if isinstance(entry, dict) else entry[1]
            if detect_wall and detect_wall(payload):
                hit_wall = True
            raw.extend(parse_json(payload))
        if len(raw) == before and parse_html and page:
            raw.extend(parse_html(page))

    final = _finalize(raw, exclude_terms, limit)
    error = None
    if not final:
        if not cookie and missing_cookie_msg:
            error = missing_cookie_msg
        elif hit_wall:
            error = wall_msg
        elif not had_success:
            error = last_error
    return PlatformProbeOutcome(platform, not error, final, error, len(raw))


async def probe_heybox(
    keywords: list[str], *, cookie_raw: str = "", exclude_terms: list[str] = (),
    limit: int = 5, enable_playwright: bool = True,
) -> PlatformProbeOutcome:
    return await _probe_playwright_search(
        "heybox", keywords, build_url=lambda kw: f"https://www.xiaoheihe.cn/app/search?q={quote(kw)}",
        cookie_raw=cookie_raw, cookie_domain=".xiaoheihe.cn", timeout_sec=10.0, capture_html=True,
        url_substrings=("general/search/v1", "feeds/search", "search/v1"),
        parse_json=parse_heybox_search_json, parse_html=_parse_heybox_search_html,
        detect_wall=lambda p: str(p.get("status") or "").lower() in ("show_captcha", "captcha"),
        wall_msg="小黑盒搜索触发安全验证，请在「设置 → 平台 Cookie」更新小黑盒 Cookie 后重试",
        exclude_terms=exclude_terms, limit=limit, enable_playwright=enable_playwright)


async def probe_xiaohongshu(
    keywords: list[str], *, cookie_raw: str = "", exclude_terms: list[str] = (),
    limit: int = 5, enable_playwright: bool = True,
) -> PlatformProbeOutcome:
    return await _probe_playwright_search(
        "xiaohongshu", keywords, cookie_raw=cookie_raw, cookie_domain=".xiaohongshu.com",
        build_url=lambda kw: f"https://www.xiaohongshu.com/search_result?keyword={quote(kw)}"
                             "&source=web_search_result_notes",
        url_substrings=("api/sns/web/v1/search/notes",), timeout_sec=11.0, capture_html=True,
        parse_json=parse_xhs_search_json, parse_html=_parse_xhs_search_html,
        detect_wall=lambda p: p.get("code") in (-100, -101) or p.get("success") is False,
        missing_cookie_msg="小红书搜索需先在「设置 → 平台 Cookie」配置并验活小红书 Cookie",
        wall_msg="小红书 Cookie 已失效或触发登录验证，请在「设置 → 平台 Cookie」重新配置",
        exclude_terms=exclude_terms, limit=limit, enable_playwright=enable_playwright)


async def probe_douyin(
    keywords: list[str], *, cookie_raw: str = "", exclude_terms: list[str] = (),
    limit: int = 5, enable_playwright: bool = True,
) -> PlatformProbeOutcome:
    return await _probe_playwright_search(
        "douyin", keywords, cookie_raw=cookie_raw, cookie_domain=".douyin.com",
        build_url=lambda kw: f"https://www.douyin.com/search/{quote(kw)}?sort_type=2&publish_time=7&type=video",
        url_substrings=("/aweme/v1/web/general/search/single/", "/aweme/v1/web/search/item/"),
        timeout_sec=12.0, capture_html=False, parse_json=parse_douyin_search_json,
        detect_wall=lambda p: p.get("status_code") not in (0, None) and not p.get("data"),
        missing_cookie_msg="抖音关键词搜索触发登录/风控限制，请在「设置 → 平台 Cookie」配置抖音 Cookie 后重试",
        wall_msg="抖音关键词搜索触发风控/验证码，请在「设置 → 平台 Cookie」刷新抖音 Cookie 后重试",
        exclude_terms=exclude_terms, limit=limit, enable_playwright=enable_playwright)


async def probe_platforms_for_keywords(
    *, keywords: str, keyword_exclude: str = "", platforms: list[str],
    cookies: dict[str, str] | None = None, max_items_per_platform: int = 5, enable_playwright: bool = True,
) -> list[PlatformProbeOutcome]:
    words = _select_keywords(split_probe_keywords(keywords), offset=int(time.time() // 300))
    candidate_limit = min(40, max(max_items_per_platform * 3, max_items_per_platform + 15))
    exclude = [t.lower() for t in split_probe_keywords(keyword_exclude)]
    ordered = dict.fromkeys(p for p in platforms if p in PLATFORM_META_MAP)
    http_sem = asyncio.Semaphore(_HTTP_PROBE_CONCURRENCY)
    browser = asyncio.Semaphore(1)
    searches = {"heybox": probe_heybox, "xiaohongshu": probe_xiaohongshu, "douyin": probe_douyin}

    async def run(platform):
        try:
            options = dict(exclude_terms=exclude, limit=candidate_limit)
            if platform == "perfectworld":
                return await probe_perfectworld(words, http_sem=http_sem, **options)
            cookie = str((cookies or {}).get(PLATFORM_META_MAP[platform]["cookie_key"]) or "")
            if platform == "bilibili":
                return await probe_bilibili(words, cookie_raw=cookie, http_sem=http_sem, **options)
            if platform not in searches:
                return PlatformProbeOutcome(platform, False, error=f"不支持的平台: {platform}")
            async with browser:
                return await searches[platform](words, cookie_raw=cookie, enable_playwright=enable_playwright,
                                                **options)
        except Exception as exc:
            logger.warning("Keyword probe failed for platform %s: %s", platform, type(exc).__name__)
            return PlatformProbeOutcome(platform, False, error=_error(exc, 240))

    return list(await asyncio.gather(*(run(platform) for platform in ordered)))
