from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def _format_ts(seconds: float) -> str:
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{rem:02d}"
    return f"{mins:02d}:{rem:02d}"


def _merge_segments(segments: list[dict[str, Any]], window_sec: int = 25) -> str:
    if not segments:
        return ""
    lines: list[str] = []
    bucket_start: float | None = None
    bucket_texts: list[str] = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or seg.get("content") or "").strip()
        if not text:
            continue
        start = float(seg.get("start", seg.get("from", 0.0)) or 0.0)
        if bucket_start is None:
            bucket_start = start
        if start - bucket_start >= window_sec and bucket_texts:
            lines.append(f"[{_format_ts(bucket_start)}] {' '.join(bucket_texts)}")
            bucket_start = start
            bucket_texts = [text]
        else:
            bucket_texts.append(text)
    if bucket_texts and bucket_start is not None:
        lines.append(f"[{_format_ts(bucket_start)}] {' '.join(bucket_texts)}")
    return "\n".join(lines)


async def transcribe_audio_bytes(
    audio_bytes: bytes,
    *,
    filename: str = "voice.m4a",
    content_type: str = "audio/mp4",
    asr_config: dict[str, str] | None = None,
    include_timestamps: bool = False,
) -> tuple[str, str | None]:
    """Transcribe audio bytes via OpenAI-compatible /audio/transcriptions (SiliconFlow SenseVoice / OpenAI Whisper).

    Returns (transcript_text, error_reason_or_none).
    """
    cfg = asr_config or {}
    api_key = (cfg.get("api_key") or "").strip()
    base_url = (cfg.get("base_url") or "").strip().rstrip("/")
    model = (cfg.get("model") or "FunAudioLLM/SenseVoiceSmall").strip()
    if not api_key or not base_url:
        return "", "voice_asr_unconfigured"
    if not audio_bytes:
        return "", "voice_audio_empty"

    asr_endpoint = f"{base_url}/audio/transcriptions"
    try:
        # Owner-configured transcription endpoints may be local. Never use this client for article URLs.
        async with httpx.AsyncClient(follow_redirects=False) as client:
            if include_timestamps:
                resp = await client.post(
                    asr_endpoint,
                    headers={"Authorization": f"Bearer {api_key}"},
                    data={"model": model, "response_format": "verbose_json"},
                    files={"file": (filename, audio_bytes, content_type)},
                    timeout=180.0,
                )
                if resp.status_code >= 400:
                    resp = await client.post(
                        asr_endpoint,
                        headers={"Authorization": f"Bearer {api_key}"},
                        data={"model": model},
                        files={"file": (filename, audio_bytes, content_type)},
                        timeout=180.0,
                    )
            else:
                resp = await client.post(
                    asr_endpoint,
                    headers={"Authorization": f"Bearer {api_key}"},
                    data={"model": model},
                    files={"file": (filename, audio_bytes, content_type)},
                    timeout=180.0,
                )

        if resp.status_code != 200:
            logger.warning("ASR transcription HTTP %d", resp.status_code)
            return "", "voice_asr_failed"

        try:
            data = resp.json()
        except Exception:
            text = (resp.text or "").strip()
            return (text, None) if text else ("", "voice_asr_empty")

        if isinstance(data, dict):
            if include_timestamps and isinstance(data.get("segments"), list) and data["segments"]:
                merged = _merge_segments(data["segments"], window_sec=25)
                if merged:
                    return merged, None
            text = str(data.get("text") or "").strip()
            if text:
                return text, None
            if isinstance(data.get("segments"), list) and data["segments"]:
                joined = " ".join(
                    str(s.get("text") or "").strip() for s in data["segments"] if isinstance(s, dict)
                ).strip()
                if joined:
                    return joined, None
        return "", "voice_asr_empty"
    except Exception as exc:
        logger.warning("ASR transcription exception: %s", exc)
        return "", "voice_asr_failed"
