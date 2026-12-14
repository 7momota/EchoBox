"""Community Parser Template.

Want to add support for Xiaohongshu, Zhihu, WeChat Official Accounts, YouTube, or X?
1. Copy this file to e.g. `xiaohongshu_parser.py`.
2. Implement `can_handle()` and `parse()`.
3. Register your parser before `WebParser` in `app/parsers/registry.py`.
"""

from __future__ import annotations

from app.models.domain import ParsedContent
from app.parsers.base import BaseParser, ParseInput, ParserContext


class ExamplePlatformParser(BaseParser):
    source_type = "example_platform"

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type == self.source_type:
            return True
        return bool(url and "example.com" in url.lower())

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        return ParsedContent(
            source_type=self.source_type,
            title=data.raw_text or "Example Item",
            content=f"URL: {data.raw_url}\nNote: {data.user_note or ''}",
            meta={"url": data.raw_url},
        )
