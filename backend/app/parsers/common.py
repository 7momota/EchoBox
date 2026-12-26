"""Shared request headers, Cookie handling and HTML/embedded JSON extraction."""

from __future__ import annotations

import json
import re
from typing import Any

import lxml.html

from app.core.net_guard import sanitize_header_value

DESKTOP_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DESKTOP_CHROME_HEADERS = {"User-Agent": DESKTOP_CHROME_UA, "Accept-Language": "zh-CN,zh;q=0.9"}
MOBILE_SAFARI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def make_headers(
    referer: str | None = None, extra: dict[str, str] | None = None, mobile: bool = False
) -> dict[str, str]:
    headers = (MOBILE_SAFARI_HEADERS if mobile else DESKTOP_CHROME_HEADERS).copy()
    if referer:
        headers["Referer"] = referer
    if extra:
        headers.update(extra)
    return headers


def clean_cookie_header(raw: str) -> str:
    cleaned = sanitize_header_value(raw)
    return cleaned[7:].strip() if cleaned[:7].lower() == "cookie:" else cleaned


def parse_cookie_pairs(raw: str) -> dict[str, str]:
    pairs = {}
    for pair in clean_cookie_header(raw).split(";"):
        key, _, value = pair.partition("=")
        if key.strip() and value.strip():
            pairs[key.strip()] = value.strip()
    return pairs


def build_playwright_cookies(raw: str, domain: str) -> list[dict[str, str]]:
    if not domain:
        return []
    return [
        {"name": key, "value": value, "domain": domain, "path": "/"}
        for key, value in parse_cookie_pairs(raw).items()
    ]


def parse_lxml_html(html_text: str) -> lxml.html.HtmlElement | None:
    if not html_text or not html_text.strip():
        return None
    raw = html_text.encode("utf-8", errors="replace")
    parser = lxml.html.HTMLParser(encoding="utf-8", recover=True, remove_comments=True)
    try:
        doc = lxml.html.fromstring(raw, parser=parser)
    except Exception:
        return None
    return doc if isinstance(doc, lxml.html.HtmlElement) else None


def elem_text(node: lxml.html.HtmlElement, sep: str = " ") -> str:
    return sep.join(t.strip() for t in node.itertext() if t and t.strip()).strip()


def replace_element_with_text(elem: lxml.html.HtmlElement, replacement: str) -> None:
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


def safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(val))
        except (TypeError, ValueError, OverflowError):
            return default


# Match quoted strings first so even punctuation around "undefined" in prose is preserved.
_JS_TOKEN = re.compile(r'"(?:[^"\\]++|\\.)*"|\bundefined\b')


def extract_js_json_var(
    html_text: str, pattern: re.Pattern[str], *, fix_undefined: bool = False
) -> dict[str, Any] | None:
    match = pattern.search(html_text or "")
    if not match:
        return None
    raw = match.group(1) if pattern.groups else html_text[match.end():]
    if not raw:
        return None
    raw = raw.lstrip()
    if fix_undefined and "undefined" in raw:
        raw = _JS_TOKEN.sub(lambda m: "null" if m[0] == "undefined" else m[0], raw)
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _sanitize_error_detail(exc: Exception | str, *, raw_cookie: str = "") -> str:
    # Strip request URLs and common credential formats before truncating.
    prefix = f"{type(exc).__name__} " if isinstance(exc, Exception) else ""
    text = str(exc)
    if raw_cookie:
        text = text.replace(raw_cookie, "[redacted]")
        for value in parse_cookie_pairs(raw_cookie).values():
            if len(value) >= 4 or value == text:
                text = text.replace(value, "[redacted]")
    text = re.sub(r"(?i)\bhttps?://[^\s]+", "[URL]", text)
    text = re.sub(r"(?i)\b(?:bearer\s+|sk-)[^\s]+", "[redacted]", text)
    text = re.sub(
        r"(?i)\b(?:api[_-]?key|token|cookie|authorization|sessionid(?:_ss)?|sid_tt|sid_guard|"
        r"web_session|user_pkey|sessdata)['\"]?\s*[:=].*",
        "[redacted]", text, flags=re.S,
    )
    return (prefix + " ".join(text.split()))[:160]
