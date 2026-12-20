"""Bounded, copy-on-read service caches for the lifetime of a database pool."""
from collections import OrderedDict
from functools import wraps
from typing import get_type_hints

from pydantic import TypeAdapter


def cached_read(capacity=4, *, clock=None, bypass=None):
    def decorate(fn):
        adapter = None

        @wraps(fn)
        async def read(service, *args, **kwargs):
            nonlocal adapter
            if bypass and bypass(*args, **kwargs):
                return await fn(service, *args, **kwargs)
            db = service.db
            stamp = await db.read_stamp()
            if stamp is None:
                return await fn(service, *args, **kwargs)
            if adapter is None:
                adapter = TypeAdapter(get_type_hints(fn)["return"])
            bucket = clock(service) if clock else None
            key = (stamp, bucket, args, tuple(sorted(kwargs.items())))
            cache = db.read_cache.setdefault(fn.__qualname__, OrderedDict())
            if key in cache:
                cache.move_to_end(key)
                return adapter.validate_json(cache[key])

            # Never label an old result with a version observed after the query.
            value = await fn(service, *args, **kwargs)
            if value is not None and stamp == await db.read_stamp():
                encoded = adapter.dump_json(value)
                if len(encoded) <= 512 * 1024 and len(str(key)) <= 2048:
                    cache[key] = encoded
                    if len(cache) > capacity:
                        cache.popitem(last=False)
            return value

        return read
    return decorate
