from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_ASR_LIMITS = httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=30.0)
_ASR_TIMEOUT = httpx.Timeout(180.0, connect=15.0)
_TRANSIENT_ASR_STATUSES = frozenset({429, 502, 503})
_NO_VERBOSE_CACHE_MAX = 128

_asr_client: httpx.AsyncClient | None = None
_asr_loop: asyncio.AbstractEventLoop | None = None
_no_verbose_json_models: set[tuple[str, str]] = set()


def _get_asr_http_client() -> httpx.AsyncClient:
    """Return a loop-aware pooled httpx.AsyncClient for owner-configured ASR endpoints.

    Owner-configured transcription endpoints may be local; never use this client for untrusted article URLs.
    """
    global _asr_client, _asr_loop
    loop = asyncio.get_running_loop()
    if _asr_client is not None and not _asr_client.is_closed and _asr_loop is loop:
        return _asr_client

    _asr_client = httpx.AsyncClient(
        limits=_ASR_LIMITS,
        timeout=_ASR_TIMEOUT,
        follow_redirects=False,
    )
    _asr_loop = loop
    return _asr_client


async def close_asr_http_client() -> None:
    """Close the pooled ASR HTTP client cleanly during application shutdown."""
    global _asr_client, _asr_loop
    client = _asr_client
    _asr_client = None
    _asr_loop = None
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception as exc:
            logger.debug("Ignoring error closing ASR HTTP client: %s", type(exc).__name__)


async def _post_asr_with_retry(
    client: httpx.AsyncClient,
    endpoint: str,
    *,
    api_key: str,
    form_data: dict[str, str],
    filename: str,
    audio_bytes: bytes,
    content_type: str,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {api_key}"}
    resp = await client.post(
        endpoint,
        headers=headers,
        data=form_data,
        files={"file": (filename, audio_bytes, content_type)},
    )
    if resp.status_code in _TRANSIENT_ASR_STATUSES:
        await asyncio.sleep(0.4)
        resp = await client.post(
            endpoint,
            headers=headers,
            data=form_data,
            files={"file": (filename, audio_bytes, content_type)},
        )
    return resp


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
    cache_key = (base_url, model)
    try:
        # Owner-configured transcription endpoints may be local. Never use this client for article URLs.
        client = _get_asr_http_client()
        if include_timestamps and cache_key not in _no_verbose_json_models:
            resp = await _post_asr_with_retry(
                client,
                asr_endpoint,
                api_key=api_key,
                form_data={"model": model, "response_format": "verbose_json"},
                filename=filename,
                audio_bytes=audio_bytes,
                content_type=content_type,
            )
            if resp.status_code >= 400 and resp.status_code not in (401, 403):
                if 400 <= resp.status_code < 500 and resp.status_code != 429:
                    if len(_no_verbose_json_models) >= _NO_VERBOSE_CACHE_MAX:
                        _no_verbose_json_models.clear()
                    _no_verbose_json_models.add(cache_key)
                resp = await _post_asr_with_retry(
                    client,
                    asr_endpoint,
                    api_key=api_key,
                    form_data={"model": model},
                    filename=filename,
                    audio_bytes=audio_bytes,
                    content_type=content_type,
                )
        else:
            resp = await _post_asr_with_retry(
                client,
                asr_endpoint,
                api_key=api_key,
                form_data={"model": model},
                filename=filename,
                audio_bytes=audio_bytes,
                content_type=content_type,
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
        logger.warning("ASR transcription exception: %s", type(exc).__name__)
        return "", "voice_asr_failed"
