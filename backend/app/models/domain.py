from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from ulid import ULID


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return str(ULID())


class SourceType(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    VOICE = "voice"
    HEYBOX = "heybox"
    BILIBILI = "bilibili"
    DOUYIN = "douyin"
    XIAOHONGSHU = "xiaohongshu"
    ZHIHU = "zhihu"
    YOUTUBE = "youtube"
    X = "x"
    GITHUB = "github"
    DOCUMENT = "document"
    WEB = "web"


class ItemStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    DEGRADED = "degraded"
    FAILED = "failed"


@dataclass
class IngestPayload:
    """Normalized incoming payload from any connector."""

    connector: str
    source_type: str | None = None
    raw_url: str | None = None
    raw_text: str | None = None
    user_note: str | None = None
    media_bytes: bytes | None = None
    media_filename: str | None = None
    external_msg_id: str | None = None
    collection_id: str | None = None
    force_duplicate: bool = False
    append_note_on_duplicate: bool = False
    extra_meta: dict[str, Any] = field(default_factory=dict)
    ai_directive: dict[str, Any] | None = None


@dataclass
class ImageAttachment:
    """Normalized image payload ready for multi-image Vision LLM calls."""

    base64_data: str
    mime: str = "image/webp"
    caption: str = ""
    rel_path: str | None = None


@dataclass
class ParsedContent:
    """Normalized output returned by a Content Parser."""

    source_type: str
    title: str
    content: str
    meta: dict[str, Any] = field(default_factory=dict)
    media_path: str | None = None
    thumb_path: str | None = None
    degraded_reason: str | None = None
    image_base64: str | None = None
    image_mime: str = "image/webp"
    images: list[ImageAttachment] = field(default_factory=list)

    def all_images(self) -> list[ImageAttachment]:
        if self.images:
            return list(self.images)
        if self.image_base64:
            return [
                ImageAttachment(
                    base64_data=self.image_base64,
                    mime=self.image_mime,
                    rel_path=self.media_path,
                )
            ]
        return []
