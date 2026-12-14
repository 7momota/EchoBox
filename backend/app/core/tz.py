from __future__ import annotations

from datetime import timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@lru_cache(maxsize=16)
def get_local_tz(tz_name: str):
    """Load an IANA timezone with a cached safe fallback when OS lacks tzdata (e.g. Windows)."""
    name = (tz_name or "Asia/Shanghai").strip()
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name in ("Asia/Shanghai", "Asia/Chongqing", "PRC", "Asia/Hong_Kong", "Asia/Taipei"):
            return timezone(timedelta(hours=8))
        return timezone.utc
