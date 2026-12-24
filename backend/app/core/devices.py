"""Single-owner pairing. Only digests of new device credentials are durable."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict
from typing import Any

from fastapi import HTTPException, Request

from app.core.config import Settings
from app.core.db import Database

# Throttle last_seen DB writes to 10 minutes so paired-device polling does not
# bump SQLite PRAGMA data_version and invalidate response caches every minute.
_DEVICE_LAST_SEEN_INTERVAL = 600


def _digest(settings: Settings, token: str) -> str:
    value = f"device-v1\0{settings.access_token.strip()}\0{token}"
    return hmac.new(settings.app_secret.encode(), value.encode(), hashlib.sha256).hexdigest()


async def issue_device(db: Database, settings: Settings, label: str) -> dict[str, str]:
    device_id = secrets.token_hex(12)
    token = f"ebd_{device_id}_{secrets.token_urlsafe(32)}"
    now = int(time.time())
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO paired_devices(id,label,digest,created_at,last_seen) VALUES(?,?,?,?,?)",
            (device_id, label.strip() or "新设备", _digest(settings, token), now, now),
        )
        await conn.commit()
    return {"access_token": token, "device_id": device_id}


async def device_active(request: Request, device_id: str, token: str | None = None) -> bool:
    """Call without a token only for a session whose signature has already been verified."""
    c = request.app.state.container
    expected = _digest(c.settings, token) if token is not None else None
    stamp = c.db.read_stamp_sync()
    key = (stamp, device_id, expected)
    cache = c.db.device_cache
    now = int(time.time())
    if stamp is not None and key in cache and cache[key] > now - _DEVICE_LAST_SEEN_INTERVAL:
        cache.move_to_end(key)
        request.state.device_id = device_id
        return True
    async with c.db.connect() as conn:
        row = await (await conn.execute(
            "SELECT digest,last_seen FROM paired_devices WHERE id=?", (device_id,)
        )).fetchone()
        if not row or (expected is not None and not hmac.compare_digest(row["digest"], expected)):
            return False
        if row["last_seen"] <= now - _DEVICE_LAST_SEEN_INTERVAL:
            await conn.execute(
                "UPDATE paired_devices SET last_seen=? WHERE id=? AND last_seen<=?",
                (now, device_id, now - _DEVICE_LAST_SEEN_INTERVAL),
            )
            await conn.commit()
        elif stamp is not None and stamp == c.db.read_stamp_sync():
            cache[key] = row["last_seen"]
            if len(cache) > 256:
                cache.popitem(last=False)
    request.state.device_id = device_id
    return True


def rate_limit_state(state: Any, group: str, key: str, limit: int) -> None:
    """Bounded per-process token buckets operating directly on app.state."""
    buckets: OrderedDict[tuple[str, str], tuple[float, float]] | None = getattr(state, "rate_buckets", None)
    if buckets is None:
        buckets = OrderedDict()
        state.rate_buckets = buckets
    now = time.monotonic()
    bucket = (group, key)
    count, last = buckets.pop(bucket, (float(limit), now))
    remaining = min(float(limit), count + (now - last) * limit / 60)
    if len(buckets) >= 4096:
        buckets.popitem(last=False)
    buckets[bucket] = (remaining - 1 if remaining >= 1 else remaining, now)
    if remaining < 1:
        raise HTTPException(
            429, "请求过于频繁，请稍后再试", headers={"Retry-After": str(int(60 / limit) + 1)}
        )


def rate_limit(request: Request, group: str, key: str, limit: int) -> None:
    """Bounded per-process token buckets. Never parse client-supplied forwarding headers."""
    rate_limit_state(request.app.state, group, key, limit)
