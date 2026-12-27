"""Read-only login checks. Never include raw response bodies or exception text in diagnostics."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from weakref import WeakValueDictionary

import httpx

from app.core.http_client import get_shared_http_client
from app.core.net_guard import SafeHttpResponse, safe_http_get
from app.models.schemas import TestConnectionResponse
from app.parsers.bilibili_parser import parse_bilibili_cookie_input
from app.parsers.common import _sanitize_error_detail, clean_cookie_header, make_headers, parse_cookie_pairs
from app.parsers.xiaohongshu_parser import _parse_xhs_initial_state

_TTL = 20.0
_ProbeResult = tuple[Literal["valid", "invalid", "restricted", "unknown"], str]
_CacheKey = tuple[str, bytes]
_cache: dict[_CacheKey, tuple[float, TestConnectionResponse]] = {}
_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, _CacheKey], asyncio.Lock] = WeakValueDictionary()
_NAMES = {"bilibili": "B站", "heybox": "小黑盒", "douyin": "抖音", "xiaohongshu": "小红书", "zhihu": "知乎"}
_RISK_CODES = {403, 412, 429, 461, 471}
_RISK_HINTS = ("验证码", "安全验证", "人机验证", "风控", "captcha", "verifycenter", "访问受限")


def clear_probe_cache() -> None:
    _cache.clear()
    _locks.clear()


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _keys(raw: str) -> set[str]:
    return {k.lower() for k in parse_cookie_pairs(raw)}


def _risk(platform: str) -> _ProbeResult:
    return "restricted", f"{_NAMES[platform]}触发风控/安全验证，暂无法确认登录态，请稍后重试或重新登录同步"


def _http_failure(platform: str, code: int) -> _ProbeResult | None:
    if code in _RISK_CODES:
        return _risk(platform)
    if code == 401:
        return "invalid", f"{_NAMES[platform]} Cookie 登录态已失效，请重新获取并同步"
    if code != 200:
        return "unknown", f"{_NAMES[platform]}接口返回 HTTP {code}，暂无法确认登录态，请稍后重试"
    return None


def _challenge(text: str) -> bool:
    text = text.lower()
    return any(hint in text for hint in _RISK_HINTS)


def _success(platform: str, raw: str, name: Any, hint: str = "") -> _ProbeResult:
    account = str(name).strip() if isinstance(name, (str, int)) and name else ""
    if not account or any(char in account for char in "{}=;\r\n"):
        account = "已登录用户"
    else:
        account = _sanitize_error_detail(account, raw_cookie=raw)[:64]
    return "valid", f"{_NAMES[platform]} Cookie 有效（当前账号: {account}{hint}）"


async def _probe_bilibili(raw: str) -> _ProbeResult:
    cookies = parse_bilibili_cookie_input(raw)
    resp = await get_shared_http_client().get(
        "https://api.bilibili.com/x/web-interface/nav",
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.bilibili.com/",
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        },
        timeout=12.0, follow_redirects=False,
    )
    if failure := _http_failure("bilibili", resp.status_code):
        return failure
    try:
        payload = _dict(resp.json())
    except ValueError:
        return _risk("bilibili") if _challenge(resp.text) else ("unknown", "B站接口返回格式异常")
    code = payload.get("code")
    data = _dict(payload.get("data"))
    if code == 0 and data.get("isLogin") is True:
        return _success("bilibili", raw, data.get("uname"))
    if code in (-412, -352) or _challenge(str(payload.get("message") or payload.get("msg") or "")):
        return _risk("bilibili")
    if code == -101 or data.get("isLogin") is False:
        return "invalid", "B站 Cookie 已失效，请重新粘贴 SESSDATA"
    if not isinstance(code, int):
        code = None
    return "unknown", f"B站接口返回异常状态 (code={code})，暂无法确认登录态，请稍后重试"


async def _probe_heybox(raw: str) -> _ProbeResult:
    resp = await get_shared_http_client().get(
        "https://api.xiaoheihe.cn/account/restore_login",
        headers=make_headers("https://www.xiaoheihe.cn/", {
            "Cookie": raw, "Origin": "https://www.xiaoheihe.cn", "Accept": "application/json, text/plain, */*",
        }),
        params={"app": "heybox", "os_type": "web", "x_app": "heybox_website",
                "x_client_type": "web", "x_os_type": "Windows"},
        timeout=12.0, follow_redirects=False,
    )
    if failure := _http_failure("heybox", resp.status_code):
        return failure
    try:
        payload = resp.json()
    except ValueError:
        return _risk("heybox") if _challenge(resp.text) else ("unknown", "小黑盒接口返回格式异常")
    if not isinstance(payload, dict):
        return "unknown", "小黑盒接口返回格式异常"
    status = str(payload.get("status") or "").lower()
    result = _dict(payload.get("result"))
    account = _dict(result.get("account_detail"))
    profile = _dict(result.get("profile"))
    name = account.get("username") or profile.get("nickname")
    if status == "ok" and (name or account.get("userid") or profile.get("heybox_id")):
        hint = ""
        try:
            expiry = float(result.get("expire_at") or 0)
            remaining = expiry - time.time()
            if expiry > 0 and remaining <= 0:
                return "invalid", "小黑盒 Cookie 已失效，请重新登录同步"
            if remaining > 3600:
                hint = f"，有效期剩余约 {max(1, int(remaining // 86400))} 天"
        except (TypeError, ValueError, OverflowError):
            pass
        return _success("heybox", raw, name, hint)
    msg = payload.get("msg") or payload.get("message")
    if _challenge(f"{status} {msg}"):
        return _risk("heybox")
    if not _keys(raw) & {"user_pkey", "pkey"}:
        return "invalid", "小黑盒 Cookie 未包含登录凭证（缺少 user_pkey，可能是未登录游客 Cookie），请先完成账号登录再同步"
    if not (
        status in ("failed", "fail", "expired", "logged_out", "not_login")
        or re.search(r"登录|失效|过期|expired|logged[ _-]out", str(msg), re.I)
    ):
        return "unknown", "小黑盒接口未返回有效登录信息，暂无法确认登录态，请稍后重试"
    detail = ""
    if isinstance(msg, str) and re.fullmatch(r"[\u4e00-\u9fff\s，！。？、]{1,60}", msg.strip()):
        detail = f"（{msg.strip()}）"
    return "invalid", f"小黑盒 Cookie 已失效{detail}，请重新登录同步"


async def _probe_xiaohongshu(raw: str) -> _ProbeResult:
    resp = await safe_http_get(
        None, "https://www.xiaohongshu.com/explore",
        headers=make_headers("https://www.xiaohongshu.com/", {"Cookie": raw}),
        drop_auth_on_cross_host=True, max_bytes=2 * 1024 * 1024, timeout=12.0,
    )
    if failure := _http_failure("xiaohongshu", resp.status_code):
        return failure
    html = resp.text
    state = await asyncio.to_thread(_parse_xhs_initial_state, html)
    user = _dict((state or {}).get("user"))
    info = _dict(user.get("userInfo"))
    name = info.get("nickname") or info.get("redId")
    if user.get("loggedIn") is True and (name or info.get("userId")):
        return _success("xiaohongshu", raw, name)
    # Challenge pages may also embed guest state. Ignore scripts containing routine captcha code.
    visible = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.I | re.S) if state else html
    final_url = resp.url if isinstance(resp, SafeHttpResponse) else ""
    if _challenge(final_url + " " + visible):
        return _risk("xiaohongshu")
    has_session = "web_session" in _keys(raw)
    if user.get("loggedIn") is False:
        if not has_session:
            return "invalid", "小红书 Cookie 为未登录访客态（缺少 web_session），请先登录小红书再同步"
        return "invalid", "小红书 Cookie 登录态已失效，请重新登录同步"
    hint = "" if has_session else "（缺少 web_session）"
    return "unknown", f"小红书页面未返回有效登录信息{hint}，暂无法确认登录态，请稍后重试"


def _douyin_logged_out(raw: str) -> _ProbeResult:
    keys = _keys(raw)
    if keys & {"sessionid", "sessionid_ss", "sid_tt", "sid_guard"}:
        return "invalid", "抖音登录 Cookie 已失效（会话已过期），请重新登录同步"
    if keys & {"ttwid", "passport_csrf_token", "odin_tt"}:
        return "invalid", "当前为抖音未登录访客 Cookie（公开视频通常可解析，如需搜索或完整抓取请登录后同步）"
    return "invalid", "抖音 Cookie 格式不完整或已失效，请重新登录同步"


async def _probe_douyin(raw: str) -> _ProbeResult:
    headers = make_headers("https://www.douyin.com/", {"Cookie": raw})
    network_error = False
    for url in (
        "https://www.douyin.com/passport/web/account/info/",
        "https://www.douyin.com/aweme/v1/web/user/profile/self/",
    ):
        try:
            resp = await get_shared_http_client().get(
                url, headers=headers, follow_redirects=False, timeout=12.0,
            )
        except (httpx.RequestError, OSError):
            network_error = True
            continue
        if resp.status_code in _RISK_CODES:
            return _risk("douyin")
        if resp.status_code == 401:
            return _douyin_logged_out(raw)
        try:
            payload = _dict(resp.json())
        except ValueError:
            payload = {}
        data = _dict(payload.get("data"))
        if resp.status_code == 200:
            name = data.get("screen_name") or data.get("name")
            if payload.get("message") == "success" and (data.get("user_id") or name):
                return _success("douyin", raw, name)
            user = _dict(payload.get("user"))
            if payload.get("status_code") == 0 and (user.get("uid") or user.get("nickname")):
                return _success("douyin", raw, user.get("nickname"))
        # Inspect decoded fields as well as plain text (some endpoints escape Chinese as JSON).
        text = " ".join(
            str(obj.get(key) or "") for obj in (payload, data)
            for key in ("message", "description", "status_msg", "error_msg", "msg")
        ).lower() if payload else resp.text.lower()
        if _challenge(text):
            return _risk("douyin")
        if resp.status_code == 200 and (
            str(data.get("error_code")) == "1" or str(payload.get("error_code")) == "1"
            or str(payload.get("status_code")) == "8" or "会话过期" in text or "未登录" in text
            or "logged_out" in text or payload.get("logged_out") is True or data.get("logged_out") is True
        ):
            return _douyin_logged_out(raw)
    if network_error:
        return "unknown", "抖音网络异常，暂无法确认登录态，请稍后重试"
    return "unknown", "抖音接口未返回有效登录信息，暂无法确认登录态，请稍后重试"


async def _probe_zhihu(raw: str) -> _ProbeResult:
    resp = await get_shared_http_client().get(
        "https://www.zhihu.com/api/v4/me",
        headers=make_headers("https://www.zhihu.com/", {"Cookie": raw}),
        timeout=12.0, follow_redirects=False,
    )
    if failure := _http_failure("zhihu", resp.status_code):
        return failure
    try:
        payload = _dict(resp.json())
    except ValueError:
        return _risk("zhihu") if _challenge(resp.text) else ("unknown", "知乎接口返回格式异常")
    if any(payload.get(key) for key in ("id", "name", "url_token")):
        return _success("zhihu", raw, payload.get("name") or payload.get("url_token"))
    if _challenge(str(payload.get("error") or payload.get("message") or "")):
        return _risk("zhihu")
    return "unknown", "知乎接口未返回有效登录信息，暂无法确认登录态，请稍后重试"


_PROBES = {
    "bilibili": _probe_bilibili, "heybox": _probe_heybox, "xiaohongshu": _probe_xiaohongshu,
    "douyin": _probe_douyin, "zhihu": _probe_zhihu,
}


def _legacy_probe(probe: Callable[[str], Awaitable[_ProbeResult]]) -> Callable[[str], Awaitable[tuple[bool, str]]]:
    """Keep two-value callers independent of the structured API status."""
    async def check(raw: str) -> tuple[bool, str]:
        status, message = await probe(raw)
        return status == "valid", message

    return check


_bilibili = _legacy_probe(_probe_bilibili)
_heybox = _legacy_probe(_probe_heybox)
_xiaohongshu = _legacy_probe(_probe_xiaohongshu)
_douyin = _legacy_probe(_probe_douyin)
_zhihu = _legacy_probe(_probe_zhihu)


async def probe_platform_cookie(platform: str, raw_cookie: str) -> TestConnectionResponse:
    platform = platform.removeprefix("cookie_")
    target = f"cookie_{platform}"
    if platform not in _PROBES:
        return TestConnectionResponse(ok=False, target=target, message=_sanitize_error_detail("未知测试目标"))
    raw = clean_cookie_header(raw_cookie)
    if not raw:
        message = {
            "bilibili": "尚未配置 B站 SESSDATA",
            "douyin": "尚未配置抖音 Cookie（大多数公开视频无需 Cookie 即可解析）",
        }.get(platform, f"尚未配置{_NAMES[platform]} Cookie")
        return TestConnectionResponse(
            ok=False, target=target, message=_sanitize_error_detail(message), status="unconfigured"
        )

    key = (platform, hashlib.sha256(raw_cookie.encode()).digest())
    lock_key = (asyncio.get_running_loop(), key)
    lock = _locks.setdefault(lock_key, asyncio.Lock())
    async with lock:
        cached = _cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1].model_copy()
        try:
            status, message = await _PROBES[platform](raw)
        except Exception as exc:
            prefix = {"bilibili": "检测异常", "heybox": "小黑盒登录态检测异常"}.get(
                platform, f"{_NAMES[platform]}网络异常，暂无法确认登录态，请稍后重试")
            status, message = "unknown", f"{prefix}: {type(exc).__name__}"
        response = TestConnectionResponse(
            ok=status == "valid", target=target, message=_sanitize_error_detail(message), status=status,
        )
        # Cache only verified live hits (never cache failures/challenges) and skip if cleared mid-flight.
        if _locks.get(lock_key) is lock and response.ok:
            if len(_cache) >= 128:
                _cache.pop(next(iter(_cache)))
            _cache[key] = (time.monotonic() + _TTL, response.model_copy())
        return response
