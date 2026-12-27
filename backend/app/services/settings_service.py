from __future__ import annotations

import asyncio
import copy
import json
import re
import struct
import weakref
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.config import Settings
from app.core.crypto import CryptoManager, mask_secret
from app.core.db import Database
from app.models.domain import utc_now_iso
from app.models.schemas import (
    CookieSettingsUpdate,
    DigestScheduleUpdate,
    LlmSettingsUpdate,
    PromptSettingsUpdate,
    PromptStudioConfig,
    PromptStudioUpdateRequest,
    PromptTuning,
    TestConnectionResponse,
)
from app.services.cookie_probe import _sanitize_error_detail, clear_probe_cache, probe_platform_cookie
from app.services.kf_gate import KfGate
from app.services.pair_gate import DevicePairGate
from app.services.prompt_defaults import DEFAULT_PROMPTS, STUDIO_SCENARIO_LABELS


def _validate_base_url(value: str) -> None:
    parsed = urlsplit(value)
    _ = parsed.port
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or "\\" in value or re.search(r"[\s\x00-\x1f\x7f-\x9f]", value) or "%" in parsed.netloc):
        raise ValueError("模型服务地址无效")


def _merge_tuning(base: PromptTuning, patch: PromptTuning) -> PromptTuning:
    return base.model_copy(update=patch.model_dump(exclude_unset=True))


class SettingsService:
    """Fernet-encrypted runtime settings with a write-through cache."""

    def __init__(self, db: Database, settings: Settings, crypto: CryptoManager) -> None:
        self.db = db
        self.settings = settings
        self.crypto = crypto
        self.kf_gate = KfGate(self)
        self.pair_gate = DevicePairGate()
        self._cache: dict[str, dict[str, Any] | None] = {}
        self._config_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )

    def _get_config_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._config_locks.get(loop)
        if lock is None:
            lock = self._config_locks[loop] = asyncio.Lock()
        return lock

    def invalidate_cache(self, key: str | None = None) -> None:
        if key is None:
            self._cache.clear()
        else:
            self._cache.pop(key, None)

    async def _get_raw(
        self, key: str, *, copy_result: bool = True, bypass_cache: bool = False
    ) -> dict[str, Any] | None:
        if not bypass_cache and key in self._cache:
            cached = self._cache[key]
            if cached is None:
                return None
            return copy.deepcopy(cached) if copy_result else cached
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT value_encrypted FROM app_settings WHERE key = ?", (key,)
            )
            row = await cur.fetchone()
        parsed = json.loads(self.crypto.decrypt(row["value_encrypted"])) if row else None
        if bypass_cache:
            self._cache[key] = parsed
        else:
            # A concurrent writer may have populated the cache during the SELECT.
            parsed = self._cache.setdefault(key, parsed)
        return copy.deepcopy(parsed) if copy_result else parsed

    async def _set_raw(self, key: str, value: dict[str, Any], is_secret: bool = False) -> None:
        now = utc_now_iso()
        ciphertext = self.crypto.encrypt(json.dumps(value, ensure_ascii=False))
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO app_settings (key, value_encrypted, is_secret, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_encrypted = excluded.value_encrypted,
                    is_secret = excluded.is_secret,
                    updated_at = excluded.updated_at
                """,
                (key, ciphertext, 1 if is_secret else 0, now),
            )
            await conn.commit()
        self._cache[key] = copy.deepcopy(value)

    async def get_llm_config(self) -> dict[str, dict[str, str]]:
        stored = await self._get_raw("llm", copy_result=False) or {}
        default_text = {
            "api_key": self.settings.default_llm_api_key,
            "base_url": self.settings.default_llm_base_url,
            "model": self.settings.default_llm_model,
        }
        text_cfg = {**default_text, **(stored.get("text") or {})}
        # Vision defaults to text config if not explicitly customized
        vision_cfg = {**text_cfg, **(stored.get("vision") or {})}
        return {"text": text_cfg, "vision": vision_cfg}

    async def get_max_article_images(self) -> int:
        stored = await self._get_raw("llm", copy_result=False) or {}
        val = stored.get("max_article_images")
        if val is None:
            return max(0, min(12, int(self.settings.max_article_images)))
        try:
            return max(0, min(12, int(val)))
        except (TypeError, ValueError):
            return max(0, min(12, int(self.settings.max_article_images)))

    async def get_asr_config(self) -> dict[str, str]:
        stored = await self._get_raw("llm") or {}
        default_asr = {
            "api_key": "",
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "FunAudioLLM/SenseVoiceSmall",
        }
        return {**default_asr, **(stored.get("asr") or {})}

    async def get_cookies(self, *, bypass_cache: bool = False) -> dict[str, str]:
        stored = await self._get_raw("cookies", bypass_cache=bypass_cache) or {}
        return {
            "bilibili_sessdata": str(stored.get("bilibili_sessdata") or ""),
            "heybox_cookie": str(stored.get("heybox_cookie") or ""),
            "douyin_cookie": str(stored.get("douyin_cookie") or ""),
            "xiaohongshu_cookie": str(stored.get("xiaohongshu_cookie") or ""),
            "zhihu_cookie": str(stored.get("zhihu_cookie") or ""),
        }

    async def get_prompts(self) -> dict[str, str]:
        stored = await self._get_raw("prompts") or {}
        return {**DEFAULT_PROMPTS, **{k: str(v) for k, v in stored.items() if v}}

    async def _read_studio(self, *, bypass_cache: bool = False) -> PromptStudioConfig:
        raw = await self._get_raw("prompt_studio", copy_result=False, bypass_cache=bypass_cache)
        return PromptStudioConfig.model_validate(raw or {})

    async def get_prompt_studio(self) -> PromptStudioConfig:
        async with self._get_config_lock():
            return await self._read_studio()

    async def update_prompt_studio(self, req: PromptStudioUpdateRequest) -> PromptStudioConfig:
        # Serialize partial edits so concurrent updates to different scenarios survive.
        async with self._get_config_lock():
            config = await self._read_studio(bypass_cache=True)
            if req.user_profile is not None:
                config.user_profile = req.user_profile
            if req.global_tuning is not None:
                config.global_tuning = _merge_tuning(config.global_tuning, req.global_tuning)
            for scenario, patch in (req.scenario_tunings or {}).items():
                if scenario not in STUDIO_SCENARIO_LABELS:
                    raise ValueError("未知的提示词场景")
                base = config.scenario_tunings.get(scenario, config.global_tuning)
                config.scenario_tunings[scenario] = _merge_tuning(base, patch)
            await self._set_raw("prompt_studio", config.model_dump(), is_secret=True)
            return config

    async def reset_prompt_studio(self, scenario: str | None = None) -> PromptStudioConfig:
        async with self._get_config_lock():
            if scenario is None:
                config = PromptStudioConfig()
            else:
                if scenario not in STUDIO_SCENARIO_LABELS:
                    raise ValueError("未知的提示词场景")
                config = await self._read_studio(bypass_cache=True)
                config.scenario_tunings.pop(scenario, None)
            await self._set_raw("prompt_studio", config.model_dump(), is_secret=True)
            return config

    async def get_digest_schedule(self) -> dict[str, Any]:
        stored = await self._get_raw("digest_schedule") or {}
        schedule = {**DigestScheduleUpdate().model_dump(), **stored}
        if self.settings.echobox_edge or schedule.get("wecom_push_url"):
            schedule["wecom_push_url"] = self.settings.card_link(schedule.get("wecom_push_url"))
        return schedule

    async def get_kf_cursors(self) -> dict[str, str]:
        stored = await self._get_raw("wecom_kf_cursors") or {}
        return {str(k): str(v) for k, v in stored.items() if v}

    async def save_kf_cursors(self, cursors: dict[str, str]) -> None:
        await self._set_raw("wecom_kf_cursors", cursors, is_secret=False)

    async def get_masked_settings(self) -> dict[str, Any]:
        llm = await self.get_llm_config()
        asr = await self.get_asr_config()
        max_article_images = await self.get_max_article_images()
        cookies = await self.get_cookies()
        prompts = await self.get_prompts()
        schedule = await self.get_digest_schedule()

        return {
            "llm": {
                "text": {
                    "base_url": llm["text"]["base_url"],
                    "model": llm["text"]["model"],
                    "api_key_masked": mask_secret(llm["text"]["api_key"]),
                    "is_configured": bool(llm["text"]["api_key"]),
                },
                "vision": {
                    "base_url": llm["vision"]["base_url"],
                    "model": llm["vision"]["model"],
                    "api_key_masked": mask_secret(llm["vision"]["api_key"]),
                    "is_configured": bool(llm["vision"]["api_key"]),
                },
                "asr": {
                    "base_url": asr["base_url"],
                    "model": asr["model"],
                    "api_key_masked": mask_secret(asr["api_key"]),
                    "is_configured": bool(asr["api_key"]),
                },
                "max_article_images": max_article_images,
            },
            "cookies": {
                "bilibili_sessdata_masked": mask_secret(cookies["bilibili_sessdata"]),
                "bilibili_configured": bool(cookies["bilibili_sessdata"]),
                "heybox_cookie_masked": mask_secret(cookies["heybox_cookie"]),
                "heybox_configured": bool(cookies["heybox_cookie"]),
                "douyin_cookie_masked": mask_secret(cookies["douyin_cookie"]),
                "douyin_configured": bool(cookies["douyin_cookie"]),
                "xiaohongshu_cookie_masked": mask_secret(cookies["xiaohongshu_cookie"]),
                "xiaohongshu_configured": bool(cookies["xiaohongshu_cookie"]),
                "zhihu_cookie_masked": mask_secret(cookies["zhihu_cookie"]),
                "zhihu_configured": bool(cookies["zhihu_cookie"]),
            },
            "prompts": prompts,
            "digest_schedule": schedule,
            "wecom_enabled": self.settings.wecom_enabled,
            "wecom_kf_enabled": self.settings.wecom_kf_enabled,
            "timezone": self.settings.tz,
        }

    async def update_llm(self, payload: LlmSettingsUpdate) -> dict[str, Any]:
        for slot in (payload.text, payload.vision, payload.asr):
            if slot and slot.base_url:
                _validate_base_url(slot.base_url)
        async with self._get_config_lock():
            await self._update_llm_locked(payload)
        return await self.get_masked_settings()

    async def _update_llm_locked(self, payload: LlmSettingsUpdate) -> None:
        # Refresh the shared blob once before resolving inherited slot defaults.
        stored_raw = await self._get_raw("llm", bypass_cache=True) or {}
        stored_had_vision = isinstance(stored_raw.get("vision"), dict) and bool(stored_raw["vision"])
        had_explicit_vision = stored_had_vision

        current: dict[str, Any] = await self.get_llm_config()
        current["asr"] = await self.get_asr_config()
        current["max_article_images"] = await self.get_max_article_images()

        old_text_key = current["text"]["api_key"]
        old_vision_key = current["vision"]["api_key"]
        old_vision_base = current["vision"]["base_url"]
        old_shared_key = bool(old_text_key) and old_text_key == old_vision_key

        new_text_key: str | None = None
        new_vision_key: str | None = None

        if payload.text is not None:
            if payload.text.base_url.strip():
                current["text"]["base_url"] = payload.text.base_url.strip()
            if payload.text.model.strip():
                current["text"]["model"] = payload.text.model.strip()
            if payload.text.api_key and payload.text.api_key.strip():
                new_text_key = payload.text.api_key.strip()
                current["text"]["api_key"] = new_text_key

        if payload.vision is not None:
            had_explicit_vision = True
            if payload.vision.base_url.strip():
                current["vision"]["base_url"] = payload.vision.base_url.strip()
            if payload.vision.model.strip():
                current["vision"]["model"] = payload.vision.model.strip()
            if payload.vision.api_key and payload.vision.api_key.strip():
                new_vision_key = payload.vision.api_key.strip()
                current["vision"]["api_key"] = new_vision_key

        if payload.asr is not None:
            if payload.asr.base_url.strip():
                current["asr"]["base_url"] = payload.asr.base_url.strip()
            if payload.asr.model.strip():
                current["asr"]["model"] = payload.asr.model.strip()
            if payload.asr.api_key is not None:
                trimmed_asr = payload.asr.api_key.strip()
                if trimmed_asr == "__CLEAR__":
                    current["asr"]["api_key"] = ""
                elif trimmed_asr:
                    current["asr"]["api_key"] = trimmed_asr

        # If vision base_url switched to a different provider without a new vision api_key,
        # clear any inherited/shared key so a 3rd-party key is never sent to the new provider.
        if payload.vision is not None and not new_vision_key:
            if current["vision"]["base_url"] != old_vision_base and (not stored_had_vision or old_shared_key):
                current["vision"]["api_key"] = ""

        # Only sync text key to vision when both slots point to the same provider base URL
        # (never copy a 3rd-party API key into a default api.openai.com vision slot!)
        if new_text_key and not new_vision_key:
            same_base = current["text"]["base_url"] == current["vision"]["base_url"]
            if same_base and (not current["vision"]["api_key"] or old_shared_key):
                current["vision"]["api_key"] = new_text_key

        if payload.max_article_images is not None:
            current["max_article_images"] = max(0, min(12, int(payload.max_article_images)))

        to_store = dict(current)
        if not had_explicit_vision:
            # Keep vision unbound so get_llm_config() cleanly inherits text config
            to_store.pop("vision", None)

        await self._set_raw("llm", to_store, is_secret=True)

    async def update_cookies(self, payload: CookieSettingsUpdate) -> dict[str, Any]:
        async with self._get_config_lock():
            current = await self.get_cookies(bypass_cache=True)
            if payload.bilibili_sessdata is not None:
                current["bilibili_sessdata"] = payload.bilibili_sessdata.strip()
            if payload.heybox_cookie is not None:
                current["heybox_cookie"] = payload.heybox_cookie.strip()
            if payload.douyin_cookie is not None:
                current["douyin_cookie"] = payload.douyin_cookie.strip()
            if payload.xiaohongshu_cookie is not None:
                current["xiaohongshu_cookie"] = payload.xiaohongshu_cookie.strip()
            if payload.zhihu_cookie is not None:
                current["zhihu_cookie"] = payload.zhihu_cookie.strip()
            await self._set_raw("cookies", current, is_secret=True)
            clear_probe_cache()
        return await self.get_masked_settings()

    async def update_prompts(self, payload: PromptSettingsUpdate) -> dict[str, Any]:
        async with self._get_config_lock():
            current = await self._get_raw("prompts", bypass_cache=True) or {}
            for k, v in payload.prompts.items():
                if k not in DEFAULT_PROMPTS:
                    continue
                cleaned = (v or "").strip()
                if cleaned:
                    current[k] = cleaned
                else:
                    # Allow resetting a custom prompt back to built-in default
                    current.pop(k, None)
            await self._set_raw("prompts", current, is_secret=False)
        return await self.get_masked_settings()

    async def update_digest_schedule(self, payload: DigestScheduleUpdate) -> dict[str, Any]:
        async with self._get_config_lock():
            stored = await self._get_raw("digest_schedule", bypass_cache=True) or {}
            data = {**DigestScheduleUpdate().model_dump(), **stored, **payload.model_dump(exclude_unset=True)}
            if data["wecom_push_url"]:
                data["wecom_push_url"] = self.settings.card_link(data["wecom_push_url"])
            await self._set_raw("digest_schedule", data, is_secret=False)
        return await self.get_masked_settings()

    async def test_connection(self, target: str) -> TestConnectionResponse:
        if target in ("llm_text", "llm_vision"):
            slot = "text" if target == "llm_text" else "vision"
            cfg = (await self.get_llm_config())[slot]
            if not (cfg.get("api_key") or "").strip():
                return TestConnectionResponse(ok=False, target=target, status="unconfigured", message="未配置 API Key")
            try:
                from openai import AsyncOpenAI
                from openai.types.chat import ChatCompletionMessageParam

                messages: list[ChatCompletionMessageParam]
                if target == "llm_vision":
                    # Send a tiny 1x1 PNG data URI to genuinely verify multimodal vision support
                    tiny_png = (
                        "data:image/png;base64,"
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAw"
                        "CAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
                    )
                    messages = [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Reply with OK"},
                                {"type": "image_url", "image_url": {"url": tiny_png}},
                            ],
                        }
                    ]
                else:
                    messages = [{"role": "user", "content": "Reply with OK"}]

                async with AsyncOpenAI(
                    api_key=cfg["api_key"],
                    base_url=cfg["base_url"],
                    timeout=20.0,
                ) as client:
                    resp = await client.chat.completions.create(
                        model=cfg["model"],
                        messages=messages,
                        max_tokens=8,
                    )
                reply = (resp.choices[0].message.content or "").strip() if resp.choices else ""
                return TestConnectionResponse(
                    ok=True,
                    status="valid",
                    target=target,
                    message=f"连接成功（模型 {cfg['model']} 返回: {_sanitize_error_detail(reply)[:40]}）",
                )
            except Exception as exc:
                return TestConnectionResponse(
                    ok=False, target=target,
                    status="invalid" if getattr(exc, "status_code", None) in (401, 403) else "unknown",
                    message=f"调用失败: {_sanitize_error_detail(exc)}",
                )

        if target.startswith("cookie_"):
            platform = target.removeprefix("cookie_")
            key = "bilibili_sessdata" if platform == "bilibili" else f"{platform}_cookie"
            return await probe_platform_cookie(platform, (await self.get_cookies()).get(key, ""))

        if target == "asr":
            asr = await self.get_asr_config()
            api_key = (asr.get("api_key") or "").strip()
            base_url = (asr.get("base_url") or "").strip().rstrip("/")
            model = (asr.get("model") or "FunAudioLLM/SenseVoiceSmall").strip()
            if not api_key:
                return TestConnectionResponse(
                    ok=False, target=target, status="unconfigured", message="尚未配置语音转写 ASR API Key"
                )
            if not base_url or not base_url.startswith(("http://", "https://")):
                return TestConnectionResponse(ok=False, target=target, status="invalid",
                                              message="ASR Base URL 格式无效（需以 http:// 或 https:// 开头）")

            # Build a tiny valid 0.3s 16kHz 16-bit mono silent WAV in memory to test auth + endpoint + model
            sample_rate = 16000
            num_samples = int(sample_rate * 0.3)
            data_size = num_samples * 2
            wav_header = struct.pack(
                "<4sI4s4sIHHIIHH4sI",
                b"RIFF",
                36 + data_size,
                b"WAVE",
                b"fmt ",
                16,
                1,  # PCM
                1,  # mono
                sample_rate,
                sample_rate * 2,
                2,
                16,
                b"data",
                data_size,
            )
            silent_wav = wav_header + (b"\x00" * data_size)

            def _extract_err(resp: httpx.Response) -> str:
                try:
                    j = resp.json()
                    if isinstance(j, dict):
                        err_obj = j.get("error")
                        if isinstance(err_obj, dict) and err_obj.get("message"):
                            return str(err_obj["message"])[:140]
                        if j.get("message"):
                            return str(j["message"])[:140]
                        if j.get("detail"):
                            return str(j["detail"])[:140]
                except Exception:
                    pass
                return (resp.text or "")[:140].strip()

            try:
                async with httpx.AsyncClient(follow_redirects=False) as client:
                    resp = await client.post(
                        f"{base_url}/audio/transcriptions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        data={"model": model},
                        files={"file": ("probe.wav", silent_wav, "audio/wav")},
                        timeout=20.0,
                    )
                    if resp.status_code == 200:
                        return TestConnectionResponse(
                            ok=True,
                            status="valid",
                            target=target,
                            message=f"ASR 真实鉴权与模型探测通过（{model}）",
                        )
                    err_msg = _sanitize_error_detail(_extract_err(resp).replace(api_key, "[redacted]"))
                    if resp.status_code in (401, 403):
                        detail = f"（{err_msg}）" if err_msg else ""
                        return TestConnectionResponse(
                            ok=False,
                            status="invalid",
                            target=target,
                            message=f"ASR 鉴权失败 (HTTP {resp.status_code})：API Key 无效或已过期{detail}",
                        )
                    # Some providers reject silent/ultra-short probe audio with 400 even when auth is valid:
                    # confirm auth via GET /models before concluding
                    err_low = err_msg.lower()
                    if resp.status_code in (400, 422) and any(
                        k in err_low for k in ("short", "empty", "silent", "duration", "no speech", "speech")
                    ) and not any(k in err_low for k in ("model", "token", "key", "auth")):
                        m_resp = await client.get(
                            f"{base_url}/models",
                            headers={"Authorization": f"Bearer {api_key}"},
                            timeout=15.0,
                        )
                        if m_resp.status_code == 200:
                            return TestConnectionResponse(
                                ok=True,
                                status="valid",
                                target=target,
                                message=f"ASR 鉴权通过（{model}）",
                            )
                        if m_resp.status_code in (401, 403):
                            return TestConnectionResponse(
                                ok=False, target=target, status="invalid",
                                message=f"ASR 鉴权失败 (HTTP {m_resp.status_code})",
                            )
                    return TestConnectionResponse(
                        ok=False,
                        target=target,
                        message=f"ASR 接口返回异常 (HTTP {resp.status_code})：{err_msg or '请检查 Base URL、模型名与余额'}",
                    )
            except Exception as exc:
                return TestConnectionResponse(ok=False, target=target,
                                              message=f"ASR 连接失败: {_sanitize_error_detail(exc)}")

        return TestConnectionResponse(ok=False, target=target, message="未知测试目标")
