from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from app.models.domain import ParsedContent, SourceType
from app.parsers.asr_utils import transcribe_audio_bytes
from app.parsers.base import BaseParser, ParseInput, ParserContext

logger = logging.getLogger(__name__)

_AUDIO_EXT_MIME: dict[str, str] = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
    ".amr": "audio/amr",
    ".3gp": "audio/3gpp",
    ".flac": "audio/flac",
}


def is_audio_filename(filename: str | None) -> bool:
    if not filename:
        return False
    ext = Path(filename).suffix.lower()
    return ext in _AUDIO_EXT_MIME


def _load_staged_audio_sync(media_root: Path, rel_path: str) -> tuple[bytes | None, str | None]:
    media_root_res = media_root.resolve()
    target = (media_root_res / rel_path).resolve()
    if target.is_relative_to(media_root_res) and target.is_file():
        return target.read_bytes(), target.name
    return None, None


def _persist_audio_sync(
    raw_bytes: bytes,
    item_id: str,
    media_root: Path,
    filename: str | None,
    existing_media_path: str | None,
) -> tuple[str, str]:
    ext = re.sub(r"[^a-z0-9.]", "", Path(filename or "voice.m4a").suffix.lower())[:10]
    if ext not in _AUDIO_EXT_MIME:
        ext = ".m4a"
    mime = _AUDIO_EXT_MIME.get(ext, "audio/mp4")

    if existing_media_path:
        media_root_res = media_root.resolve()
        candidate = (media_root_res / existing_media_path).resolve()
        if candidate.is_relative_to(media_root_res) and candidate.is_file() and candidate.suffix.lower() in _AUDIO_EXT_MIME:
            return existing_media_path.replace("\\", "/"), _AUDIO_EXT_MIME[candidate.suffix.lower()]

    now = datetime.now(timezone.utc)
    rel_path = f"{now.year:04d}/{now.month:02d}/{item_id}_voice{ext}"
    out_file = media_root / rel_path
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = out_file.with_name(out_file.name + ".tmp")
    tmp_file.write_bytes(raw_bytes)
    os.replace(tmp_file, out_file)
    return rel_path.replace("\\", "/"), mime


class VoiceParser(BaseParser):
    """Voice memo parser: stores audio locally and transcribes via configured ASR (SenseVoice / Whisper)."""

    source_type = SourceType.VOICE

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        return explicit_source_type == SourceType.VOICE

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        extra = data.extra_meta or {}
        filename = str(extra.get("filename") or "voice.m4a").strip() or "voice.m4a"
        duration_sec = extra.get("duration_sec")

        audio_bytes = data.media_bytes
        if not audio_bytes and data.media_path:
            try:
                loaded_bytes, loaded_name = await asyncio.to_thread(
                    _load_staged_audio_sync,
                    ctx.media_root,
                    data.media_path,
                )
                if loaded_bytes:
                    audio_bytes = loaded_bytes
                    if filename == "voice.m4a" and loaded_name:
                        filename = loaded_name
            except Exception as exc:
                logger.warning("Failed to load staged voice audio %s: %s", data.media_path, exc)

        if not audio_bytes:
            return ParsedContent(
                source_type=self.source_type,
                title=data.user_note[:36] if data.user_note else "语音速记（音频缺失）",
                content=data.user_note or data.raw_text or "未读取到语音音频文件。",
                meta={"filename": filename, "duration_sec": duration_sec},
                degraded_reason="voice_audio_missing",
            )

        rel_path, mime = await asyncio.to_thread(
            _persist_audio_sync,
            audio_bytes,
            data.item_id,
            ctx.media_root,
            filename,
            data.media_path,
        )

        transcript, asr_err = await transcribe_audio_bytes(
            audio_bytes,
            filename=Path(rel_path).name,
            content_type=mime,
            asr_config=ctx.asr_config,
            include_timestamps=False,
        )

        degraded_reason = asr_err if not transcript else None
        first_line = (transcript.splitlines()[0].strip() if transcript else "")[:36]
        title = (data.user_note[:36] if data.user_note else "") or first_line or "语音速记"

        sections = ["类型：语音速记（录音转写）"]
        if duration_sec is not None:
            try:
                sections.append(f"录音时长：{int(round(float(duration_sec)))} 秒")
            except (TypeError, ValueError):
                pass
        if data.user_note:
            sections.append(f"用户补充备注：{data.user_note}")
        if transcript:
            sections.append(f"语音转写全文：\n{transcript[:20000]}")
        else:
            hint = (
                "尚未在「设置」页配置语音转文字 ASR API Key（推荐硅基流动免费 SenseVoice 或 OpenAI Whisper），"
                "原音频已妥善保存，配置完成后可点击「重抓并总结」自动转写。"
                if degraded_reason == "voice_asr_unconfigured"
                else "语音转文字失败或未识别出有效人声，原音频已妥善保存，可稍后点击重试。"
            )
            sections.append(f"【降级说明】{hint}")

        return ParsedContent(
            source_type=self.source_type,
            title=title,
            content="\n\n".join(sections),
            media_path=rel_path,
            meta={
                "filename": filename,
                "audio_mime": mime,
                "size_bytes": len(audio_bytes),
                "duration_sec": duration_sec,
                "transcript": transcript,
                "has_transcript": bool(transcript),
            },
            degraded_reason=degraded_reason,
        )
