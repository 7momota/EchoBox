from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_shared_client: httpx.AsyncClient | None = None
_shared_loop: asyncio.AbstractEventLoop | None = None

_DEFAULT_LIMITS = httpx.Limits(
    max_connections=64,
    max_keepalive_connections=24,
    keepalive_expiry=30.0,
)
_DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=8.0)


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
        limits=_DEFAULT_LIMITS,
        timeout=_DEFAULT_TIMEOUT,
        follow_redirects=False,
    )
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
