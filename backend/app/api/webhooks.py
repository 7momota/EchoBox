from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from app.core.devices import rate_limit
from app.api.deps import AppContainer, get_container
from app.connectors.wecom import WXBizMsgCryptError
from app.connectors.wecom_kf import WeComKfConnector

logger = logging.getLogger(__name__)


async def _limit_webhook(request: Request) -> None:
    rate_limit(request, "webhooks", request.client.host if request.client else "", 180)


router = APIRouter(prefix="/webhooks", dependencies=[Depends(_limit_webhook)],
                    tags=["6. 内部与回调（图片 / 企微 / 健康检查）"])

# Keep strong references to background sync tasks until completion
_bg_tasks: set[asyncio.Task] = set()
_MAX_WEBHOOK_BODY_BYTES = 1 * 1024 * 1024  # 1 MB
_MAX_BG_SYNC_TASKS = 16


def _check_window(container: AppContainer, timestamp: str, nonce: str, signature: str) -> None:
    if (container.settings.echobox_edge and
            (not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) != 10
             or abs(time.time() - int(timestamp)) > 600 or not 1 <= len(nonce) <= 128
             or len(signature) != 40 or not signature.isascii())):
        raise HTTPException(403, "回调签名参数无效或时间已过期")


async def _read_bounded_body(request: Request, max_bytes: int = _MAX_WEBHOOK_BODY_BYTES) -> str:
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Webhook 请求体超过大小限制",
            )
        buf.extend(chunk)
    return buf.decode("utf-8", errors="ignore")


async def shutdown_webhook_tasks() -> None:
    """Cancel and await any pending background WeCom KF sync tasks on shutdown."""
    pending = list(_bg_tasks)
    for t in pending:
        if not t.done():
            t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    _bg_tasks.clear()


def _schedule_kf_sync(container: AppContainer, token: str = "", open_kfid: str = "") -> None:
    if len(_bg_tasks) >= _MAX_BG_SYNC_TASKS:
        logger.warning("Too many queued WeCom KF sync tasks (%d); coalescing trigger", len(_bg_tasks))
        return

    async def _run() -> None:
        try:
            await container.connectors.wecom_kf.sync_messages(
                settings_service=container.settings_service,
                item_service=container.item_service,
                token=token,
                open_kfid=open_kfid,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background WeCom KF sync failed (%s)", type(exc).__name__)

    task = asyncio.create_task(_run(), name="echobox-wecom-kf-sync")
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


@router.get("/wecom", summary="企业微信自建应用回调验签（由企微后台自动调用）")
async def wecom_verify_url(
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
    container: AppContainer = Depends(get_container),
) -> Response:
    if not container.connectors.wecom.is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="尚未启用企业微信配置")
    _check_window(container, timestamp, nonce, msg_signature)
    try:
        plain = container.connectors.wecom.verify_callback_url(
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            echostr=echostr,
        )
        return Response(content=plain, media_type="text/plain")
    except WXBizMsgCryptError as exc:
        logger.warning("WeCom URL verification failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="企微签名校验失败") from exc


@router.post("/wecom", summary="企业微信自建应用静默消息接收（由企微后台自动推送）")
async def wecom_receive_message(
    request: Request,
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    container: AppContainer = Depends(get_container),
) -> Response:
    """Silent one-way WeCom webhook: enqueue immediately and return empty 200 within 200ms."""
    if not container.connectors.wecom.is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="尚未启用企业微信配置")

    _check_window(container, timestamp, nonce, msg_signature)
    raw_xml = await _read_bounded_body(request)
    try:
        plain_xml = container.connectors.wecom.crypt.decrypt_xml(
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            post_xml=raw_xml,
        )
    except WXBizMsgCryptError as exc:
        logger.warning("WeCom message decrypt failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="企微消息解密失败") from exc

    # Also support kf_msg_or_event if user pointed WeCom KF callback to /webhooks/wecom
    if container.connectors.wecom_kf.is_enabled():
        kf_evt = WeComKfConnector.parse_plain_event_xml(plain_xml)
        if kf_evt is not None:
            _schedule_kf_sync(container, token=kf_evt.token, open_kfid=kf_evt.open_kfid)
            return Response(content="", status_code=status.HTTP_200_OK, media_type="text/plain")

    try:
        payload = container.connectors.wecom.parse_plain_xml(plain_xml)
    except WXBizMsgCryptError as exc:
        logger.warning("WeCom plain XML parse failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="企微消息格式错误") from exc

    if payload is not None:
        await container.item_service.ingest(payload)

    return Response(content="", status_code=status.HTTP_200_OK, media_type="text/plain")


@router.get("/wecom-kf", summary="微信客服回调地址验签（用于个人微信「转发」直达入口）")
async def wecom_kf_verify_url(
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
    container: AppContainer = Depends(get_container),
) -> Response:
    if not container.connectors.wecom_kf.is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="尚未启用微信客服配置")
    _check_window(container, timestamp, nonce, msg_signature)
    try:
        plain = container.connectors.wecom_kf.verify_callback_url(
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            echostr=echostr,
        )
        return Response(content=plain, media_type="text/plain")
    except WXBizMsgCryptError as exc:
        logger.warning("WeCom KF URL verification failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="微信客服签名校验失败") from exc


@router.post("/wecom-kf", summary="微信客服事件接收（触发后台静默 kf/sync_msg 拉取）")
async def wecom_kf_receive_event(
    request: Request,
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    container: AppContainer = Depends(get_container),
) -> Response:
    """Acknowledge WeCom KF `kf_msg_or_event` immediately and pull messages in background."""
    if not container.connectors.wecom_kf.is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="尚未启用微信客服配置")

    _check_window(container, timestamp, nonce, msg_signature)
    raw_xml = await _read_bounded_body(request)
    try:
        kf_evt = container.connectors.wecom_kf.parse_callback_event(
            msg_signature=msg_signature,
            timestamp=timestamp,
            nonce=nonce,
            raw_xml=raw_xml,
        )
    except WXBizMsgCryptError as exc:
        logger.warning("WeCom KF event decrypt failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="微信客服事件解密失败") from exc

    if kf_evt is not None:
        _schedule_kf_sync(container, token=kf_evt.token, open_kfid=kf_evt.open_kfid)

    return Response(content="", status_code=status.HTTP_200_OK, media_type="text/plain")
