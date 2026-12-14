"""Private WeCom Customer Service intake, scoped to the authenticated, single-worker deployment."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from typing import TYPE_CHECKING

from app.models.domain import utc_now_iso

if TYPE_CHECKING:
    from app.services.settings_service import SettingsService

_KEY = "kf_inbox_binding_v1"
_PREFIX = "EchoBox-"
_LIFETIME = 180


class KfGate:
    def __init__(self, owner: SettingsService) -> None:
        self.owner = owner
        self._lock = asyncio.Lock()
        self._clear()

    def _clear(self) -> None:
        self._challenge = b""
        self._until = 0.0
        self._pending = ""

    @property
    def mode(self) -> str:
        settings = self.owner.settings
        if not settings.wecom_kf_enabled:
            return "disabled"
        if settings.wecom_kf_allowed_external_userids.strip():
            return "configured"
        return "paired" if settings.echobox_edge else "unrestricted"

    def _tag(self, sender: str) -> str:
        key = self.owner.settings.app_secret.encode()
        return hmac.new(key, ("echobox-kf:v1:" + sender.strip()).encode(), hashlib.sha256).hexdigest()

    async def _members(self) -> dict:
        return await self.owner._get_raw(_KEY) or {}

    async def _add(self, tag: str, *, preserved: bool) -> None:
        members = await self._members()
        if tag not in members:
            if len(members) >= 12:
                raise ValueError("已达 12 个账号上限，请移除不再使用的绑定")
            members[tag] = {"since": utc_now_iso(), "preserved": preserved}
            await self.owner._set_raw(_KEY, members, is_secret=True)

    async def preserve(self, verified_sender: str) -> None:
        """Operator-only migration from a reviewed pre-upgrade backup. Never exposed over HTTP."""
        if self.mode != "paired" or not verified_sender.strip():
            raise ValueError("未确认历史发送人")
        async with self._lock:
            await self._add(self._tag(verified_sender), preserved=True)

    def _expire(self) -> None:
        if time.monotonic() >= self._until:
            self._clear()

    async def status(self) -> dict:
        async with self._lock:
            self._expire()
            info = {"mode": self.mode}
            if self.mode == "paired":
                members = await self._members()
                info.update(members=[{"id": tag[:12], **meta} for tag, meta in members.items()],
                            pending=self._pending[:12], expires_in=max(0, int(self._until - time.monotonic())))
            return info

    async def edit(self, action: str, member: str = "") -> dict:
        if self.mode != "paired":
            raise ValueError("此服务使用环境变量管理客服入口，或尚未启用")
        async with self._lock:
            self._expire()
            if action == "issue":
                code = _PREFIX + secrets.token_urlsafe(18)
                self._pending = ""
                self._challenge = hashlib.sha256(code.encode()).digest()
                self._until = time.monotonic() + _LIFETIME
                return {"code": code, "expires_in": _LIFETIME}
            if action == "confirm":
                if not self._pending or self._pending[:12] != member:
                    raise ValueError("未收到绑定请求或绑定码已过期")
                await self._add(self._pending, preserved=False)
            elif action == "remove":
                members = await self._members()
                selected = [tag for tag in members if tag[:12] == member]
                if len(selected) != 1:
                    raise ValueError("请选择已绑定的账号")
                if len(members) == 1:
                    raise ValueError("请先绑定替代账号，再移除最后一个账号")
                del members[selected[0]]
                await self.owner._set_raw(_KEY, members, is_secret=True)
            elif action != "cancel":
                raise ValueError("无效操作")
            self._clear()
            return {"ok": True}

    async def allow_message(self, message: dict) -> bool:
        # Called only on messages returned by WeCom's authenticated sync API,
        # never on sender-supplied webhook XML or user-created item metadata.
        sender = str(message.get("external_userid") or "").strip()
        if self.mode != "paired" or not sender or str(message.get("origin")) != "3":
            return False
        section = message.get("text")
        text = str(section.get("content") or "").strip() if isinstance(section, dict) else ""
        async with self._lock:
            self._expire()
            if message.get("msgtype") == "text" and text.startswith(_PREFIX) and len(text) == len(_PREFIX) + 24:
                if self._challenge and hmac.compare_digest(self._challenge, hashlib.sha256(text.encode()).digest()):
                    self._challenge = b""
                    self._pending = self._tag(sender)
                # Also consume expired, mistyped and replayed codes without storing them.
                return False
            return self._tag(sender) in await self._members()
