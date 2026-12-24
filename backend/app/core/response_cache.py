"""Per-database immutable responses. Lookups happen inside authenticated endpoints."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass

from fastapi import Response

_ASYNC_ENCODE_THRESHOLD = 16384


@dataclass(frozen=True, slots=True)
class ReadRequest:
    route_name: str
    if_none_match: str
    accepts_gzip: bool


read_request: ContextVar[ReadRequest | None] = ContextVar("read_request", default=None)


def accepts_gzip(header: str) -> bool:
    for entry in header.lower().split(","):
        coding, _, params = entry.partition(";")
        if coding.strip() == "gzip":
            if not params:
                return True
            try:
                return float(params.strip().removeprefix("q=")) > 0
            except ValueError:
                return False
    return False


def weak_tag(body: bytes) -> str:
    return f'W/"{hashlib.sha256(body).hexdigest()[:32]}"'


def matches(header: str | None, tag: str) -> bool:
    if not header:
        return False
    target = tag.removeprefix("W/")
    return any(v.strip().removeprefix("W/") in ("*", target) for v in header.split(","))


@dataclass(frozen=True, slots=True)
class CachedRepresentation:
    body: bytes
    gzip_body: bytes | None
    etag: str
    media_type: str = "application/json"

    @classmethod
    def encode(cls, body: bytes) -> CachedRepresentation:
        compressed = gzip.compress(body, compresslevel=5, mtime=0) if len(body) >= 1024 else None
        return cls(body, compressed, weak_tag(body))

    @classmethod
    async def encode_async(cls, body: bytes) -> CachedRepresentation:
        if len(body) > _ASYNC_ENCODE_THRESHOLD:
            return await asyncio.to_thread(cls.encode, body)
        return cls.encode(body)

    @property
    def size(self) -> int:
        return len(self.body) + len(self.gzip_body or b"")

    def respond(self, request: ReadRequest) -> Response:
        headers = {"ETag": self.etag, "Cache-Control": "private, no-store", "Vary": "Accept-Encoding"}
        if matches(request.if_none_match, self.etag):
            return Response(status_code=304, headers=headers)
        if request.accepts_gzip and self.gzip_body:
            headers["Content-Encoding"] = "gzip"
            return Response(self.gzip_body, media_type=self.media_type, headers=headers)
        return Response(self.body, media_type=self.media_type, headers=headers)


class ResponseCache:
    def __init__(self, max_bytes: int = 16 * 1024 * 1024):
        self.max_bytes = max_bytes
        self._entries: OrderedDict[tuple, CachedRepresentation] = OrderedDict()
        self._size = 0

    def get(self, key: tuple) -> CachedRepresentation | None:
        value = self._entries.get(key)
        if value is not None:
            self._entries.move_to_end(key)
        return value

    def put(self, key: tuple, value: CachedRepresentation) -> None:
        if value.size > self.max_bytes:
            return
        if previous := self._entries.pop(key, None):
            self._size -= previous.size
        self._entries[key] = value
        self._size += value.size
        while self._size > self.max_bytes or len(self._entries) > 512:
            self._size -= self._entries.popitem(last=False)[1].size

    @staticmethod
    def matches(header: str | None, tag: str) -> bool:
        return matches(header, tag)

    def clear(self) -> None:
        self._entries.clear()
        self._size = 0
