from __future__ import annotations

import asyncio
import json
import logging
import time
import weakref
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.core.net_guard import (
    UnsafeUrlError,
    host_matches_domain,
    validate_public_url,
    validate_url_syntax,
)
from app.parsers.common import DESKTOP_CHROME_UA, build_playwright_cookies, make_headers

logger = logging.getLogger(__name__)

_ABORTED_RESOURCE_TYPES = frozenset({"media", "font", "image"})
_SUBRESOURCE_HOST_TTL_SEC = 20.0
_SUBRESOURCE_HOST_CACHE_MAX = 128

_CONTEXT_SEMS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_context_sem() -> asyncio.Semaphore:
    """Loop-aware global concurrency guard (1 active Playwright context) to prevent ECS OOM."""
    loop = asyncio.get_running_loop()
    sem = _CONTEXT_SEMS.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _CONTEXT_SEMS[loop] = sem
    return sem


async def _guard_request(
    route: Any, verified_hosts: dict[str, float] | None = None, *, allow_stylesheets: bool = False
) -> None:
    req = route.request
    resource_type = str(getattr(req, "resource_type", "") or "").lower()
    if resource_type in _ABORTED_RESOURCE_TYPES:
        await route.abort()
        return

    req_url = str(getattr(req, "url", "") or "")
    try:
        _, host = validate_url_syntax(req_url)
    except (UnsafeUrlError, ValueError):
        await route.abort()
        return

    # CSS chunk loaders require onload. No network request or DNS lookup for the synthetic response.
    if resource_type == "stylesheet" and not allow_stylesheets:
        await route.fulfill(status=200, content_type="text/css", body="")
        return

    is_nav = False
    nav_fn = getattr(req, "is_navigation_request", None)
    if callable(nav_fn):
        try:
            is_nav = bool(nav_fn())
        except Exception:
            is_nav = True
    is_redirect = bool(getattr(req, "redirected_from", None))
    is_document = (resource_type == "document") or is_nav or is_redirect

    if verified_hosts is not None and not is_document:
        if verified_hosts.get(host, 0.0) > time.monotonic():
            await route.continue_()
            return

    try:
        await validate_public_url(req_url, fresh=True)
    except (UnsafeUrlError, ValueError):
        if verified_hosts is not None:
            verified_hosts.pop(host, None)
        await route.abort()
        return

    if verified_hosts is not None:
        if len(verified_hosts) >= _SUBRESOURCE_HOST_CACHE_MAX:
            verified_hosts.clear()
        verified_hosts[host] = time.monotonic() + _SUBRESOURCE_HOST_TTL_SEC
    await route.continue_()


async def _guarded_page(context: Any, *, allow_stylesheets: bool = False) -> Any:
    verified_hosts: dict[str, float] = {}

    async def _route_handler(route: Any) -> None:
        await _guard_request(route, verified_hosts=verified_hosts, allow_stylesheets=allow_stylesheets)

    await context.route("**/*", _route_handler)
    await context.route_web_socket("**/*", lambda ws: ws.close())
    return await context.new_page()


_BROWSER_HEADERS = make_headers()
_TREE_FIELDS = ("title", "text", "description", "content", "article", "imgs", "images", "img_list", "pics")


def _tree_ready(data: dict[str, Any]) -> bool:
    status = data.get("status")
    if not isinstance(status, str) or not status.strip():
        return False
    if status.strip().lower() != "ok":
        return True
    result = data.get("result")
    link = result.get("link") if isinstance(result, dict) else None
    if not isinstance(link, dict):
        return False
    for key in _TREE_FIELDS:
        value = link.get(key)
        if isinstance(value, str) and value.strip() not in ("", "[]", "{}", "null"):
            return True
        if isinstance(value, (list, dict)) and value:
            return True
    return False


async def _response_dict(resp: Any) -> dict[str, Any] | None:
    try:
        headers = resp.headers or {}
        if any(k.lower() == "content-type" and "json" in v.lower() for k, v in headers.items()):
            data = await resp.json()
        else:
            body = (await resp.body()).lstrip()
            if not body.startswith(b"{"):
                return None
            data = json.loads(body)
        return data if isinstance(data, dict) else None
    except Exception:
        # Redirects, canceled downloads and pages closed during the callback have no usable body.
        return None


async def _read_page(value: Awaitable[str], timeout: float = 8.0) -> str:
    try:
        return await asyncio.wait_for(value, timeout)
    except Exception:
        return ""


@dataclass
class RenderedHeyboxResult:
    html: str = ""
    inner_text: str = ""
    page_title: str = ""
    tree_json: dict[str, Any] | None = None
    collection_detail_json: dict[str, Any] | None = None
    collection_links_json: dict[str, Any] | None = None


@dataclass
class RenderedDouyinResult:
    final_url: str = ""
    page_title: str = ""
    html: str = ""
    aweme_detail: dict[str, Any] | None = None
    comments: list[dict[str, Any]] = field(default_factory=list)
    hit_login_wall: bool = False


class LazyPlaywrightManager:
    """Memory-friendly singleton Playwright browser that auto-closes after idle timeout."""

    def __init__(self, idle_timeout_sec: int = 60) -> None:
        self.idle_timeout_sec = idle_timeout_sec
        self._lock = asyncio.Lock()
        self._pw: Any = None
        self._browser: Any = None
        self._active_pages: int = 0
        self._last_used: float = 0.0
        self._reaper_task: asyncio.Task[None] | None = None

    async def _launch_browser(self, pw: Any) -> Any:
        launch_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-software-rasterizer",
            "--disable-extensions",
            "--disable-background-networking",
            "--mute-audio",
            "--no-first-run",
            "--renderer-process-limit=2",
            "--disable-blink-features=AutomationControlled",
            "--js-flags=--max-old-space-size=256",
        ]
        attempts: list[dict[str, Any]] = [
            {"headless": True, "args": launch_args},
            {"headless": True, "channel": "msedge", "args": launch_args},
            {"headless": True, "channel": "chrome", "args": launch_args},
        ]
        last_err: Exception | None = None
        for kwargs in attempts:
            try:
                return await pw.chromium.launch(**kwargs)
            except Exception as exc:
                last_err = exc
                logger.debug("Playwright launch attempt %s failed: %s", kwargs.get("channel", "bundled"), type(exc).__name__)
        raise RuntimeError(f"Unable to launch any Chromium/Edge/Chrome browser: {last_err}")

    @asynccontextmanager
    async def _browser_session(
        self, cookie_header: str = "", cookie_domain: str = "", *,
        viewport: dict[str, int] | None = None, stealth: bool = True,
    ) -> AsyncIterator[Any]:
        from playwright.async_api import async_playwright

        async with _get_context_sem():
            async with self._lock:
                if self._browser is None or not self._browser.is_connected():
                    await self._close_locked()
                    try:
                        self._pw = await async_playwright().start()
                        self._browser = await self._launch_browser(self._pw)
                    except BaseException:
                        await self._close_locked()
                        raise
                browser = self._browser
                self._active_pages += 1
                self._last_used = time.monotonic()
                if self._reaper_task is None or self._reaper_task.done():
                    self._reaper_task = asyncio.create_task(self._idle_reaper())

            context = None
            try:
                context = await browser.new_context(
                    service_workers="block", user_agent=DESKTOP_CHROME_UA, locale="zh-CN",
                    **({"viewport": viewport} if viewport else {}),
                )
                if stealth:
                    await context.add_init_script(
                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                    )
                cookies = build_playwright_cookies(cookie_header, cookie_domain)
                if cookies:
                    await context.add_cookies(cookies)
                yield await _guarded_page(context)
            finally:
                try:
                    if context is not None:
                        with suppress(Exception):
                            await context.close()
                finally:
                    async with self._lock:
                        self._active_pages -= 1
                        self._last_used = time.monotonic()

    async def fetch_heybox_page(self, url: str, cookie_header: str = "") -> RenderedHeyboxResult | None:
        try:
            url = await validate_public_url(url)
            async with self._browser_session(cookie_header, ".xiaoheihe.cn") as page:
                result = RenderedHeyboxResult()
                ready = asyncio.Event()
                collection = "content_collection" in url or "collection_detail" in url

                async def _on_response(resp: Any) -> None:
                    if ready.is_set() or not host_matches_domain(resp.url, "xiaoheihe.cn"):
                        return
                    path = urlsplit(resp.url).path.rstrip("/")
                    if not collection:
                        if not path.endswith("/link/tree"):
                            return
                        data = await _response_dict(resp)
                        if data and _tree_ready(data) and not ready.is_set():
                            result.tree_json = data
                            ready.set()
                    elif path.endswith("/article_collection/get_collection_detail"):
                        result.collection_detail_json = await _response_dict(resp)
                    elif path.endswith("/article_collection/get_link_list"):
                        result.collection_links_json = await _response_dict(resp)
                    if result.collection_detail_json is not None and result.collection_links_json is not None:
                        ready.set()

                page.on("response", _on_response)
                with suppress(Exception):
                    await page.goto(url, wait_until="commit" if collection else "domcontentloaded",
                                    timeout=15000 if collection else 20000)
                with suppress(TimeoutError):
                    await asyncio.wait_for(ready.wait(), timeout=12.0)
                if not ready.is_set():
                    await page.wait_for_timeout(400)
                    result.page_title = await _read_page(page.title())
                    result.html = await _read_page(page.content())
                    result.inner_text = (await _read_page(page.inner_text("body"))).strip()
                return result
        except Exception as exc:
            logger.warning("Playwright HeyBox fetch failed: %s", type(exc).__name__)
            return None

    async def fetch_intercepted_json(
        self,
        url: str,
        *,
        cookie_header: str = "",
        cookie_domain: str = "",
        url_substrings: tuple[str, ...],
        timeout_sec: float = 10.0,
        wait_until: str = "domcontentloaded",
        capture_html: bool = False,
    ) -> tuple[list[tuple[str, dict[str, Any]]], str] | None:
        collected: list[tuple[str, dict[str, Any]]] = []
        failed = False
        html = ""
        first = asyncio.Event()

        async def _on_response(resp: Any) -> None:
            if any(part in resp.url for part in url_substrings):
                data = await _response_dict(resp)
                if data is not None:
                    collected.append((resp.url, data))
                    first.set()

        try:
            url = await validate_public_url(url)
            async with self._browser_session(cookie_header, cookie_domain) as page:
                page.on("response", _on_response)
                # A slow DOMContentLoaded must not delay a response already captured.
                navigation = asyncio.create_task(
                    page.goto(url, wait_until=wait_until, timeout=max(1, int(timeout_sec * 1000)))
                )
                response_ready = asyncio.create_task(first.wait())
                try:
                    with suppress(TimeoutError):
                        async with asyncio.timeout(timeout_sec):
                            await asyncio.wait((navigation, response_ready), return_when=asyncio.FIRST_COMPLETED)
                            if navigation.done() and (navigation.cancelled() or navigation.exception()):
                                failed = True
                            else:
                                await response_ready
                                await asyncio.sleep(0.6)
                    if capture_html and not failed:
                        html = await _read_page(page.content(), timeout=2.0)
                finally:
                    navigation.cancel()
                    response_ready.cancel()
                    nav_result, _ = await asyncio.gather(navigation, response_ready, return_exceptions=True)
                    if isinstance(nav_result, Exception) or (navigation.cancelled() and not html):
                        failed = True
        except Exception as exc:
            logger.warning("Playwright interception failed: %s", type(exc).__name__)
            return None
        if failed and not collected:
            return None
        return collected.copy(), html

    async def fetch_rendered_html(
        self,
        url: str,
        cookie_header: str = "",
        cookie_domain: str = "",
    ) -> str | None:
        try:
            url = await validate_public_url(url)
            async with self._browser_session(cookie_header, cookie_domain) as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                with suppress(Exception):
                    await page.wait_for_function(
                        """() => Boolean(
                            window.__INITIAL_STATE__
                            || document.getElementById('js-initialData')
                            || (document.body && document.body.innerText
                                && document.body.innerText.trim().length > 200)
                        )""",
                        timeout=2500,
                    )
                return await asyncio.wait_for(page.content(), timeout=8.0)
        except Exception as exc:
            logger.warning("Playwright generic render failed: %s", type(exc).__name__)
            return None

    async def fetch_douyin_page(self, url: str, cookie_header: str = "") -> RenderedDouyinResult | None:
        try:
            url = await validate_public_url(url)
            async with self._browser_session(
                cookie_header, ".douyin.com", viewport={"width": 1280, "height": 800}
            ) as page:
                result = RenderedDouyinResult(final_url=url)
                got_detail = asyncio.Event()

                async def _on_response(resp: Any) -> None:
                    if "verifycenter/captcha" in resp.url:
                        result.hit_login_wall = True
                        got_detail.set()
                        return
                    if not host_matches_domain(resp.url, "douyin.com"):
                        return
                    if "/aweme/v1/web/aweme/detail/" in resp.url:
                        data = await _response_dict(resp)
                        if data and isinstance(data.get("aweme_detail"), dict) and result.aweme_detail is None:
                            result.aweme_detail = data["aweme_detail"]
                            got_detail.set()
                    elif "/aweme/v1/web/comment/list/" in resp.url:
                        data = await _response_dict(resp)
                        if data and isinstance(data.get("comments"), list):
                            for comment in data["comments"]:
                                if isinstance(comment, dict) and len(result.comments) < 15:
                                    result.comments.append(comment)

                page.on("response", _on_response)
                with suppress(Exception):
                    await page.goto(url, wait_until="commit", timeout=15000)
                with suppress(TimeoutError):
                    await asyncio.wait_for(got_detail.wait(), timeout=30.0)
                if not result.hit_login_wall:
                    await page.wait_for_timeout(1000)
                result.final_url = page.url or url
                if result.hit_login_wall:
                    return result
                result.page_title = await _read_page(page.title(), 5.0)
                if result.aweme_detail is None:
                    result.html = await _read_page(page.content(), 6.0)
                    if any(k in result.page_title.lower() for k in ("验证码", "安全验证", "登录", "captcha")):
                        result.hit_login_wall = True
                return result
        except Exception as exc:
            logger.warning("Playwright Douyin fetch failed: %s", type(exc).__name__)
            return None

    async def _idle_reaper(self) -> None:
        try:
            while True:
                await asyncio.sleep(15)
                async with self._lock:
                    if self._browser is None:
                        return
                    if self._active_pages > 0:
                        continue
                    if not self._browser.is_connected() or (time.monotonic() - self._last_used >= self.idle_timeout_sec):
                        logger.info("Closing idle Playwright browser to free server RAM")
                        await self._close_locked()
                        return
        except asyncio.CancelledError:
            return

    async def close(self) -> None:
        reaper = None
        async with self._lock:
            reaper = self._reaper_task
            self._reaper_task = None
            await self._close_locked()
        if reaper is not None and not reaper.done():
            reaper.cancel()
            try:
                await reaper
            except asyncio.CancelledError:
                pass

    async def _close_locked(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None


_pw_manager = LazyPlaywrightManager()
