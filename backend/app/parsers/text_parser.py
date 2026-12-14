from __future__ import annotations

from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext


MAX_TEXT_CHARS = 20_000


class TextParser(BaseParser):
    """Handles plain-text thoughts, memos, and copied snippets."""

    source_type = SourceType.TEXT

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        return explicit_source_type == SourceType.TEXT or not url

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        text = (data.raw_text or "").strip()
        note = (data.user_note or "").strip()
        parts = [p for p in [text, f"补充批注：{note}" if note and note != text else ""] if p]
        combined = "\n\n".join(parts) or "（空文本）"
        first_line = combined.splitlines()[0].strip()
        title = first_line[:36] + ("..." if len(first_line) > 36 else "")
        return ParsedContent(
            source_type=self.source_type,
            title=title or "随手记",
            content=combined[:MAX_TEXT_CHARS],
            meta={"char_count": len(combined)},
        )
