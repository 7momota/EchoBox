from __future__ import annotations

import re
import urllib.parse

from app.models.domain import SourceType
from app.parsers.base import BaseParser
from app.parsers.bilibili_parser import BilibiliParser
from app.parsers.document_parser import DocumentParser
from app.parsers.douyin_parser import DouyinParser
from app.parsers.github_parser import GitHubParser
from app.parsers.heybox_parser import HeyboxParser
from app.parsers.image_parser import ImageParser
from app.parsers.text_parser import TextParser
from app.parsers.voice_parser import VoiceParser
from app.parsers.web_parser import WebParser
from app.parsers.x_parser import XParser
from app.parsers.xiaohongshu_parser import XiaohongshuParser
from app.parsers.youtube_parser import YouTubeParser
from app.parsers.zhihu_parser import ZhihuParser

_URL_RE = re.compile(
    r"https?://[^\s<>\"'\]）【】《》「」，。！？；、\u4e00-\u9fff]+",
    re.IGNORECASE,
)


def extract_first_url(text: str | None) -> str | None:
    if not text:
        return None
    m = _URL_RE.search(text)
    if not m:
        return None
    url = m.group(0).rstrip(".,;:!?")
    # Strip trailing unmatched ')' while keeping balanced Wikipedia-style parentheses
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1].rstrip(".,;:!?")
    parsed = urllib.parse.urlparse(url)
    if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc or parsed.netloc == ".":
        return None
    return url


class ParserRegistry:
    """Ordered plugin registry that routes incoming items to the best matching parser."""

    def __init__(self) -> None:
        self._parsers: list[BaseParser] = [
            ImageParser(),
            VoiceParser(),
            DocumentParser(),
            BilibiliParser(),
            HeyboxParser(),
            DouyinParser(),
            XiaohongshuParser(),
            ZhihuParser(),
            YouTubeParser(),
            XParser(),
            GitHubParser(),
            WebParser(),
            TextParser(),
        ]

    def register(self, parser: BaseParser, priority: int = 1) -> None:
        """Register a custom parser before WebParser fallback."""
        self._parsers.insert(priority, parser)

    def resolve(self, url: str | None, explicit_source_type: str | None = None) -> BaseParser:
        # Always honor an explicit source_type first (prevents merged_msg / explicit text from URL hijacking)
        if explicit_source_type:
            for parser in self._parsers:
                if parser.source_type == explicit_source_type:
                    return parser
        for parser in self._parsers:
            if parser.can_handle(url=url, explicit_source_type=explicit_source_type):
                return parser
        return self._parsers[-1]

    def detect_source_type(
        self,
        url: str | None,
        raw_text: str | None = None,
        explicit_source_type: str | None = None,
    ) -> str:
        effective_url = url or extract_first_url(raw_text)
        parser = self.resolve(effective_url, explicit_source_type=explicit_source_type)
        return parser.source_type

    def list_supported_types(self) -> list[str]:
        return [p.source_type for p in self._parsers]
