from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

import httpx

from app.connectors.base import BaseConnector
from app.connectors.wecom import WXBizMsgCrypt, WXBizMsgCryptError
from app.core.config import Settings
from app.core.http_client import get_shared_http_client
from app.models.domain import IngestPayload, SourceType
from app.parsers.registry import extract_first_url

logger = logging.getLogger(__name__)

_BVID_RE = re.compile(r"(?<![0-9A-Za-z])(BV1[0-9A-Za-z]{9})(?![0-9A-Za-z])")
_HEYBOX_QS_ID_RE = re.compile(r"(?:link_id|linkid)=([0-9A-Za-z]+)", re.IGNORECASE)
_HEYBOX_PATH_ID_RE = re.compile(r"/link/(\d+)", re.IGNORECASE)
_MAX_KF_MEDIA_BYTES = 20 * 1024 * 1024
_TOKEN_INVALID_ERRCODES = frozenset({40001, 40014, 42001})


@dataclass
class WeComKfEvent:
    """Normalized callback notification from WeCom Customer Service (kf_msg_or_event)."""

    event: str
    token: str = ""
    open_kfid: str = ""


def _resolve_miniprogram_url(title: str, pagepath: str, appid: str) -> str | None:
    """Recover canonical Bilibili / HeyBox URLs from mobile app MiniProgram shares."""
    decoded_path = urllib.parse.unquote(pagepath or "")
    low = f"{title} {decoded_path} {appid}".lower()

    if any(k in low for k in ("bvid=", "bilibili", "b站", "wx7564fd5313d24844", "pages/video")):
        bvid_match = _BVID_RE.search(f"{decoded_path} {title}")
        if bvid_match:
            return f"https://www.bilibili.com/video/{bvid_match.group(1)}"

    if any(k in low for k in ("小黑盒", "heybox", "xiaoheihe", "max-c")):
        hb_match = _HEYBOX_QS_ID_RE.search(decoded_path) or _HEYBOX_PATH_ID_RE.search(decoded_path)
        if hb_match:
            return f"https://www.xiaoheihe.cn/app/bbs/link/{hb_match.group(1)}"
    return None


def _parse_merged_msg(merged: dict[str, Any]) -> tuple[str, str, str | None]:
    """Flatten WeChat merged chat records (`merged_msg`) into readable text and optional single link."""
    mm_title = str(merged.get("title") or "微信合并转发聊天记录").strip()
    items = merged.get("item") or []
    lines: list[str] = [f"【{mm_title}】"]
    discovered_links: list[str] = []
    text_entries = 0

    for entry in items:
        if not isinstance(entry, dict):
            continue
        sender = str(entry.get("sender_name") or "成员").strip()
        raw_content = entry.get("msg_content")
        sub_obj: dict[str, Any] = {}
        if isinstance(raw_content, str) and raw_content.strip():
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict):
                    sub_obj = parsed
            except json.JSONDecodeError:
                lines.append(f"- {sender}：{raw_content.strip()}")
                text_entries += 1
                continue
        elif isinstance(raw_content, dict):
            sub_obj = raw_content

        sub_type = str(sub_obj.get("msgtype") or entry.get("msgtype") or "").lower()
        if sub_type in ("text", "1"):
            txt = str((sub_obj.get("text") or {}).get("content") or "").strip()
            if txt:
                lines.append(f"- {sender}：{txt}")
                text_entries += 1
                url = extract_first_url(txt)
                if url:
                    discovered_links.append(url)
        elif sub_type in ("link", "13"):
            lk = sub_obj.get("link") or {}
            l_title = str(lk.get("title") or "").strip()
            l_desc = str(lk.get("desc") or "").strip()
            l_url = str(lk.get("url") or "").strip()
            if l_url:
                discovered_links.append(l_url)
            summary = " - ".join(p for p in (l_title, l_desc, l_url) if p)
            if summary:
                lines.append(f"- {sender} [分享链接]：{summary}")
        elif sub_type in ("image", "2"):
            lines.append(f"- {sender}：[图片]")
        elif sub_type in ("miniprogram",):
            mp = sub_obj.get("miniprogram") or {}
            mp_title = str(mp.get("title") or "小程序").strip()
            mp_url = _resolve_miniprogram_url(
                mp_title, str(mp.get("pagepath") or ""), str(mp.get("appid") or "")
            )
            if mp_url:
                discovered_links.append(mp_url)
                lines.append(f"- {sender} [小程序]：{mp_title} ({mp_url})")
            else:
                lines.append(f"- {sender} [小程序]：{mp_title}")
        elif sub_type in ("file",):
            fn = str((sub_obj.get("file") or {}).get("filename") or "文件").strip()
            lines.append(f"- {sender} [文件]：{fn}")
        else:
            fallback = str(sub_obj.get("content") or "").strip()
            if fallback:
                lines.append(f"- {sender}：{fallback}")
                text_entries += 1

    # If the merged card only forwarded a single link without conversation, route directly to that URL
    single_url = discovered_links[0] if (len(discovered_links) == 1 and text_entries == 0) else None
    return mm_title, "\n".join(lines).strip(), single_url


def kf_message_to_payload(msg: dict[str, Any]) -> IngestPayload | None:
    """Convert one `kf/sync_msg` message entry into a normalized EchoBox IngestPayload."""
    if not isinstance(msg, dict):
        return None

    # origin: 3 = customer message from personal WeChat; 4 = system event; 5 = staff reply
    if int(msg.get("origin") or 0) != 3:
        return None

    msgid = str(msg.get("msgid") or "").strip()
    msgtype = str(msg.get("msgtype") or "").strip().lower()
    open_kfid = str(msg.get("open_kfid") or "").strip()
    ext_uid = str(msg.get("external_userid") or "").strip()
    ext_id = f"wecom_kf:{msgid}" if msgid else None
    base_meta = {
        "kf_open_kfid": open_kfid,
        "kf_external_userid": ext_uid,
        "kf_msgtype": msgtype,
    }

    if msgtype == "text":
        content = str((msg.get("text") or {}).get("content") or "").strip()
        if not content:
            return None
        raw_url = extract_first_url(content)
        note = content.replace(raw_url, "").strip() if raw_url else None
        return IngestPayload(
            connector="wecom_kf",
            source_type=None if raw_url else SourceType.TEXT,
            raw_url=raw_url,
            raw_text=content,
            user_note=note or None,
            external_msg_id=ext_id,
            extra_meta=base_meta,
        )

    if msgtype == "link":
        lk = msg.get("link") or {}
        title = str(lk.get("title") or "").strip()
        desc = str(lk.get("desc") or "").strip()
        url = str(lk.get("url") or "").strip()
        pic_url = str(lk.get("pic_url") or "").strip()
        combined = "\n".join(p for p in (title, desc) if p)
        return IngestPayload(
            connector="wecom_kf",
            source_type=None,  # Auto-routed by ParserRegistry (Bilibili / HeyBox / Web)
            raw_url=url or None,
            raw_text=combined or url or "微信转发链接",
            external_msg_id=ext_id,
            extra_meta={
                **base_meta,
                "card_title": title,
                "card_description": desc,
                "card_pic_url": pic_url,
            },
        )

    if msgtype == "image":
        media_id = str((msg.get("image") or {}).get("media_id") or "").strip()
        if not media_id:
            return None
        return IngestPayload(
            connector="wecom_kf",
            source_type=SourceType.IMAGE,
            raw_text="微信直接转发截图",
            external_msg_id=ext_id,
            extra_meta={
                **base_meta,
                "wecom_kf_media_id": media_id,
            },
        )

    if msgtype == "merged_msg":
        mm = msg.get("merged_msg") or {}
        mm_title, body_text, single_url = _parse_merged_msg(mm)
        if not body_text:
            return None
        return IngestPayload(
            connector="wecom_kf",
            source_type=None if single_url else SourceType.TEXT,
            raw_url=single_url,
            raw_text=body_text,
            external_msg_id=ext_id,
            extra_meta={**base_meta, "card_title": mm_title},
        )

    if msgtype == "miniprogram":
        mp = msg.get("miniprogram") or {}
        title = str(mp.get("title") or "微信小程序分享").strip()
        pagepath = str(mp.get("pagepath") or "").strip()
        appid = str(mp.get("appid") or "").strip()
        resolved_url = _resolve_miniprogram_url(title, pagepath, appid)
        if resolved_url:
            return IngestPayload(
                connector="wecom_kf",
                source_type=None,
                raw_url=resolved_url,
                raw_text=title,
                external_msg_id=ext_id,
                extra_meta={**base_meta, "card_title": title, "miniprogram_appid": appid},
            )
        lines = [f"小程序标题：{title}"]
        if appid:
            lines.append(f"AppID：{appid}")
        if pagepath:
            lines.append(f"页面路径：{pagepath}")
        return IngestPayload(
            connector="wecom_kf",
            source_type=SourceType.TEXT,
            raw_text="\n".join(lines),
            external_msg_id=ext_id,
            extra_meta={**base_meta, "card_title": title},
        )

    if msgtype in ("channels", "channels_shop_product", "channels_shop_order"):
        ch = msg.get(msgtype) or {}
        parts = [
            f"视频号：{ch.get('nickname')}" if ch.get("nickname") else "",
            f"标题：{ch.get('title')}" if ch.get("title") else "",
            f"商品：{ch.get('product_title')}" if ch.get("product_title") else "",
        ]
        summary = "\n".join(p for p in parts if p).strip()
        if not summary:
            return None
        return IngestPayload(
            connector="wecom_kf",
            source_type=SourceType.TEXT,
            raw_text=summary,
            external_msg_id=ext_id,
            extra_meta={**base_meta, "card_title": str(ch.get("title") or ch.get("nickname") or "微信视频号")},
        )

    if msgtype == "file":
        fobj = msg.get("file") or {}
        media_id = str(fobj.get("media_id") or "").strip()
        filename = str(fobj.get("filename") or "").strip()
        if not media_id:
            return None
        from pathlib import Path
        from app.parsers.document_parser import IMAGE_EXTENSIONS

        ext = Path(filename).suffix.lower() if filename else ""
        if ext and ext in IMAGE_EXTENSIONS:
            return IngestPayload(
                connector="wecom_kf",
                source_type=SourceType.IMAGE,
                raw_text=f"微信转发图片文件：{filename}",
                external_msg_id=ext_id,
                extra_meta={**base_meta, "wecom_kf_media_id": media_id, "filename": filename},
            )
        return IngestPayload(
            connector="wecom_kf",
            source_type=SourceType.DOCUMENT,
            raw_text=f"微信转发文档：{filename}" if filename else "微信转发文档",
            external_msg_id=ext_id,
            extra_meta={
                **base_meta,
                "wecom_kf_media_id": media_id,
                "filename": filename,
                "card_title": filename or "微信转发文档",
            },
        )

    if msgtype == "location":
        loc = msg.get("location") or {}
        name = str(loc.get("name") or "位置分享").strip()
        addr = str(loc.get("address") or "").strip()
        return IngestPayload(
            connector="wecom_kf",
            source_type=SourceType.TEXT,
            raw_text=f"位置：{name}\n地址：{addr}".strip(),
            external_msg_id=ext_id,
            extra_meta={**base_meta, "card_title": name},
        )

    logger.info("Ignoring unsupported WeCom KF msgtype=%s", msgtype)
    return None


class WeComKfConnector(BaseConnector):
    """Official WeCom Customer Service (微信客服 / kf/sync_msg) silent direct-forward connector.

    Allows forwarding messages, screenshots, link cards, MiniProgram shares, and merged chat
    records directly from personal WeChat's native Forward menu without copying links.
    """

    name = "wecom_kf"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._crypt: WXBizMsgCrypt | None = None
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()

        if self.settings.wecom_kf_enabled:
            try:
                self._crypt = WXBizMsgCrypt(
                    token=settings.wecom_kf_effective_token,
                    encoding_aes_key=settings.wecom_kf_effective_aes_key,
                    corp_id=settings.wecom_corp_id.strip(),
                )
            except WXBizMsgCryptError as exc:
                logger.warning("WeCom KF config present but invalid: %s", exc)

    def is_enabled(self) -> bool:
        return self.settings.wecom_kf_enabled and self._crypt is not None

    @property
    def crypt(self) -> WXBizMsgCrypt:
        if self._crypt is None:
            raise RuntimeError("WeCom KF connector is not configured")
        return self._crypt

    @property
    def allowed_external_userids(self) -> set[str]:
        raw = self.settings.wecom_kf_allowed_external_userids.strip()
        if not raw:
            return set()
        return {x.strip() for x in raw.split(",") if x.strip()}

    def verify_callback_url(self, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        return self.crypt.verify_url(msg_signature, timestamp, nonce, echostr)

    def parse_callback_event(
        self, msg_signature: str, timestamp: str, nonce: str, raw_xml: str
    ) -> WeComKfEvent | None:
        """Decrypt WeCom KF callback XML and return a WeComKfEvent if it is `kf_msg_or_event`."""
        plain_xml = self.crypt.decrypt_xml(msg_signature, timestamp, nonce, raw_xml)
        return self.parse_plain_event_xml(plain_xml)

    @staticmethod
    def parse_plain_event_xml(plain_xml: str) -> WeComKfEvent | None:
        try:
            root = ET.fromstring(plain_xml)
        except ET.ParseError:
            return None

        def _text(tag: str) -> str:
            node = root.find(tag)
            return node.text.strip() if node is not None and node.text else ""

        msg_type = _text("MsgType").lower()
        event = _text("Event").lower()
        if msg_type == "event" and event == "kf_msg_or_event":
            return WeComKfEvent(
                event=event,
                token=_text("Token"),
                open_kfid=_text("OpenKfId"),
            )
        return None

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
                        "corpsecret": self.settings.wecom_kf_effective_secret,
                    },
                    timeout=15.0,
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"微信客服获取凭证失败 (HTTP {resp.status_code})")
                data: dict[str, Any] = resp.json()
            except RuntimeError:
                raise
            except httpx.HTTPError as exc:
                raise RuntimeError(f"微信客服获取凭证网络异常: {exc.__class__.__name__}") from None

            if data.get("errcode", 0) != 0:
                raise RuntimeError(f"微信客服获取凭证失败 (errcode={data.get('errcode')}): {data.get('errmsg')}")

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

    async def download_media_with_filename(self, media_id: str) -> tuple[bytes, str | None]:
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
                        raise RuntimeError(f"微信客服媒体下载失败 (HTTP {resp.status_code})")
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if len(buf) + len(chunk) > _MAX_KF_MEDIA_BYTES:
                            raise RuntimeError("微信客服转发的文件超过 20 MB 上限")
                        buf.extend(chunk)
                    raw = bytes(buf)
                    ct = (resp.headers.get("content-type") or "").lower()
                    cd = resp.headers.get("content-disposition", "")
            except RuntimeError:
                raise
            except httpx.HTTPError as exc:
                raise RuntimeError(f"微信客服媒体下载网络异常: {exc.__class__.__name__}") from None

            err = self._extract_json_err(raw, ct)
            if err is not None:
                if attempt == 0 and int(err.get("errcode") or 0) in _TOKEN_INVALID_ERRCODES:
                    self._invalidate_token()
                    continue
                raise RuntimeError(f"微信客服媒体下载失败 (errcode={err.get('errcode')}): {err.get('errmsg')}")

            filename: str | None = None
            m_utf8 = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\s]+)", cd)
            if m_utf8:
                filename = urllib.parse.unquote(m_utf8.group(1)).strip().strip('"')
            else:
                m_plain = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\s]+)', cd)
                if m_plain:
                    raw_fn = (m_plain.group(1) or m_plain.group(2) or "").strip()
                    filename = urllib.parse.unquote(raw_fn)
            return raw, filename or None
        raise RuntimeError("微信客服媒体下载重试失败")

    async def download_media(self, media_id: str) -> bytes:
        content, _ = await self.download_media_with_filename(media_id)
        return content

    async def _sync_one_kfid(
        self,
        *,
        settings_service: Any,
        item_service: Any,
        cursors: dict[str, str],
        target_kfid: str,
        token: str,
    ) -> dict[str, Any]:
        cursor_key = target_kfid or "_default"
        cursor = cursors.get(cursor_key, "")
        ingested = 0
        skipped = 0
        pages = 0
        has_more = False
        allowed_uids = self.allowed_external_userids
        use_event_token = token

        client = get_shared_http_client()
        for _ in range(10):  # Safety page cap per trigger
            data: dict[str, Any] | None = None
            for attempt in range(2):
                access_token = await self.get_access_token(force_refresh=(attempt == 1))
                body: dict[str, Any] = {"limit": 100}
                if cursor:
                    body["cursor"] = cursor
                if use_event_token:
                    body["token"] = use_event_token
                if target_kfid:
                    body["open_kfid"] = target_kfid

                try:
                    resp = await client.post(
                        "https://qyapi.weixin.qq.com/cgi-bin/kf/sync_msg",
                        params={"access_token": access_token},
                        json=body,
                        timeout=20.0,
                    )
                except httpx.HTTPError as exc:
                    raise RuntimeError(f"微信客服拉取消息网络异常: {exc.__class__.__name__}") from None
                if resp.status_code >= 400:
                    raise RuntimeError(f"微信客服拉取消息失败 (HTTP {resp.status_code})")
                data = resp.json()
                errcode = int(data.get("errcode") or 0)
                if errcode == 0:
                    break
                if attempt == 0 and errcode in _TOKEN_INVALID_ERRCODES:
                    self._invalidate_token()
                    continue
                if attempt == 0 and errcode == 95007 and use_event_token:
                    # Callback event token expired (>10m); retry without it
                    use_event_token = ""
                    continue
                raise RuntimeError(f"微信客服拉取失败 (errcode={errcode}): {data.get('errmsg')}")

            assert data is not None
            pages += 1
            next_cursor = str(data.get("next_cursor") or "").strip()
            msg_list = data.get("msg_list") or []

            for msg in msg_list:
                if not isinstance(msg, dict):
                    continue
                if allowed_uids:
                    ext_uid = str(msg.get("external_userid") or "").strip()
                    # Fail closed when allowlist is enabled
                    if not ext_uid or ext_uid not in allowed_uids:
                        skipped += 1
                        continue
                elif self.settings.echobox_edge:
                    if not await settings_service.kf_gate.allow_message(msg):
                        skipped += 1
                        continue
                payload = kf_message_to_payload(msg)
                if payload is None:
                    skipped += 1
                    continue
                res = await item_service.ingest(payload)
                if res.deduplicated:
                    skipped += 1
                else:
                    ingested += 1

            if next_cursor and next_cursor != cursor:
                cursor = next_cursor
                cursors[cursor_key] = cursor
                await settings_service.save_kf_cursors(cursors)

            has_more = int(data.get("has_more") or 0) == 1
            if not has_more:
                break

        return {"ingested": ingested, "skipped": skipped, "pages": pages, "has_more": has_more}

    async def sync_messages(
        self,
        settings_service: Any,
        item_service: Any,
        token: str = "",
        open_kfid: str = "",
    ) -> dict[str, Any]:
        """Pull incremental KF messages via official `kf/sync_msg` and ingest them silently."""
        target_kfid = (open_kfid or self.settings.wecom_kf_open_kfid).strip()
        allowed_kfid = self.settings.wecom_kf_open_kfid.strip()
        if allowed_kfid and target_kfid and target_kfid != allowed_kfid:
            logger.info("Ignoring WeCom KF event for a different customer service account")
            return {"ingested": 0, "skipped": 0, "pages": 0, "has_more": False}

        async with self._sync_lock:
            cursors: dict[str, str] = await settings_service.get_kf_cursors()
            if target_kfid:
                kfids_to_sync = [target_kfid]
            else:
                saved_kfids = [k for k in cursors.keys() if k and k != "_default"]
                kfids_to_sync = saved_kfids or [""]

            total_in = 0
            total_skip = 0
            total_pages = 0
            any_more = False
            for kfid in kfids_to_sync:
                stats = await self._sync_one_kfid(
                    settings_service=settings_service,
                    item_service=item_service,
                    cursors=cursors,
                    target_kfid=kfid,
                    token=token,
                )
                total_in += stats["ingested"]
                total_skip += stats["skipped"]
                total_pages += stats["pages"]
                any_more = any_more or bool(stats["has_more"])

            logger.info(
                "WeCom KF sync complete (open_kfid=%s, pages=%d, ingested=%d, skipped=%d, has_more=%s)",
                target_kfid or ",".join(kfids_to_sync) or "all",
                total_pages,
                total_in,
                total_skip,
                any_more,
            )
            return {"ingested": total_in, "skipped": total_skip, "pages": total_pages, "has_more": any_more}
