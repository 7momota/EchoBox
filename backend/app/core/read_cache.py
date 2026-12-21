"""Bounded, copy-on-read service caches for the lifetime of a database pool."""
from collections import OrderedDict
from functools import wraps
from typing import get_type_hints

from pydantic import TypeAdapter

from app.core.response_cache import CachedRepresentation, read_request


def cached_read(capacity=4, *, clock=None, bypass=None, http_route: str | None = None):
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
            ctx = read_request.get()
            http = ctx is not None and ctx.route_name == http_route
            response_key = (fn.__qualname__, key)
            if http and (hit := db.response_cache.get(response_key)):
                return hit.respond(ctx)

            if key in cache:
                cache.move_to_end(key)
                encoded = cache[key]
                if not http:
                    return adapter.validate_json(encoded)
            else:
                value = await fn(service, *args, **kwargs)
                if value is None or stamp != await db.read_stamp():
                    return value
                encoded = adapter.dump_json(value)
                if len(encoded) <= 512 * 1024 and len(str(key)) <= 2048:
                    cache[key] = encoded
                    if len(cache) > capacity:
                        cache.popitem(last=False)
                if not http:
                    return value

            representation = CachedRepresentation.encode(encoded)
            if len(str(key)) <= 2048:
                db.response_cache.put(response_key, representation)
            return representation.respond(ctx)

        return read
    return decorate
