from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import httpx


# Bounded 30s TTL cache for verified-public DNS hostnames (avoids redundant getaddrinfo across CDN galleries & redirects)
_PUBLIC_HOST_DNS_TTL_SEC = 30.0
_PUBLIC_HOST_DNS_MAX = 512
_public_host_dns_cache: dict[str, float] = {}

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata",
    }
)
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_META_CHARSET_RE = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9._-]+)""",
    re.IGNORECASE,
)


class UnsafeUrlError(ValueError):
    """Raised when a URL targets a disallowed scheme or private/internal network address."""


class ResponseTooLargeError(ValueError):
    """Raised when a streamed HTTP response exceeds the configured byte limit."""


def _decode_response_bytes(content: bytes, content_type: str) -> str:
    ct_lower = content_type.lower()
    if "charset=" in ct_lower:
        part = ct_lower.split("charset=", 1)[1].split(";", 1)[0].strip().strip('"\'')
        if part:
            try:
                return content.decode(part, errors="replace")
            except LookupError:
                return content.decode("utf-8", errors="replace")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        m = _META_CHARSET_RE.search(content[:4096])
        if m:
            meta_enc = m.group(1).decode("ascii", errors="ignore").strip()
            if meta_enc:
                try:
                    return content.decode(meta_enc, errors="replace")
                except LookupError:
                    pass
        try:
            return content.decode("gb18030")
        except UnicodeDecodeError:
            return content.decode("utf-8", errors="replace")


@dataclass
class SafeHttpResponse:
    status_code: int
    url: str
    headers: httpx.Headers
    content: bytes
    _text_cache: str | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def text(self) -> str:
        if self._text_cache is None:
            self._text_cache = _decode_response_bytes(self.content, self.headers.get("content-type", ""))
        return self._text_cache


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    # Unwrap IPv4-mapped IPv6 addresses (e.g., ::ffff:127.0.0.1)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def validate_url_syntax(url: str) -> tuple[str, str]:
    """Synchronously validate scheme and obvious local/private literal hosts."""
    if not url or not isinstance(url, str):
        raise UnsafeUrlError("URL 不能为空")
    raw = url.strip()
    try:
        parsed = urllib.parse.urlparse(raw)
        _ = parsed.port
    except ValueError as exc:
        raise UnsafeUrlError("URL 格式不正确") from exc
    if parsed.username is not None or "\\" in raw or any(ord(c) < 32 for c in raw):
        raise UnsafeUrlError("禁止使用带凭据或控制字符的 URL")
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError(f"不支持的 URL 协议: {scheme or 'empty'}")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "%" in host:
        raise UnsafeUrlError("URL 缺少有效主机名")
    if host in _BLOCKED_HOSTNAMES or any(host.endswith(suf) for suf in _BLOCKED_SUFFIXES):
        raise UnsafeUrlError(f"禁止访问内网或本地主机: {host}")
    # Check literal IP (including integer / hex IPv4 forms handled by ipaddress or socket.inet_aton)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}", host):
            try:
                literal = socket.inet_ntoa(socket.inet_aton(host))
            except OSError as exc:
                raise UnsafeUrlError("无效的数字 IP 地址") from exc
            if not _is_public_ip(literal):
                raise UnsafeUrlError("禁止访问内网/保留 IP 地址") from None
    else:
        if not _is_public_ip(host):
            raise UnsafeUrlError(f"禁止访问内网/保留 IP 地址: {host}")
    return raw, host


async def _resolve_host_infos(host: str) -> list[Any]:
    loop = asyncio.get_running_loop()
    ai_flags = int(getattr(socket, "AI_ADDRCONFIG", 0))
    if ai_flags:
        try:
            return await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM, flags=ai_flags)
        except OSError:
            pass
    return await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)


async def public_addresses(host: str) -> list[str]:
    """Never use cached DNS results for a new socket."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = await asyncio.wait_for(_resolve_host_infos(host), 3.0)
        except (OSError, TimeoutError, UnicodeError) as exc:
            raise UnsafeUrlError("无法验证目标域名") from exc
        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    else:
        addresses = [host]
    if not addresses or any("%" in addr or not _is_public_ip(addr) for addr in addresses):
        _public_host_dns_cache.pop(host, None)
        raise UnsafeUrlError("目标域名未解析到安全的公网地址")
    # Prefer IPv4 ahead of IPv6 (stable sort) to avoid IPv6 blackhole stalls on IPv4-only hosts.
    addresses.sort(key=lambda addr: 1 if ":" in addr else 0)
    return addresses


async def validate_public_url(url: str, *, fresh: bool = False) -> str:
    """Validate that URL uses http(s) and resolves only to public routable IPs (anti-SSRF)."""
    raw, host = validate_url_syntax(url)
    try:
        ipaddress.ip_address(host)
        return raw  # Already verified as public IP literal above
    except ValueError:
        pass

    now = time.monotonic()
    cached_exp = _public_host_dns_cache.get(host)
    if not fresh and cached_exp is not None and now < cached_exp:
        return raw

    if await public_addresses(host):
        if len(_public_host_dns_cache) >= _PUBLIC_HOST_DNS_MAX:
            expired = [h for h, exp in _public_host_dns_cache.items() if now >= exp]
            for h in expired:
                _public_host_dns_cache.pop(h, None)
            if len(_public_host_dns_cache) >= _PUBLIC_HOST_DNS_MAX:
                _public_host_dns_cache.pop(next(iter(_public_host_dns_cache)), None)
        _public_host_dns_cache[host] = now + _PUBLIC_HOST_DNS_TTL_SEC
    return raw


def host_matches_domain(url: str, *domains: str) -> bool:
    """Check parsed hostname strictly equals or is a subdomain of one of `domains`."""
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    for dom in domains:
        d = dom.strip().lower().lstrip(".")
        if host == d or host.endswith("." + d):
            return True
    return False


def sanitize_header_value(value: str | None) -> str:
    """Ensure HTTP header values are clean single-line ASCII so httpx never raises UnicodeEncodeError."""
    if not value:
        return ""
    cleaned = value.replace("\r", "").replace("\n", "").strip()
    try:
        cleaned.encode("ascii")
        return cleaned
    except UnicodeEncodeError:
        return cleaned.encode("ascii", errors="ignore").decode("ascii").strip()


async def safe_http_get(
    client: httpx.AsyncClient | None,
    url: str,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    max_redirects: int = 5,
    drop_auth_on_cross_host: bool = True,
    raise_on_too_large: bool = True,
    timeout: float | httpx.Timeout | None = None,
) -> SafeHttpResponse:
    """SSRF-safe, redirect-validated, streaming byte-capped HTTP GET."""
    from app.core.http_client import get_shared_http_client
    http_client = client or get_shared_http_client()
    current_url = await validate_public_url(url)
    req_headers: dict[str, str] = {}
    if headers:
        for k, v in headers.items():
            sv = sanitize_header_value(v)
            if sv:
                req_headers[k] = sv

    def origin(value: str) -> tuple[str, str, int | None]:
        u = httpx.URL(value)
        return u.scheme, u.host, u.port

    initial_origin = origin(current_url)

    for _ in range(max_redirects + 1):
        if drop_auth_on_cross_host and origin(current_url) != initial_origin:
            req_headers = {k: v for k, v in req_headers.items()
                           if k.lower() not in {"cookie", "authorization", "proxy-authorization", "x-api-key"}}
        hop_headers = dict(req_headers)

        stream_kwargs: dict[str, Any] = {
            "headers": hop_headers or None,
            "follow_redirects": False,
        }
        if timeout is not None:
            stream_kwargs["timeout"] = timeout

        async with http_client.stream("GET", current_url, **stream_kwargs) as resp:
            if resp.status_code in _REDIRECT_STATUSES:
                loc = resp.headers.get("location")
                if not loc:
                    return SafeHttpResponse(
                        status_code=resp.status_code,
                        url=str(resp.url),
                        headers=resp.headers,
                        content=b"",
                    )
                next_url = urllib.parse.urljoin(str(resp.url), loc.strip())
                current_url = await validate_public_url(next_url)
                continue

            cl = resp.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                if raise_on_too_large:
                    raise ResponseTooLargeError(f"响应体积超过上限 ({max_bytes} bytes)")
                return SafeHttpResponse(
                    status_code=resp.status_code,
                    url=str(resp.url),
                    headers=resp.headers,
                    content=b"",
                )

            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    if raise_on_too_large:
                        raise ResponseTooLargeError(f"响应体积超过上限 ({max_bytes} bytes)")
                    return SafeHttpResponse(
                        status_code=resp.status_code,
                        url=str(resp.url),
                        headers=resp.headers,
                        content=b"",
                    )
                buf.extend(chunk)

            return SafeHttpResponse(
                status_code=resp.status_code,
                url=str(resp.url),
                headers=resp.headers,
                content=bytes(buf),
            )

    raise httpx.TooManyRedirects(f"超过最大重定向次数 ({max_redirects})")
