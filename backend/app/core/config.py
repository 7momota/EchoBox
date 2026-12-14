from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit, urlunsplit

from functools import cached_property, lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Static environment settings loaded from .env or OS environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    access_token: str = "dev-access-token"
    app_secret: str = "dev-app-secret-change-in-production"
    tz: str = "Asia/Shanghai"
    data_dir: str = "./data"
    sqlite_mmap_mb: int = Field(default=256, ge=0, le=512)
    port: int = 8000
    # Enable only behind the supplied TLS gateway. Never derive OTA targets from Host.
    echobox_edge: bool = False
    echobox_legacy_ota_origin: str = ""

    # Optional initial LLM defaults (can be updated live via App Settings)
    default_llm_api_key: str = ""
    default_llm_base_url: str = "https://api.openai.com/v1"
    default_llm_model: str = "gpt-4o-mini"

    # Playwright fallback behavior for HeyBox / JS-heavy sites
    enable_playwright: bool = True
    playwright_idle_timeout_sec: int = 60
    max_article_images: int = 6

    # Optional comma-separated allowed CORS origins (empty = same-origin only)
    cors_allow_origins: str = ""

    # Optional Enterprise WeChat (WeCom) Self-Built App config
    wecom_corp_id: str = ""
    wecom_agent_id: str = ""
    wecom_agent_secret: str = ""
    wecom_token: str = ""
    wecom_encoding_aes_key: str = ""

    # Optional Enterprise WeChat Customer Service (WeCom KF) direct-forward inbox
    # Defaults to reusing WECOM_AGENT_SECRET / WECOM_TOKEN / WECOM_ENCODING_AES_KEY when left blank
    wecom_kf_secret: str = ""
    wecom_kf_token: str = ""
    wecom_kf_encoding_aes_key: str = ""
    wecom_kf_open_kfid: str = ""
    wecom_kf_allowed_external_userids: str = ""

    def card_link(self, configured: str | None = "") -> str:
        """Return the link displayed in a notification, without rewriting stored profiles."""
        edge = self.echobox_legacy_ota_origin.strip().rstrip("/") if self.echobox_edge else ""
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", edge):
            edge = ""
        fallback = (edge or f"http://127.0.0.1:{self.port}") + "/"
        candidate = (configured or "").strip()
        if not candidate or "\\" in candidate or any(ord(ch) <= 32 for ch in candidate):
            return fallback
        try:
            parts = urlsplit(candidate)
            if (parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None
                    or parts.password is not None or parts.port == 0):
                return fallback
            if edge and (parts.hostname in {"127.0.0.1", "localhost", "::1"} or
                         parts.netloc.lower() == urlsplit(edge).netloc.lower()):
                parts = parts._replace(scheme="https", netloc=urlsplit(edge).netloc)
            elif edge and parts.scheme != "https":
                return fallback
            decoded = unquote(unquote(parts.geturl()))
            if any(secret and secret in decoded for secret in (self.access_token, self.app_secret)):
                return fallback
            if re.search(r"(?i)[?&#](?:access_token|token|password|api_key|authorization|secret)=", decoded):
                parts = parts._replace(query="", fragment="")
            return urlunsplit(parts)
        except ValueError:
            return fallback

    @cached_property
    def data_path(self) -> Path:
        return Path(self.data_dir).resolve()

    @cached_property
    def db_path(self) -> Path:
        return self.data_path / "echobox.db"

    @cached_property
    def media_path(self) -> Path:
        return self.data_path / "media"

    @cached_property
    def releases_path(self) -> Path:
        return self.data_path / "releases"

    @property
    def wecom_enabled(self) -> bool:
        return bool(
            self.wecom_corp_id.strip()
            and self.wecom_agent_secret.strip()
            and self.wecom_token.strip()
            and self.wecom_encoding_aes_key.strip()
        )

    @property
    def cors_origins_list(self) -> list[str]:
        raw = self.cors_allow_origins.strip()
        if not raw:
            return []
        return [o.strip() for o in raw.split(",") if o.strip()]

    @property
    def wecom_kf_effective_secret(self) -> str:
        return self.wecom_kf_secret.strip() or self.wecom_agent_secret.strip()

    @property
    def wecom_kf_effective_token(self) -> str:
        return self.wecom_kf_token.strip() or self.wecom_token.strip()

    @property
    def wecom_kf_effective_aes_key(self) -> str:
        return self.wecom_kf_encoding_aes_key.strip() or self.wecom_encoding_aes_key.strip()

    @property
    def wecom_kf_enabled(self) -> bool:
        return bool(
            self.wecom_corp_id.strip()
            and self.wecom_kf_effective_secret
            and self.wecom_kf_effective_token
            and self.wecom_kf_effective_aes_key
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
