from __future__ import annotations

import asyncio
import logging
from typing import Any

from http.cookiejar import DefaultCookiePolicy

import httpcore
import httpx

from app.core.net_guard import public_addresses

logger = logging.getLogger(__name__)

_shared_client: httpx.AsyncClient | None = None
_shared_loop: asyncio.AbstractEventLoop | None = None

_DEFAULT_LIMITS = httpx.Limits(
    max_connections=64,
    max_keepalive_connections=24,
    keepalive_expiry=30.0,
)
_DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=8.0)


class PublicBackend(httpcore.AnyIOBackend):
    """Only the TCP destination changes. TLS SNI, Host and pool keys retain the origin."""

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            async with asyncio.timeout(timeout):
                addresses = await public_addresses(host)
                for idx, address in enumerate(addresses):
                    try:
                        return await super().connect_tcp(
                            address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                        )
                    except httpcore.ConnectError:
                        if idx + 1 == len(addresses):
                            raise
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("Timed out connecting to public host") from exc
        raise httpcore.ConnectError("No public addresses")


class PublicTransport(httpx.AsyncHTTPTransport):
    def __init__(self) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            network_backend=PublicBackend(),
            max_connections=_DEFAULT_LIMITS.max_connections,
            max_keepalive_connections=_DEFAULT_LIMITS.max_keepalive_connections,
            keepalive_expiry=_DEFAULT_LIMITS.keepalive_expiry,
        )


class _NoCookieStorage(DefaultCookiePolicy):
    def set_ok(self, cookie, request) -> bool:
        return False


def get_shared_http_client() -> httpx.AsyncClient:
    """Return a loop-bound pooled httpx.AsyncClient with persistent keep-alive connections.

    Callers MUST NOT mutate ``client.cookies`` or ``client.headers`` on the shared instance;
    pass per-request ``headers=`` / ``cookies=`` / ``timeout=`` instead.
    """
    global _shared_client, _shared_loop
    loop = asyncio.get_running_loop()
    if _shared_client is not None and not _shared_client.is_closed and _shared_loop is loop:
        return _shared_client

    _shared_client = httpx.AsyncClient(
        transport=PublicTransport(),
        trust_env=False,
        timeout=_DEFAULT_TIMEOUT,
        follow_redirects=False,
    )
    _shared_client.cookies.jar.set_policy(_NoCookieStorage())
    _shared_loop = loop
    return _shared_client


async def close_shared_http_client() -> None:
    """Close the pooled HTTP client cleanly during application shutdown."""
    global _shared_client, _shared_loop
    client = _shared_client
    _shared_client = None
    _shared_loop = None
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception as exc:
            logger.debug("Ignoring error closing shared HTTP client: %s", exc)


def get_http_pool_stats() -> dict[str, Any]:
    """Expose lightweight diagnostics about the shared HTTP pool."""
    active = _shared_client is not None and not _shared_client.is_closed
    return {
        "pooled": active,
        "max_connections": _DEFAULT_LIMITS.max_connections,
        "max_keepalive_connections": _DEFAULT_LIMITS.max_keepalive_connections,
    }
