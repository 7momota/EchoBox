from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import re
import secrets
import logging
from functools import lru_cache
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.deps import AppContainer
from app.api.mcp import router as mcp_router
from app.api.v1.app_ota import get_latest_apk_code, watch_app_releases
from app.api.v1.router import v1_router
from app.api.webhooks import router as webhooks_router, shutdown_webhook_tasks
from app.connectors.registry import ConnectorRegistry
from app.core.config import Settings, get_settings
from app.core.crypto import CryptoManager
from app.core.db import Database
from app.core.events import EventBus
from app.core.http_client import close_shared_http_client
from app.core.devices import rate_limit, rate_limit_state
from app.core.security import authenticate
from app.core.response_cache import ResponseCache, accepts_gzip as _accepts_gzip
from app.parsers.heybox_parser import _pw_manager
from app.parsers.registry import ParserRegistry
from app.services.backup_service import BackupService
from app.services.collection_service import CollectionService
from app.services.digest_service import DigestService
from app.services.inquiry_service import InquiryService
from app.services.intelligence_service import IntelligenceService
from app.services.item_service import ItemService
from app.services.llm_service import LLMService
from app.services.queue_worker import QueueWorker
from app.services.radar_service import RadarService
from app.services.settings_service import SettingsService
from app.services.study_service import StudyService
from app.services.todo_service import TodoService
from app.services.token_usage_service import TokenUsageService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent httpx/httpcore from logging query strings containing WeCom corpsecret or access_token
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

APP_VERSION = "4.6.2"

_GZIP_BYPASS_PREFIXES = (
    "/api/v1/media/",
    "/api/v1/app/apk/",
    "/api/v1/settings/backups/",
)


def _compact_css(document: bytes) -> bytes:
    before, css = document.split(b"<style>", 1)
    css, after = css.split(b"</style>", 1)
    # Only remove standalone comments and indentation, never touch CSS strings,
    # calc() operators, descendant combinators or the signed script.
    css = re.sub(rb"(?m)^[ \t]*/\*(?:[^*]|\*(?!/))*\*/[ \t]*$", b"", css)
    css = re.sub(rb"\n[ \t\n]+", b"\n", css)
    return before + b"<style>" + css + b"</style>" + after


def _asgi_accept_encoding(scope: Scope) -> str:
    values: list[bytes] = []
    for k, v in scope.get("headers") or ():
        if k == b"accept-encoding" or k.lower() == b"accept-encoding":
            values.append(v)
    if not values:
        return ""
    if len(values) == 1:
        return values[0].decode("latin-1")
    return b", ".join(values).decode("latin-1")


class SmartGZipMiddleware:
    """Pure-ASGI GZip wrapper that bypasses SSE streams and already-compressed binaries (WebP/ZIP/APK/DB)."""

    def __init__(self, app: ASGIApp, minimum_size: int = 1024, compresslevel: int = 4) -> None:
        self.app = app
        self.gzip_app = GZipMiddleware(app, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            if (
                path == "/"
                or path.endswith("/events/stream")
                or path.endswith(("/export", "/export/all"))
                or path.startswith(_GZIP_BYPASS_PREFIXES)
                or not _accepts_gzip(_asgi_accept_encoding(scope))
            ):
                await self.app(scope, receive, send)
                return
        await self.gzip_app(scope, receive, send)


class TelemetryAndSecurityMiddleware:
    """Zero-overhead pure ASGI middleware (replaces BaseHTTPMiddleware) for timing & security headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        t0 = time.perf_counter()
        request_id = secrets.token_hex(12)
        scope.setdefault("state", {})["request_id"] = request_id
        path = scope.get("path", "")

        async def send_with_headers(message: Message) -> None:
            if message.get("type") == "http.response.start":
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", request_id.encode("ascii")))
                existing = {k.lower() for k, _ in headers}
                if b"x-process-time-ms" not in existing:
                    headers.append((b"x-process-time-ms", f"{elapsed_ms:.1f}".encode("ascii")))
                if b"x-content-type-options" not in existing:
                    headers.append((b"x-content-type-options", b"nosniff"))
                if b"referrer-policy" not in existing:
                    headers.append((b"referrer-policy", b"no-referrer"))
                if b"x-frame-options" not in existing:
                    headers.append((b"x-frame-options", b"DENY"))
                if b"permissions-policy" not in existing:
                    headers.append((b"permissions-policy", b"camera=(), geolocation=(), microphone=(self)"))
                if b"cache-control" not in existing and path.startswith(("/api/", "/mcp", "/webhooks", "/health")):
                    headers.append((b"cache-control", b"private, no-store"))
                message = {**message, "headers": headers}
            await send(message)

        if path.startswith(("/api/", "/mcp")):
            app_obj = scope.get("app")
            if app_obj is not None:
                client = scope.get("client")
                host = client[0] if client else ""
                try:
                    rate_limit_state(app_obj.state, "api", host, 1200)
                except HTTPException as exc:
                    await JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)(
                        scope, receive, send_with_headers
                    )
                    return
        await self.app(scope, receive, send_with_headers)


def build_container(settings: Settings) -> AppContainer:
    db = Database(settings.db_path, mmap_mb=settings.sqlite_mmap_mb)
    crypto = CryptoManager(settings.app_secret)
    event_bus = EventBus()
    connectors = ConnectorRegistry(settings)
    parser_registry = ParserRegistry()
    settings_service = SettingsService(db=db, settings=settings, crypto=crypto)
    usage_service = TokenUsageService(db=db, tz_name=settings.tz)
    backup_service = BackupService(settings=settings)
    llm_service = LLMService(settings_service=settings_service, usage_service=usage_service)
    queue_worker = QueueWorker(
        db=db,
        settings=settings,
        settings_service=settings_service,
        parser_registry=parser_registry,
        llm_service=llm_service,
        connectors=connectors,
        event_bus=event_bus,
        concurrency=3,
    )
    item_service = ItemService(
        db=db,
        settings=settings,
        parser_registry=parser_registry,
        queue_worker=queue_worker,
        llm_service=llm_service,
        event_bus=event_bus,
    )
    collection_service = CollectionService(db=db, item_service=item_service)
    todo_service = TodoService(db=db)
    intelligence_service = IntelligenceService(
        db=db,
        settings=settings,
        item_service=item_service,
        llm_service=llm_service,
        event_bus=event_bus,
        wecom_connector=connectors.wecom,
    )
    radar_service = RadarService(
        db=db,
        settings=settings,
        item_service=item_service,
        event_bus=event_bus,
        settings_service=settings_service,
    )
    queue_worker.add_post_hook(intelligence_service.on_item_completed)
    item_service.set_entity_sync_hook(intelligence_service.sync_item_entities,
                                      intelligence_service.sync_many_item_entities)

    digest_service = DigestService(
        db=db,
        settings=settings,
        settings_service=settings_service,
        llm_service=llm_service,
        wecom_connector=connectors.wecom,
        backup_service=backup_service,
        radar_service=radar_service,
    )
    return AppContainer(
        settings=settings,
        db=db,
        crypto=crypto,
        event_bus=event_bus,
        connectors=connectors,
        parser_registry=parser_registry,
        settings_service=settings_service,
        usage_service=usage_service,
        backup_service=backup_service,
        llm_service=llm_service,
        queue_worker=queue_worker,
        item_service=item_service,
        collection_service=collection_service,
        todo_service=todo_service,
        study_service=StudyService(db, llm_service, settings.tz),
        inquiries=InquiryService(db, llm_service, settings.tz),
        digest_service=digest_service,
        intelligence_service=intelligence_service,
        radar_service=radar_service,
    )


_PLACEHOLDER_TOKENS = ("", "dev-access-token", "change-me-to-a-strong-random-token")
_PLACEHOLDER_SECRETS = ("", "dev-app-secret-change-in-production", "change-me-to-a-32-char-random-secret")


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    settings = custom_settings or get_settings()
    if settings.echobox_edge and (
        settings.access_token.strip() in _PLACEHOLDER_TOKENS or
        settings.app_secret.strip() in _PLACEHOLDER_SECRETS
    ):
        raise RuntimeError("请先为线上服务配置独立的 ACCESS_TOKEN 和 APP_SECRET")
    container = build_container(settings)

    # Ship one self-contained WebView document. Any CSS/JS change must also
    # invalidate the soft-update hash, including when HTML is unchanged.
    web_dir = Path(__file__).resolve().parent / "web"
    ui_files = tuple(web_dir / name for name in (
        "index.html", "study.css", "study.js", "inquiry.css", "inquiry.js", "privacy.js",
        "session.js", "feed.js", "detail.js", "graph.js",
    ))

    @lru_cache(maxsize=1)
    def _bundle(_stamp: tuple[int, ...]) -> tuple[bytes, bytes, str, str]:
        html, style, script, inquiry_css, inquiry_js, privacy_js, *modules = (
            file.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n") for file in ui_files
        )
        document = html.replace(b"/* ECHOBOX_STUDY_STYLE */", style + b"\n" + inquiry_css, 1).replace(
            b"/* ECHOBOX_STUDY_SCRIPT */", b"\n".join((script, inquiry_js, privacy_js)), 1
        )
        for name, source in zip(("SESSION", "FEED", "DETAIL", "GRAPH"), modules, strict=True):
            marker = f"/* ECHOBOX_{name}_SCRIPT */".encode("ascii")
            if document.count(marker) != 1:
                raise ValueError(f"Invalid {name} script marker")
            document = document.replace(marker, source, 1)
        document = _compact_css(document)
        if settings.echobox_edge:
            document = document.replace(b'data-ota-local="1"', b'data-ota-local="1" hidden', 1)
        # Only the exact bundled script may run. No handlers, eval, remote scripts, frames or plugins.
        if document.count(b"<script>") != 1 or document.count(b"</script>") != 1:
            raise ValueError("Invalid EchoBox script bundle")
        inline = document.split(b"<script>", 1)[1].split(b"</script>", 1)[0]
        signature = base64.b64encode(hashlib.sha256(inline).digest()).decode("ascii")
        policy = (
            "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; "
            "frame-src 'none'; form-action 'self'; connect-src 'self'; "
            f"script-src 'sha256-{signature}'; script-src-attr 'none'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob: https:; media-src 'self' blob: data:; font-src 'self' data:"
        )
        ui_hash = hashlib.sha256(document).hexdigest()[:12]
        meta = f'<meta name="echobox-ui-hash" content="{ui_hash}">'.encode("ascii")
        document = document.replace(b"<head>", b"<head>" + meta, 1)
        return document, gzip.compress(document, compresslevel=6, mtime=0), ui_hash, policy

    _edge_ui_cache: tuple[bytes, bytes, str, str] | None = None

    def _ui() -> tuple[bytes, bytes, str, str]:
        nonlocal _edge_ui_cache
        if settings.echobox_edge:
            if _edge_ui_cache is None:
                _edge_ui_cache = _bundle(tuple(file.stat().st_mtime_ns for file in ui_files))
            return _edge_ui_cache
        return _bundle(tuple(file.stat().st_mtime_ns for file in ui_files))

    def _get_ui_hash() -> str:
        try:
            return _ui()[2]
        except FileNotFoundError:
            return ""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from app.parsers import asr_utils

        async def cleanup(callback):
            try:
                await callback()
            except Exception as exc:
                logger.warning("Shutdown of %s failed (%s)", callback.__name__, type(exc).__name__)

        async with AsyncExitStack() as stack:
            def register(callback):
                stack.push_async_callback(cleanup, callback)

            # Register before starting so even partially initialized services unwind.
            register(container.db.close)
            register(close_shared_http_client)
            close_asr = getattr(asr_utils, "close_asr_http_client", None)
            if callable(close_asr):
                register(close_asr)
            register(container.llm_service.close)
            register(_pw_manager.close)

            settings.media_path.mkdir(parents=True, exist_ok=True)
            settings.releases_path.mkdir(parents=True, exist_ok=True)
            try:
                await asyncio.to_thread(_ui)
            except FileNotFoundError:
                logger.debug("UI bundle prewarm skipped: web assets not found")
            container.db.enable_pool()
            await container.db.init()
            try:
                await container.intelligence_service.backfill_entities_if_needed()
            except Exception as exc:
                logger.debug("Initial entity graph backfill skipped: %s", type(exc).__name__)
            register(container.queue_worker.stop)
            await container.queue_worker.start()
            register(container.digest_service.stop_scheduler)
            await container.digest_service.start_scheduler()
            register(shutdown_webhook_tasks)
            if settings.access_token.strip() in _PLACEHOLDER_TOKENS:
                logger.warning("SECURITY WARNING: ACCESS_TOKEN is still set to a default/template value; change it in .env!")
            if settings.app_secret.strip() in _PLACEHOLDER_SECRETS:
                logger.warning("SECURITY WARNING: APP_SECRET is still set to a default/template value; change it in .env!")
            if container.settings_service.kf_gate.mode == "unrestricted":
                logger.warning(
                    "SECURITY NOTE: WeCom KF is enabled without WECOM_KF_ALLOWED_EXTERNAL_USERIDS allowlist."
                )
            logger.info(
                "EchoBox %s started (workers=%d, wecom=%s, wecom_kf=%s, mcp=/mcp, parsers=%d)",
                APP_VERSION,
                container.queue_worker.concurrency,
                container.connectors.wecom.is_enabled(),
                container.connectors.wecom_kf.is_enabled(),
                len(container.parser_registry.list_supported_types()),
            )
            container.event_bus.latest_apk_code = get_latest_apk_code(settings.releases_path)
            release_watcher = asyncio.create_task(watch_app_releases(container))

            async def stop_watcher():
                release_watcher.cancel()
                await asyncio.gather(release_watcher, return_exceptions=True)

            register(stop_watcher)
            yield

    app = FastAPI(
        title="EchoBox Personal Intelligence OS · 接口面板",
        version=APP_VERSION,
        openapi_url=None if settings.echobox_edge else "/openapi.json",
        description=(
            "欢迎使用 **EchoBox 4.4 私人 AI 情报与知识消化助手**！请访问首页 "
            "[EchoBox 智能情报控制台](/)。\n\n"
            "新增原生 **Streamable HTTP MCP 服务端 (`/mcp`)**、**情报知识星图**、**跨源决策研报 & 观点冲突雷达**、"
            "**主动情报雷达 (RSS/Atom/GitHub Releases)** 与 **智能自动路由规则引擎**。\n\n"
            "在本开发者接口页调试时，请先点击右上角 **Authorize** 填入 `.env` 中的 `ACCESS_TOKEN`。"
        ),
        lifespan=lifespan,
    )
    app.state.container = container

    app.add_middleware(SmartGZipMiddleware, minimum_size=1024, compresslevel=4)
    app.add_middleware(TelemetryAndSecurityMiddleware)

    if settings.cors_origins_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins_list,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            expose_headers=["ETag"],
            allow_headers=["Authorization", "If-None-Match", "Content-Type", "Mcp-Session-Id", "MCP-Protocol-Version"],
        )

    app.include_router(webhooks_router)
    app.include_router(mcp_router)
    app.include_router(v1_router)

    @app.get("/", include_in_schema=False)
    async def web_console(request: Request):
        try:
            body, compressed, digest, policy = _ui()
        except FileNotFoundError:
            return HTMLResponse("<h1>EchoBox 正在运行，请访问 /docs</h1>", status_code=503)
        etag = f'"{digest}"'
        headers = {
            "Vary": "Accept-Encoding",
            "Cache-Control": "no-cache, must-revalidate",
            "ETag": etag,
            "Content-Security-Policy": policy,
        }
        if ResponseCache.matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        if _accepts_gzip(request.headers.get("accept-encoding", "")):
            headers["Content-Encoding"] = "gzip"
            body = compressed
        return Response(body, media_type="text/html", headers=headers)

    @app.get("/manifest.json", include_in_schema=False)
    async def pwa_manifest():
        return JSONResponse(
            {
                "name": "EchoBox · Personal Intelligence OS",
                "short_name": "EchoBox",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#ffffff",
                "theme_color": "#ffffff",
                "icons": [
                    {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}
                ],
            },
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/icon.svg", include_in_schema=False)
    async def pwa_icon():
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="16 16 76 76">'
            '<defs>'
            '<linearGradient id="bg" x1="16" y1="16" x2="92" y2="92" gradientUnits="userSpaceOnUse">'
            '<stop offset="0%" stop-color="#FFFFFF"/><stop offset="62%" stop-color="#F7FAFF"/><stop offset="100%" stop-color="#E8F0FE"/>'
            '</linearGradient>'
            '<radialGradient id="halo" cx="52" cy="55" r="35" gradientUnits="userSpaceOnUse">'
            '<stop offset="0%" stop-color="#4285F4" stop-opacity="0.16"/><stop offset="60%" stop-color="#9B72CB" stop-opacity="0.06"/><stop offset="100%" stop-color="#4285F4" stop-opacity="0"/>'
            '</radialGradient>'
            '<linearGradient id="sp" x1="29" y1="30" x2="76" y2="80" gradientUnits="userSpaceOnUse">'
            '<stop offset="0%" stop-color="#1A73E8"/><stop offset="32%" stop-color="#4285F4"/><stop offset="68%" stop-color="#8B64E8"/><stop offset="100%" stop-color="#D96570"/>'
            '</linearGradient>'
            '<radialGradient id="sh" cx="49" cy="52" r="14" gradientUnits="userSpaceOnUse">'
            '<stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.46"/><stop offset="100%" stop-color="#FFFFFF" stop-opacity="0"/>'
            '</radialGradient>'
            '<linearGradient id="a1" x1="60" y1="34" x2="74" y2="48" gradientUnits="userSpaceOnUse">'
            '<stop offset="0%" stop-color="#1A73E8"/><stop offset="100%" stop-color="#06B6D4"/>'
            '</linearGradient>'
            '<linearGradient id="a2" x1="65" y1="28" x2="80" y2="43" gradientUnits="userSpaceOnUse">'
            '<stop offset="0%" stop-color="#4285F4" stop-opacity="0.72"/><stop offset="100%" stop-color="#22D3EE" stop-opacity="0.58"/>'
            '</linearGradient>'
            '<linearGradient id="sw" x1="28" y1="67" x2="41" y2="80" gradientUnits="userSpaceOnUse">'
            '<stop offset="0%" stop-color="#8B64E8"/><stop offset="100%" stop-color="#D96570"/>'
            '</linearGradient>'
            '</defs>'
            '<rect x="16" y="16" width="76" height="76" rx="19" fill="url(#bg)"/>'
            '<circle cx="52.5" cy="55.5" r="35" fill="url(#halo)"/>'
            '<path d="M62.06,35.91 A21.8,21.8 0 0,1 72.09,45.94" fill="none" stroke="url(#a1)" stroke-width="3.6" stroke-linecap="round"/>'
            '<path d="M66.70,30.90 A28.4,28.4 0 0,1 77.10,41.30" fill="none" stroke="url(#a2)" stroke-width="2.8" stroke-linecap="round"/>'
            '<path d="M34.50,67.30 C34.69,70.15 37.85,73.31 40.70,73.50 C37.85,73.69 34.69,76.85 34.50,79.70 C34.31,76.85 31.15,73.69 28.30,73.50 C31.15,73.31 34.31,70.15 34.50,67.30 Z" fill="url(#sw)"/>'
            '<path d="M52.50,30.00 C53.27,40.96 67.03,54.73 78.00,55.50 C67.03,56.27 53.27,70.03 52.50,81.00 C51.73,70.03 37.96,56.27 27.00,55.50 C37.96,54.73 51.73,40.96 52.50,30.00 Z" fill="url(#sp)"/>'
            '<path d="M51.90,41.40 C52.30,47.61 59.19,54.49 65.40,54.90 C59.19,55.30 52.30,62.19 51.90,68.40 C51.49,62.19 44.61,55.30 38.40,54.90 C44.61,54.49 51.49,47.61 51.90,41.40 Z" fill="url(#sh)"/>'
            '</svg>'
        )
        return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/health", tags=["6. 内部与回调（图片 / 企微 / 健康检查）"], summary="检查服务运行状态")
    async def health(request: Request) -> dict:
        auth = request.headers.get("authorization", "")
        ip = request.client.host if request.client else ""
        rate_limit(request, "health", ip, 600)
        logged_in = auth.startswith("Bearer ") and await authenticate(request, auth[7:].strip())
        if "authorization" in request.headers and not logged_in:
            rate_limit(request, "auth", ip, 60)
        if settings.echobox_edge and not logged_in:
            return {"status": "ok", "version": APP_VERSION, "ui_hash": _get_ui_hash()}
        return {
            "status": "ok",
            "version": APP_VERSION,
            "ui_hash": _get_ui_hash(),
            "latest_apk_code": get_latest_apk_code(settings.releases_path),
            "worker_running": container.queue_worker.is_running,
            "worker_concurrency": container.queue_worker.concurrency,
            "worker_active": container.queue_worker.active_count,
            "queue_pending": container.queue_worker.pending_count,
            "sse_clients": container.event_bus.subscriber_count,
            "scheduler_running": container.digest_service.is_scheduler_running,
            "wecom_enabled": settings.wecom_enabled,
            "wecom_kf_enabled": settings.wecom_kf_enabled,
            "mcp_enabled": True,
            "radar_enabled": True,
        }

    return app


app = create_app()
