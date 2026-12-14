from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.models.domain import ParsedContent

if TYPE_CHECKING:
    from app.connectors.wecom import WeComConnector
    from app.connectors.wecom_kf import WeComKfConnector
    from app.core.config import Settings


@dataclass
class ParseInput:
    """Item fields passed into a parser."""

    item_id: str
    source_type: str
    raw_url: str | None = None
    raw_text: str | None = None
    user_note: str | None = None
    media_bytes: bytes | None = None
    media_path: str | None = None
    extra_meta: dict[str, Any] | None = None


@dataclass
class ParserContext:
    """Shared runtime dependencies injected into parsers."""

    settings: Settings
    media_root: Path
    cookies: dict[str, str]
    wecom_connector: WeComConnector | None = None
    wecom_kf_connector: WeComKfConnector | None = None
    max_article_images: int = 6
    asr_config: dict[str, str] | None = None


class BaseParser(ABC):
    """Abstract base class for EchoBox content parsers.

    To add support for a new app/website (e.g. Xiaohongshu, Zhihu, YouTube),
    subclass BaseParser and register it in parsers/registry.py.
    """

    source_type: str = "web"

    @abstractmethod
    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        """Return True if this parser should process the given input."""

    @abstractmethod
    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        """Extract clean text/metadata/media for downstream LLM summarization."""
