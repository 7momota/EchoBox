from __future__ import annotations

import asyncio
import logging
import time
import weakref
from dataclasses import dataclass, field
from typing import Any

from app.core.net_guard import (
    UnsafeUrlError,
    sanitize_header_value,
    validate_public_url,
    validate_url_syntax,
)

logger = logging.getLogger(__name__)

_BLOCKED_RESOURCE_TYPES = frozenset({"media", "font", "image", "stylesheet"})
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


async def _guard_request(route: Any, verified_hosts: dict[str, float] | None = None) -> None:
    req = route.request
    resource_type = str(getattr(req, "resource_type", "") or "").lower()
    if resource_type in _BLOCKED_RESOURCE_TYPES:
        await route.abort()
        return

    req_url = str(getattr(req, "url", "") or "")
    try:
        _, host = validate_url_syntax(req_url)
    except (UnsafeUrlError, ValueError):
        await route.abort()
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


async def _guarded_page(context: Any) -> Any:
    verified_hosts: dict[str, float] = {}

    async def _route_handler(route: Any) -> None:
        await _guard_request(route, verified_hosts=verified_hosts)

    await context.route("**/*", _route_handler)
    await context.route_web_socket("**/*", lambda ws: ws.close())
    return await context.new_page()


# Desktop UA keeps www.xiaoheihe.cn/app/bbs/link/<id> on PC web (x_client_type=web),
# matching the user's browser Cookie instead of redirecting to mobile H5 weboutapp.
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}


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
                logger.debug("Playwright launch attempt %s failed: %s", kwargs.get("channel", "bundled"), exc)
        raise RuntimeError(f"Unable to launch any Chromium/Edge/Chrome browser: {last_err}")

    async def fetch_heybox_page(self, url: str, cookie_header: str = "") -> RenderedHeyboxResult | None:
        try:
            url = await validate_public_url(url)
        except Exception as exc:
            logger.warning("Playwright blocked unsafe URL %s: %s", url, exc)
            return None

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.info("Playwright is not installed; skipping headless fallback")
            return None

        async with _get_context_sem():
            browser: Any = None
            async with self._lock:
                try:
                    if self._browser is None or not self._browser.is_connected():
                        await self._close_locked()
                        self._pw = await async_playwright().start()
                        self._browser = await self._launch_browser(self._pw)
                    browser = self._browser
                    self._active_pages += 1
                    self._last_used = time.monotonic()
                    if self._reaper_task is None or self._reaper_task.done():
                        self._reaper_task = asyncio.create_task(self._idle_reaper())
                except Exception as exc:
                    logger.warning("Playwright browser launch failed (%s); falling back gracefully", exc)
                    await self._close_locked()
                    return None

            context = None
            try:
                context = await browser.new_context(
                    service_workers="block",
                    user_agent=_BROWSER_HEADERS["User-Agent"],
                    locale="zh-CN",
                )
                if cookie_header:
                    cleaned_ck = sanitize_header_value(cookie_header)
                    if cleaned_ck.lower().startswith("cookie:"):
                        cleaned_ck = cleaned_ck.split(":", 1)[1].strip()
                    pw_cookies = []
                    for pair in cleaned_ck.split(";"):
                        if "=" in pair:
                            k, v = pair.split("=", 1)
                            k, v = k.strip(), v.strip()
                            if k:
                                pw_cookies.append(
                                    {"name": k, "value": v, "domain": ".xiaoheihe.cn", "path": "/"}
                                )
                    if pw_cookies:
                        await context.add_cookies(pw_cookies)

                page = await _guarded_page(context)
                result = RenderedHeyboxResult()
                got_tree = asyncio.Event()
                got_collection = asyncio.Event()
                is_collection_url = "content_collection" in url or "collection_detail" in url

                async def _on_response(resp: Any) -> None:
                    try:
                        resp_url = resp.url or ""
                        if "xiaoheihe.cn" not in resp_url:
                            return
                        ct = (resp.headers or {}).get("content-type", "")
                        if "json" not in ct.lower():
                            return
                        if "link/tree" in resp_url:
                            data = await resp.json()
                            if not isinstance(data, dict):
                                return
                            if result.tree_json is None or (
                                isinstance(data.get("result"), dict) and "link" in data["result"]
                            ):
                                result.tree_json = data
                                got_tree.set()
                        elif "article_collection/get_collection_detail" in resp_url:
                            data = await resp.json()
                            if isinstance(data, dict):
                                result.collection_detail_json = data
                                if result.collection_links_json is not None:
                                    got_collection.set()
                        elif "article_collection/get_link_list" in resp_url:
                            data = await resp.json()
                            if isinstance(data, dict):
                                result.collection_links_json = data
                                if result.collection_detail_json is not None:
                                    got_collection.set()
                    except Exception:
                        pass

                page.on("response", _on_response)
                if is_collection_url:
                    await page.goto(url, wait_until="commit", timeout=15000)
                    try:
                        await asyncio.wait_for(got_collection.wait(), timeout=12.0)
                    except asyncio.TimeoutError:
                        pass
                else:
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    except Exception:
                        # Fallback gracefully if a slow third-party asset stalls domcontentloaded
                        pass
                    try:
                        await asyncio.wait_for(got_tree.wait(), timeout=12.0)
                    except asyncio.TimeoutError:
                        pass

                # Fast exit: skip blind sleep & DOM serialization when structured API JSON is already captured
                if got_tree.is_set() or (is_collection_url and got_collection.is_set()):
                    return result

                await page.wait_for_timeout(400)
                try:
                    result.page_title = await asyncio.wait_for(page.title(), timeout=8.0)
                except Exception:
                    result.page_title = ""
                try:
                    result.html = await asyncio.wait_for(page.content(), timeout=8.0)
                except Exception:
                    result.html = ""
                try:
                    result.inner_text = (await asyncio.wait_for(page.inner_text("body"), timeout=8.0)).strip()
                except Exception:
                    result.inner_text = ""

                return result
            except Exception as exc:
                logger.warning("Playwright fallback failed for %s: %s", url, exc)
                return None
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                async with self._lock:
                    self._active_pages = max(0, self._active_pages - 1)
                    self._last_used = time.monotonic()

    async def fetch_rendered_html(
        self,
        url: str,
        cookie_header: str = "",
        cookie_domain: str = "",
    ) -> str | None:
        """Generic SSRF-safe Playwright page render helper shared by JS-heavy parsers (Xiaohongshu / Zhihu)."""
        try:
            url = await validate_public_url(url)
        except Exception as exc:
            logger.warning("Playwright blocked unsafe URL %s: %s", url, exc)
            return None

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return None

        async with _get_context_sem():
            browser: Any = None
            async with self._lock:
                try:
                    if self._browser is None or not self._browser.is_connected():
                        await self._close_locked()
                        self._pw = await async_playwright().start()
                        self._browser = await self._launch_browser(self._pw)
                    browser = self._browser
                    self._active_pages += 1
                    self._last_used = time.monotonic()
                    if self._reaper_task is None or self._reaper_task.done():
                        self._reaper_task = asyncio.create_task(self._idle_reaper())
                except Exception as exc:
                    logger.warning("Playwright launch failed (%s); skipping", exc)
                    await self._close_locked()
                    return None

            context = None
            try:
                context = await browser.new_context(
                    service_workers="block",
                    user_agent=_BROWSER_HEADERS["User-Agent"],
                    locale="zh-CN",
                )
                if cookie_header and cookie_domain:
                    cleaned_ck = sanitize_header_value(cookie_header)
                    if cleaned_ck.lower().startswith("cookie:"):
                        cleaned_ck = cleaned_ck.split(":", 1)[1].strip()
                    pw_cookies = []
                    for pair in cleaned_ck.split(";"):
                        if "=" in pair:
                            k, v = pair.split("=", 1)
                            k, v = k.strip(), v.strip()
                            if k:
                                pw_cookies.append(
                                    {"name": k, "value": v, "domain": cookie_domain, "path": "/"}
                                )
                    if pw_cookies:
                        await context.add_cookies(pw_cookies)

                page = await _guarded_page(context)
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                try:
                    await page.wait_for_function(
                        """() => Boolean(
                            window.__INITIAL_STATE__
                            || document.getElementById('js-initialData')
                            || (document.body && document.body.innerText
                                && document.body.innerText.trim().length > 200)
                        )""",
                        timeout=2500,
                    )
                except Exception:
                    pass
                return await asyncio.wait_for(page.content(), timeout=8.0)
            except Exception as exc:
                logger.warning("Playwright generic render failed for %s: %s", url, exc)
                return None
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                async with self._lock:
                    self._active_pages = max(0, self._active_pages - 1)
                    self._last_used = time.monotonic()

    async def fetch_douyin_page(self, url: str, cookie_header: str = "") -> RenderedDouyinResult | None:
        """Load a Douyin desktop page via shared Chromium, aborting heavy media streams and intercepting aweme/detail JSON."""
        try:
            url = await validate_public_url(url)
        except Exception as exc:
            logger.warning("Playwright blocked unsafe Douyin URL %s: %s", url, exc)
            return None

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.info("Playwright is not installed; skipping Douyin Playwright fetch")
            return None

        async with _get_context_sem():
            browser: Any = None
            async with self._lock:
                try:
                    if self._browser is None or not self._browser.is_connected():
                        await self._close_locked()
                        self._pw = await async_playwright().start()
                        self._browser = await self._launch_browser(self._pw)
                    browser = self._browser
                    self._active_pages += 1
                    self._last_used = time.monotonic()
                    if self._reaper_task is None or self._reaper_task.done():
                        self._reaper_task = asyncio.create_task(self._idle_reaper())
                except Exception as exc:
                    logger.warning("Playwright launch failed for Douyin (%s); falling back gracefully", exc)
                    await self._close_locked()
                    return None

            context = None
            try:
                context = await browser.new_context(
                    service_workers="block",
                    user_agent=_BROWSER_HEADERS["User-Agent"],
                    viewport={"width": 1280, "height": 800},
                    locale="zh-CN",
                )
                await context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                if cookie_header:
                    cleaned_ck = sanitize_header_value(cookie_header)
                    if cleaned_ck.lower().startswith("cookie:"):
                        cleaned_ck = cleaned_ck.split(":", 1)[1].strip()
                    pw_cookies = []
                    for pair in cleaned_ck.split(";"):
                        if "=" in pair:
                            k, v = pair.split("=", 1)
                            k, v = k.strip(), v.strip()
                            if k:
                                pw_cookies.append(
                                    {"name": k, "value": v, "domain": ".douyin.com", "path": "/"}
                                )
                    if pw_cookies:
                        await context.add_cookies(pw_cookies)

                page = await _guarded_page(context)

                result = RenderedDouyinResult(final_url=url)
                got_detail = asyncio.Event()

                async def _on_response(resp: Any) -> None:
                    try:
                        resp_url = resp.url or ""
                        if "verifycenter/captcha" in resp_url:
                            result.hit_login_wall = True
                            got_detail.set()
                            return
                        if "douyin.com" not in resp_url:
                            return
                        ct = (resp.headers or {}).get("content-type", "")
                        if "json" not in ct.lower():
                            return
                        if "/aweme/v1/web/aweme/detail/" in resp_url:
                            data = await resp.json()
                            if isinstance(data, dict) and isinstance(data.get("aweme_detail"), dict):
                                if result.aweme_detail is None:
                                    result.aweme_detail = data["aweme_detail"]
                                    got_detail.set()
                        elif "/aweme/v1/web/comment/list/" in resp_url:
                            data = await resp.json()
                            if isinstance(data, dict) and isinstance(data.get("comments"), list):
                                for c in data["comments"]:
                                    if isinstance(c, dict) and len(result.comments) < 15:
                                        result.comments.append(c)
                    except Exception:
                        pass

                page.on("response", _on_response)
                try:
                    await page.goto(url, wait_until="commit", timeout=15000)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(got_detail.wait(), timeout=30.0)
                except asyncio.TimeoutError:
                    pass

                if not result.hit_login_wall:
                    await page.wait_for_timeout(1000)
                result.final_url = page.url or url
                if result.hit_login_wall:
                    return result
                try:
                    result.page_title = await asyncio.wait_for(page.title(), timeout=5.0)
                except Exception:
                    result.page_title = ""
                if result.aweme_detail is None:
                    try:
                        result.html = await asyncio.wait_for(page.content(), timeout=6.0)
                    except Exception:
                        result.html = ""
                    low_title = (result.page_title or "").lower()
                    if any(k in result.page_title for k in ("验证码", "安全验证", "登录")) or "captcha" in low_title:
                        result.hit_login_wall = True
                return result
            except Exception as exc:
                logger.warning("Playwright Douyin fetch failed for %s: %s", url, exc)
                return None
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                async with self._lock:
                    self._active_pages = max(0, self._active_pages - 1)
                    self._last_used = time.monotonic()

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
