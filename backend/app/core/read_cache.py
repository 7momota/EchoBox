"""Bounded, copy-on-read service caches with single-flight miss coalescing."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from functools import wraps
from typing import Any, get_type_hints

from pydantic import TypeAdapter

from app.core.response_cache import CachedRepresentation, read_request

_MAX_INFLIGHT = 256


def _get_inflight(db: Any) -> dict[tuple, asyncio.Task]:
    inflight = getattr(db, "_inflight_reads", None)
    if inflight is None:
        inflight = {}
        db._inflight_reads = inflight
    return inflight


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
                representation = await CachedRepresentation.encode_async(encoded)
                if len(str(key)) <= 2048:
                    db.response_cache.put(response_key, representation)
                return representation.respond(ctx)

            inflight = _get_inflight(db)
            loop = asyncio.get_running_loop()
            flight_key = (id(loop), fn.__qualname__, key)
            existing_task = inflight.get(flight_key)

            async def _compute(want_rep: bool) -> tuple[bytes | None, Any, bool, CachedRepresentation | None]:
                value = await fn(service, *args, **kwargs)
                if value is None or stamp != await db.read_stamp():
                    return None, value, False, None
                raw_encoded = adapter.dump_json(value)
                key_ok = len(str(key)) <= 2048
                if len(raw_encoded) <= 512 * 1024 and key_ok:
                    cache[key] = raw_encoded
                    if len(cache) > capacity:
                        cache.popitem(last=False)
                rep: CachedRepresentation | None = None
                if want_rep:
                    rep = await CachedRepresentation.encode_async(raw_encoded)
                    if key_ok:
                        db.response_cache.put(response_key, rep)
                return raw_encoded, value, True, rep

            is_leader = False
            if existing_task is not None and not existing_task.done():
                task = existing_task
            elif len(inflight) < _MAX_INFLIGHT:
                is_leader = True
                task = asyncio.create_task(_compute(http))
                inflight[flight_key] = task

                def _cleanup(done_task: asyncio.Task, fk: tuple = flight_key) -> None:
                    if inflight.get(fk) is done_task:
                        inflight.pop(fk, None)
                    if not done_task.cancelled():
                        done_task.exception()

                task.add_done_callback(_cleanup)
            else:
                encoded, value, cacheable, rep = await _compute(http)
                if not cacheable:
                    return value
                if not http:
                    return value
                assert rep is not None
                return rep.respond(ctx)

            encoded, value, cacheable, rep = await asyncio.shield(task)
            if not cacheable:
                if value is None or is_leader or http:
                    return value
                return adapter.validate_json(adapter.dump_json(value))
            if not http:
                if is_leader:
                    return value
                assert encoded is not None
                return adapter.validate_json(encoded)
            if rep is None:
                rep = db.response_cache.get(response_key)
                if rep is None:
                    assert encoded is not None
                    rep = await CachedRepresentation.encode_async(encoded)
                    if len(str(key)) <= 2048:
                        db.response_cache.put(response_key, rep)
            return rep.respond(ctx)

        return read
    return decorate
