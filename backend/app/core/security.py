from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings

MEDIA_SESSION_COOKIE = "echobox_session"

_bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="访问密钥 (ACCESS_TOKEN)",
    description="请粘贴 .env 文件里的 ACCESS_TOKEN（无需手动加 Bearer 前缀）",
)


def _resolve_settings(request: Request) -> Settings:
    container = getattr(request.app.state, "container", None)
    if container is not None:
        return container.settings
    return get_settings()


def _verify_token(candidate: str | None, expected: str) -> bool:
    exp = (expected or "").strip()
    if not candidate or not exp:
        return False
    return secrets.compare_digest(candidate.strip().encode("utf-8"), exp.encode("utf-8"))


MEDIA_SESSION_TTL = 12 * 3600


def _session_mac(settings: Settings, value: str) -> str:
    message = ("echobox-media-v2:" + value + ":" + settings.access_token.strip()).encode()
    return hmac.new(settings.app_secret.encode(), message, hashlib.sha256).hexdigest()


def make_media_session_value(settings: Settings) -> str:
    # A fresh nonce for every login, with a server-enforced expiry independent of the browser.
    value = f"{int(time.time()) + MEDIA_SESSION_TTL}.{secrets.token_hex(16)}"
    return f"{value}.{_session_mac(settings, value)}"


def verify_media_session_cookie(cookie_val: str | None, settings: Settings) -> bool:
    if not cookie_val or not cookie_val.isascii() or len(cookie_val) > 112:
        return False
    parts = cookie_val.split(".")
    if len(parts) != 3 or not parts[0].isdigit() or len(parts[1]) != 32 or len(parts[2]) != 64:
        return False
    if not 0 < int(parts[0]) - int(time.time()) <= MEDIA_SESSION_TTL:
        return False
    return hmac.compare_digest(parts[2], _session_mac(settings, ".".join(parts[:2])))


async def require_access_token(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)] = None,
) -> str:
    """Validate Authorization: Bearer <ACCESS_TOKEN>."""
    settings = _resolve_settings(request)
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少访问密钥，请先在右上角填入 ACCESS_TOKEN",
        )
    token = credentials.credentials.strip()
    if not _verify_token(token, settings.access_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="访问密钥不正确，请核对 .env 中的 ACCESS_TOKEN",
        )
    return token


async def require_media_token(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)] = None,
) -> str:
    """Accept bearer or short-lived media cookie. Never accept credentials in URLs."""
    settings = _resolve_settings(request)
    if request.headers.get("authorization"):
        # A stale explicit identity must never inherit a browser's valid cookie.
        if credentials and credentials.scheme.lower() == "bearer":
            candidate = credentials.credentials.strip()
            if _verify_token(candidate, settings.access_token):
                return candidate
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="访问密钥无效")
    cookie_val = request.cookies.get(MEDIA_SESSION_COOKIE)
    if verify_media_session_cookie(cookie_val, settings):
        return "session"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="无权查看该资源",
    )
