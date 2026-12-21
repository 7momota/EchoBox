"""Single-owner pairing. Only digests of new device credentials are durable."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict

from fastapi import HTTPException, Request

from app.core.config import Settings
from app.core.db import Database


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
    if stamp is not None and key in cache and cache[key] > now - 60:
        cache.move_to_end(key)
        request.state.device_id = device_id
        return True
    async with c.db.connect() as conn:
        row = await (await conn.execute(
            "SELECT digest,last_seen FROM paired_devices WHERE id=?", (device_id,)
        )).fetchone()
        if not row or (expected is not None and not hmac.compare_digest(row["digest"], expected)):
            return False
        if row["last_seen"] <= now - 60:
            await conn.execute("UPDATE paired_devices SET last_seen=? WHERE id=? AND last_seen<=?",
                               (now, device_id, now - 60))
            await conn.commit()
        elif stamp is not None and stamp == c.db.read_stamp_sync():
            cache[key] = row["last_seen"]
            if len(cache) > 256:
                cache.popitem(last=False)
    request.state.device_id = device_id
    return True


def rate_limit(request: Request, group: str, key: str, limit: int) -> None:
    """Bounded per-process token buckets. Never parse client-supplied forwarding headers."""
    state = request.app.state
    if not hasattr(state, "rate_buckets"):
        state.rate_buckets = OrderedDict()
    buckets: OrderedDict[tuple[str, str], tuple[float, float]] = state.rate_buckets
    now = time.monotonic()
    bucket = (group, key)
    count, last = buckets.pop(bucket, (float(limit), now))
    remaining = min(float(limit), count + (now - last) * limit / 60)
    if len(buckets) >= 4096:
        buckets.popitem(last=False)
    buckets[bucket] = (remaining - 1 if remaining >= 1 else remaining, now)
    if remaining < 1:
        raise HTTPException(429, "请求过于频繁，请稍后再试", headers={"Retry-After": str(int(60 / limit) + 1)})
