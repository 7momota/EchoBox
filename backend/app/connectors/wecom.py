from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import secrets
import struct
import time
from lxml import etree
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.connectors.base import BaseConnector
from app.core.config import Settings
from app.core.http_client import get_shared_http_client
from app.models.domain import IngestPayload, SourceType

logger = logging.getLogger(__name__)

_URL_RE = re.compile(
    r"https?://[^\s<>\"'\]）)【】《》「」，。！？；、\u4e00-\u9fff]+",
    re.IGNORECASE,
)
_MAX_WECOM_MEDIA_BYTES = 20 * 1024 * 1024
_TOKEN_INVALID_ERRCODES = frozenset({40001, 40014, 42001})


class WXBizMsgCryptError(Exception):
    """Raised when WeCom signature validation or AES decryption fails."""


def _safe_parse_xml(xml_text: str):
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml_text, re.IGNORECASE):
        raise WXBizMsgCryptError("Forbidden XML declaration")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, encoding="utf-8")
    try:
        return etree.fromstring(xml_text.encode("utf-8"), parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise WXBizMsgCryptError("Malformed WeCom XML") from exc


class WXBizMsgCrypt:
    """Official Enterprise WeChat (WeCom) AES-256-CBC + SHA1 message crypto."""

    BLOCK_SIZE = 32

    def __init__(self, token: str, encoding_aes_key: str, corp_id: str) -> None:
        self.token = token.strip()
        self.corp_id = corp_id.strip()
        try:
            raw_key = base64.b64decode(encoding_aes_key.strip() + "=", validate=True)
        except (ValueError, binascii.Error) as exc:
            raise WXBizMsgCryptError("EncodingAESKey is not valid Base64") from exc
        if len(raw_key) != 32:
            raise WXBizMsgCryptError("EncodingAESKey must decode to 32 bytes")
        self.aes_key = raw_key
        self.iv = raw_key[:16]

    def _signature(self, timestamp: str, nonce: str, encrypted: str) -> str:
        parts = sorted([self.token, timestamp, nonce, encrypted])
        return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()

    def _pkcs7_pad(self, data: bytes) -> bytes:
        amount = self.BLOCK_SIZE - (len(data) % self.BLOCK_SIZE)
        if amount == 0:
            amount = self.BLOCK_SIZE
        return data + bytes([amount]) * amount

    def _pkcs7_unpad(self, data: bytes) -> bytes:
        if not data:
            raise WXBizMsgCryptError("Empty decrypted payload")
        pad = data[-1]
        if pad < 1 or pad > self.BLOCK_SIZE or pad > len(data):
            raise WXBizMsgCryptError("Invalid PKCS7 padding")
        if data[-pad:] != bytes([pad]) * pad:
            raise WXBizMsgCryptError("Corrupted PKCS7 padding bytes")
        return data[:-pad]

    def encrypt_message(self, plaintext: str, timestamp: str, nonce: str) -> tuple[str, str]:
        """Encrypt plaintext and return (encrypted_b64, msg_signature). Used in tests & replies."""
        msg_bytes = plaintext.encode("utf-8")
        packed = (
            os.urandom(16)
            + struct.pack("!I", len(msg_bytes))
            + msg_bytes
            + self.corp_id.encode("utf-8")
        )
        padded = self._pkcs7_pad(packed)
        cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.iv))
        encryptor = cipher.encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()
        enc_b64 = base64.b64encode(ciphertext).decode("utf-8")
        sig = self._signature(timestamp, nonce, enc_b64)
        return enc_b64, sig

    def decrypt_message(self, msg_signature: str, timestamp: str, nonce: str, encrypted_b64: str) -> str:
        expected_sig = self._signature(timestamp, nonce, encrypted_b64)
        if not (msg_signature or "").isascii() or not secrets.compare_digest(expected_sig, msg_signature or ""):
            raise WXBizMsgCryptError("WeCom signature mismatch")

        try:
            ciphertext = base64.b64decode(encrypted_b64)
            cipher = Cipher(algorithms.AES(self.aes_key), modes.CBC(self.iv))
            decryptor = cipher.decryptor()
            decrypted = decryptor.update(ciphertext) + decryptor.finalize()
            unpadded = self._pkcs7_unpad(decrypted)
            if len(unpadded) < 20:
                raise WXBizMsgCryptError("Decrypted payload too short")
            msg_len = struct.unpack("!I", unpadded[16:20])[0]
            if 20 + msg_len > len(unpadded):
                raise WXBizMsgCryptError("Invalid decrypted message length")
            msg_bytes = unpadded[20 : 20 + msg_len]
            receive_id = unpadded[20 + msg_len :].decode("utf-8")
            plaintext = msg_bytes.decode("utf-8")
        except WXBizMsgCryptError:
            raise
        except Exception as exc:
            raise WXBizMsgCryptError(f"WeCom AES decryption failed: {exc}") from exc

        if not secrets.compare_digest(receive_id.encode(), self.corp_id.encode()):
            raise WXBizMsgCryptError("WeCom CorpID mismatch")
        return plaintext

    def verify_url(self, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        return self.decrypt_message(msg_signature, timestamp, nonce, echostr)

    def decrypt_xml(self, msg_signature: str, timestamp: str, nonce: str, post_xml: str) -> str:
        root = _safe_parse_xml(post_xml)
        encrypt_node = root.find("Encrypt")
        if encrypt_node is None or not encrypt_node.text:
            raise WXBizMsgCryptError("Missing <Encrypt> tag in XML")
        return self.decrypt_message(msg_signature, timestamp, nonce, encrypt_node.text.strip())


class WeComConnector(BaseConnector):
    """Silent one-way Enterprise WeChat (WeChat Plugin) ingestion connector."""

    name = "wecom"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._crypt: WXBizMsgCrypt | None = None
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

        if self.settings.wecom_enabled:
            try:
                self._crypt = WXBizMsgCrypt(
                    token=settings.wecom_token.strip(),
                    encoding_aes_key=settings.wecom_encoding_aes_key.strip(),
                    corp_id=settings.wecom_corp_id.strip(),
                )
            except WXBizMsgCryptError as exc:
                logger.warning("WeCom config present but invalid: %s", exc)

    def is_enabled(self) -> bool:
        return self.settings.wecom_enabled and self._crypt is not None

    @property
    def crypt(self) -> WXBizMsgCrypt:
        if self._crypt is None:
            raise RuntimeError("WeCom connector is not configured")
        return self._crypt

    def verify_callback_url(self, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        return self.crypt.verify_url(msg_signature, timestamp, nonce, echostr)

    def parse_plain_xml(self, plain_xml: str) -> IngestPayload | None:
        """Parse already-decrypted WeCom callback XML into a normalized IngestPayload."""
        root = _safe_parse_xml(plain_xml)

        def _text(tag: str) -> str:
            node = root.find(tag)
            return node.text.strip() if node is not None and node.text else ""

        msg_type = _text("MsgType").lower()
        msg_id = _text("MsgId") or None

        if msg_type == "text":
            content = _text("Content")
            if not content:
                return None
            url_match = _URL_RE.search(content)
            raw_url = url_match.group(0).rstrip(".,;:!?") if url_match else None
            note = content.replace(raw_url, "").strip() if raw_url else None
            return IngestPayload(
                connector=self.name,
                source_type=None if raw_url else SourceType.TEXT,
                raw_url=raw_url,
                raw_text=content,
                user_note=note or None,
                external_msg_id=f"wecom:{msg_id}" if msg_id else None,
            )

        if msg_type == "link":
            title = _text("Title")
            desc = _text("Description")
            url = _text("Url")
            pic_url = _text("PicUrl")
            combined_text = "\n".join(p for p in [title, desc] if p)
            return IngestPayload(
                connector=self.name,
                source_type=None,
                raw_url=url or None,
                raw_text=combined_text or None,
                external_msg_id=f"wecom:{msg_id}" if msg_id else None,
                extra_meta={
                    "card_title": title,
                    "card_description": desc,
                    "card_pic_url": pic_url,
                },
            )

        if msg_type == "image":
            media_id = _text("MediaId")
            pic_url = _text("PicUrl")
            return IngestPayload(
                connector=self.name,
                source_type=SourceType.IMAGE,
                raw_text="微信转发截图",
                external_msg_id=f"wecom:{msg_id}" if msg_id else None,
                extra_meta={
                    "wecom_media_id": media_id,
                    "wecom_pic_url": pic_url,
                },
            )

        logger.info("Ignoring unsupported WeCom MsgType=%s", msg_type)
        return None

    def parse_incoming_xml(self, msg_signature: str, timestamp: str, nonce: str, raw_xml: str) -> IngestPayload | None:
        """Decrypt WeCom callback XML and convert into a normalized IngestPayload."""
        plain_xml = self.crypt.decrypt_xml(msg_signature, timestamp, nonce, raw_xml)
        return self.parse_plain_xml(plain_xml)

    def _invalidate_token(self) -> None:
        self._access_token = None
        self._token_expires_at = 0.0

    async def get_access_token(self, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = time.time()
            if not force_refresh and self._access_token and now < self._token_expires_at:
                return self._access_token

            try:
                client = get_shared_http_client()
                resp = await client.get(
                    "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
                    params={
                        "corpid": self.settings.wecom_corp_id.strip(),
                        "corpsecret": self.settings.wecom_agent_secret.strip(),
                    },
                    timeout=15.0,
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"企微获取凭证失败 (HTTP {resp.status_code})")
                data: dict[str, Any] = resp.json()
            except RuntimeError:
                raise
            except httpx.HTTPError as exc:
                raise RuntimeError(f"企微获取凭证网络异常: {exc.__class__.__name__}") from None

            if data.get("errcode", 0) != 0:
                raise RuntimeError(f"企微获取凭证失败 (errcode={data.get('errcode')}): {data.get('errmsg')}")

            self._access_token = data["access_token"]
            expires_in = int(data.get("expires_in", 7200))
            self._token_expires_at = now + max(expires_in - 300, 60)
            return self._access_token

    @staticmethod
    def _extract_json_err(raw: bytes, content_type: str) -> dict[str, Any] | None:
        if "application/json" in content_type or (
            ("text/plain" in content_type or not content_type) and len(raw) < 4096 and raw.lstrip().startswith(b"{")
        ):
            try:
                obj = json.loads(raw.decode("utf-8", errors="ignore"))
                if isinstance(obj, dict) and obj.get("errcode", 0) != 0:
                    return obj
            except Exception:
                pass
        return None

    async def download_media(self, media_id: str) -> bytes:
        for attempt in range(2):
            token = await self.get_access_token(force_refresh=(attempt == 1))
            try:
                client = get_shared_http_client()
                async with client.stream(
                    "GET",
                    "https://qyapi.weixin.qq.com/cgi-bin/media/get",
                    params={"access_token": token, "media_id": media_id},
                    timeout=30.0,
                ) as resp:
                    if resp.status_code >= 400:
                        raise RuntimeError(f"企微媒体下载失败 (HTTP {resp.status_code})")
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if len(buf) + len(chunk) > _MAX_WECOM_MEDIA_BYTES:
                            raise RuntimeError("企微媒体文件超过 20 MB 上限")
                        buf.extend(chunk)
                    raw = bytes(buf)
                    ct = (resp.headers.get("content-type") or "").lower()
            except RuntimeError:
                raise
            except httpx.HTTPError as exc:
                raise RuntimeError(f"企微媒体下载网络异常: {exc.__class__.__name__}") from None

            err = self._extract_json_err(raw, ct)
            if err is not None:
                if attempt == 0 and int(err.get("errcode") or 0) in _TOKEN_INVALID_ERRCODES:
                    self._invalidate_token()
                    continue
                raise RuntimeError(f"企微媒体下载失败 (errcode={err.get('errcode')}): {err.get('errmsg')}")
            return raw
        raise RuntimeError("企微媒体下载重试失败")

    @staticmethod
    def _truncate_utf8(text: str, max_bytes: int) -> str:
        raw = (text or "").encode("utf-8")
        if len(raw) <= max_bytes:
            return text or ""
        cut = raw[: max(0, max_bytes - 3)]
        return cut.decode("utf-8", errors="ignore").rstrip() + "..."

    async def send_textcard(
        self,
        title: str,
        description: str,
        url: str,
        btntxt: str = "查看详情",
        touser: str = "@all",
    ) -> dict[str, Any]:
        """Send an official WeCom App textcard push (e.g., nightly digest summary) to WeChat."""
        if not self.is_enabled():
            raise RuntimeError("企业微信自建应用尚未配置")
        agent_id_str = (self.settings.wecom_agent_id or "").strip()
        if not agent_id_str.isdigit():
            raise RuntimeError("缺少有效的 WECOM_AGENT_ID，无法发送企微卡片")

        payload = {
            "touser": touser,
            "msgtype": "textcard",
            "agentid": int(agent_id_str),
            "textcard": {
                "title": self._truncate_utf8(title.strip() or "EchoBox 每日情报日报", 120),
                "description": self._truncate_utf8(description.strip() or "点击查看完整总结", 500),
                "url": self.settings.card_link(url),
                "btntxt": (btntxt or "查看详情").strip()[:4] or "查看详情",
            },
        }
        for attempt in range(2):
            token = await self.get_access_token(force_refresh=(attempt == 1))
            try:
                client = get_shared_http_client()
                resp = await client.post(
                    "https://qyapi.weixin.qq.com/cgi-bin/message/send",
                    params={"access_token": token},
                    json=payload,
                    timeout=15.0,
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"企微推送请求失败 (HTTP {resp.status_code})")
                data: dict[str, Any] = resp.json()
            except RuntimeError:
                raise
            except httpx.HTTPError as exc:
                raise RuntimeError(f"企微推送网络异常: {exc.__class__.__name__}") from None

            errcode = int(data.get("errcode") or 0)
            if errcode == 0:
                return data
            if attempt == 0 and errcode in _TOKEN_INVALID_ERRCODES:
                self._invalidate_token()
                continue
            raise RuntimeError(f"企微推送失败 (errcode={errcode}): {data.get('errmsg')}")
        raise RuntimeError("企微推送重试失败")
