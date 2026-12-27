from __future__ import annotations

import asyncio
import inspect
import math
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.domain import IngestPayload, SourceType
from app.models.schemas import (
    BatchIngestRequest,
    BatchIngestResponse,
    IngestReceiptResponse,
    IngestRequest,
    IngestResponse,
)
from app.parsers.document_parser import IMAGE_EXTENSIONS, _is_image_bytes
from app.parsers.voice_parser import is_audio_filename
from app.parsers.wechat_zip_utils import is_zip_archive, unpack_wechat_chat_zip
from app.services.ai_directives import merge_directives, parse_user_directives

router = APIRouter(
    prefix="/ingest",
    tags=["1. 投递内容（发文字/链接/截图/语音）"],
    dependencies=[Depends(require_access_token)],
)

MAX_IMAGE_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_VOICE_UPLOAD_BYTES = 24 * 1024 * 1024  # 24 MB (under standard 25 MB ASR limit)
_BATCH_CHUNK_SIZE = 10


def _can_use_ingest_batch(item_service: Any) -> bool:
    fn = getattr(item_service, "ingest_batch", None)
    if not callable(fn):
        return False
    return inspect.iscoroutinefunction(fn) or not isinstance(fn, Mock)


def _build_ingest_payload(body: IngestRequest, *, item_index: int | None = None) -> IngestPayload:
    raw_url = (body.raw_url or "").strip() or None
    raw_text_in = (body.raw_text or "").strip()
    user_note_in = (body.user_note or "").strip()

    cleaned_text, text_dir = parse_user_directives(raw_text_in) if raw_text_in else ("", None)
    cleaned_note, note_dir = parse_user_directives(user_note_in) if user_note_in else ("", None)

    raw_text = cleaned_text.strip() or None
    user_note = cleaned_note.strip() or None
    if not (raw_url or raw_text or user_note):
        prefix = f"第 {item_index + 1} 条：" if item_index is not None else ""
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{prefix}请至少填写链接、正文内容或批注中的一项",
        )

    inline_dir = merge_directives(note_dir, text_dir)
    explicit_dir = body.ai_directive.model_dump() if body.ai_directive is not None else None
    merged_dir = merge_directives(explicit_dir, inline_dir)

    return IngestPayload(
        connector=(body.connector or "app_manual").strip() or "app_manual",
        source_type=(body.source_type or "").strip() or None,
        raw_url=raw_url,
        raw_text=raw_text,
        user_note=user_note,
        external_msg_id=(body.external_msg_id or "").strip() or None,
        collection_id=(body.collection_id or "").strip() or None,
        force_duplicate=bool(body.force_duplicate),
        append_note_on_duplicate=bool(body.append_note_on_duplicate),
        ai_directive=merged_dir,
    )


@router.post(
    "",
    response_model=IngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="投递文字或链接（B站 / 小黑盒 / 抖音 / 小红书 / 知乎 / YouTube / X / GitHub / 网页）",
    description=(
        "粘贴任意链接或随手文字即可，后端会自动解析内联 #指令、规范化 URL 去重"
        "并在后台调用大模型生成分块总结。"
    ),
)
async def ingest_text_or_url(
    body: IngestRequest,
    container: AppContainer = Depends(get_container),
) -> IngestResponse:
    payload = _build_ingest_payload(body)
    return await container.item_service.ingest(payload)


@router.post(
    "/batch",
    response_model=BatchIngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="批量投递文字或链接（单次最多 10 条，共享原子入库事务）",
    description="一次提交 1~10 条文字或链接，自动解析内联 #指令并原子批量入库去重。",
)
async def ingest_batch(
    body: BatchIngestRequest,
    container: AppContainer = Depends(get_container),
) -> BatchIngestResponse:
    payloads = [
        _build_ingest_payload(item, item_index=idx)
        for idx, item in enumerate(body.items)
    ]
    results = await container.item_service.ingest_batch(payloads)
    return BatchIngestResponse(results=results)


@router.get(
    "/receipts/{external_msg_id}",
    response_model=IngestReceiptResponse,
    status_code=status.HTTP_200_OK,
    summary="按外部消息幂等 ID 查询投递回执状态",
    description="用于客户端在断网重传或批量补发前确认指定 external_msg_id 是否已成功入库。",
)
async def get_ingest_receipt(
    external_msg_id: str,
    container: AppContainer = Depends(get_container),
) -> IngestReceiptResponse:
    clean_id = external_msg_id.strip()
    if not clean_id or len(clean_id) > 320:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="external_msg_id 不能为空且长度不能超过 320",
        )
    return await container.item_service.get_receipt(clean_id)


@router.post(
    "/media",
    response_model=IngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传截图/图片、PDF/Word/Markdown 文档或语音文件进行 AI 总结",
    description=(
        "上传图片自动走视觉识图，上传 PDF / DOCX / MD / TXT 等文档自动提取全文，"
        "上传音频自动走语音转文字速记。"
    ),
)
async def ingest_media(
    file: UploadFile = File(
        ...,
        description="选择截图图片、PDF/DOCX/MD/TXT 文档或音频文件（最大 20MB）",
    ),
    user_note: str | None = Form(default=None, description="可选：顺手补一句备注，如「周末抄配装」"),
    connector: str = Form(default="app_manual", description="来源标识（默认 app_manual）"),
    collection_id: str | None = Form(default=None, description="可选：直接归入指定专题合集 ID"),
    external_msg_id: str | None = Form(
        default=None,
        max_length=256,
        description="可选：幂等外部消息 ID（用于断网安全重试）",
    ),
    container: AppContainer = Depends(get_container),
) -> IngestResponse:
    # Read at most MAX + 1 bytes to avoid buffering oversized payloads in RAM
    raw_bytes = await file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
    if not raw_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="上传的文件为空")
    if len(raw_bytes) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="文件大小不能超过 20 MB",
        )

    filename = file.filename or "upload"
    ct = (file.content_type or "").lower()
    raw_note = (user_note or "").strip()
    cleaned_note, note_directive = parse_user_directives(raw_note) if raw_note else ("", None)
    clean_note = cleaned_note.strip() or None
    clean_col = (collection_id or "").strip() or None
    clean_conn = (connector or "app_manual").strip() or "app_manual"
    ext_id = (external_msg_id or "").strip() or None

    # 1. WeChat Android "Share to Other App" wraps shared link cards / messages into `聊天记录_*.zip`.
    #    Unpack it automatically so links route to their native parsers (HeyBox / Bilibili / XHS / Web)
    #    and images/docs/chat logs are ingested cleanly instead of being misclassified as broken images.
    if is_zip_archive(filename, ct, raw_bytes):
        unpacked = await asyncio.to_thread(unpack_wechat_chat_zip, raw_bytes, filename)
        if unpacked.is_chat_export and unpacked.mode == "urls" and unpacked.urls:
            url_payloads: list[IngestPayload] = []
            for idx, entry in enumerate(unpacked.urls):
                text_parts = []
                if entry.title and entry.title not in entry.url:
                    text_parts.append(entry.title)
                text_parts.append(entry.url)
                if idx == 0 and len(unpacked.urls) == 1 and unpacked.extra_prose:
                    text_parts.append(unpacked.extra_prose)
                extra_meta: dict[str, Any] = {
                    "from_wechat_zip": True,
                    "source_zip_filename": filename,
                }
                if entry.title:
                    extra_meta["card_title"] = entry.title
                url_payloads.append(
                    IngestPayload(
                        connector=clean_conn,
                        source_type=None,
                        raw_url=entry.url,
                        raw_text="\n".join(text_parts),
                        user_note=clean_note,
                        external_msg_id=f"{ext_id}:url:{idx}" if ext_id else None,
                        collection_id=clean_col,
                        append_note_on_duplicate=bool(clean_note),
                        extra_meta=extra_meta,
                        ai_directive=note_directive,
                    )
                )

            first_resp: IngestResponse | None = None
            if len(url_payloads) > 1 and _can_use_ingest_batch(container.item_service):
                for offset in range(0, len(url_payloads), _BATCH_CHUNK_SIZE):
                    batch_res = await container.item_service.ingest_batch(
                        url_payloads[offset : offset + _BATCH_CHUNK_SIZE]
                    )
                    if first_resp is None and batch_res:
                        first_resp = batch_res[0]
            else:
                for payload in url_payloads:
                    resp = await container.item_service.ingest(payload)
                    if first_resp is None:
                        first_resp = resp
            if first_resp is not None:
                return first_resp

        if unpacked.is_chat_export and unpacked.mode == "files" and unpacked.files:
            first_resp = None
            merged_note = (
                "\n".join(p for p in (clean_note, unpacked.extra_prose) if p).strip() or None
            )
            for idx, f_entry in enumerate(unpacked.files):
                if f_entry.kind == "audio":
                    st = SourceType.VOICE
                elif f_entry.kind == "document":
                    st = SourceType.DOCUMENT
                else:
                    st = SourceType.IMAGE
                payload = IngestPayload(
                    connector=clean_conn,
                    source_type=st,
                    raw_text=merged_note or f_entry.filename,
                    user_note=merged_note,
                    media_bytes=f_entry.data,
                    media_filename=f_entry.filename,
                    external_msg_id=f"{ext_id}:file:{idx}" if ext_id else None,
                    collection_id=clean_col,
                    extra_meta={
                        "filename": f_entry.filename,
                        "card_title": f_entry.filename,
                        "from_wechat_zip": True,
                    },
                    ai_directive=note_directive,
                )
                resp = await container.item_service.ingest(payload)
                if first_resp is None:
                    first_resp = resp
            if first_resp is not None:
                return first_resp

        if unpacked.is_chat_export and unpacked.mode == "chat_text" and unpacked.chat_text:
            chat_payload = IngestPayload(
                connector=clean_conn,
                source_type=SourceType.TEXT,
                raw_text=unpacked.chat_text,
                user_note=clean_note,
                external_msg_id=f"{ext_id}:chat" if ext_id else None,
                force_duplicate=True,
                collection_id=clean_col,
                extra_meta={
                    "card_title": unpacked.title or "微信聊天记录",
                    "from_wechat_zip": True,
                    "source_zip_filename": filename,
                },
                ai_directive=note_directive,
            )
            first_resp = await container.item_service.ingest(chat_payload)
            for idx, f_entry in enumerate(unpacked.files):
                st = (
                    SourceType.VOICE
                    if f_entry.kind == "audio"
                    else (SourceType.DOCUMENT if f_entry.kind == "document" else SourceType.IMAGE)
                )
                attach_note = "\n".join(
                    p
                    for p in (clean_note, f"来自微信聊天记录附件：{unpacked.title or filename}")
                    if p
                )
                await container.item_service.ingest(
                    IngestPayload(
                        connector=clean_conn,
                        source_type=st,
                        raw_text=f_entry.filename,
                        user_note=attach_note,
                        media_bytes=f_entry.data,
                        media_filename=f_entry.filename,
                        external_msg_id=f"{ext_id}:file:{idx}" if ext_id else None,
                        collection_id=clean_col,
                        extra_meta={
                            "filename": f_entry.filename,
                            "card_title": f_entry.filename,
                            "from_wechat_zip": True,
                        },
                        ai_directive=note_directive,
                    )
                )
            return first_resp

        # Non-chat or unsupported ZIP: route to DOCUMENT rather than misclassifying as an image
        payload = IngestPayload(
            connector=clean_conn,
            source_type=SourceType.DOCUMENT,
            raw_text=clean_note or filename,
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            external_msg_id=ext_id,
            collection_id=clean_col,
            extra_meta={"filename": filename, "card_title": filename},
            ai_directive=note_directive,
        )
        return await container.item_service.ingest(payload)

    ext = Path(filename).suffix.lower()
    is_audio = is_audio_filename(filename) or ct.startswith("audio/")
    is_image = (not is_audio) and (
        ext in IMAGE_EXTENSIONS or ct.startswith("image/") or _is_image_bytes(raw_bytes)
    )

    if is_audio:
        payload = IngestPayload(
            connector=clean_conn,
            source_type=SourceType.VOICE,
            raw_text=clean_note or filename or "语音速记",
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            external_msg_id=ext_id,
            collection_id=clean_col,
            extra_meta={
                "filename": filename,
                "card_title": clean_note[:36] if clean_note else "语音速记",
            },
            ai_directive=note_directive,
        )
    elif is_image:
        payload = IngestPayload(
            connector=clean_conn,
            source_type=SourceType.IMAGE,
            raw_text=clean_note or filename or "上传截图",
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            external_msg_id=ext_id,
            collection_id=clean_col,
            ai_directive=note_directive,
        )
    else:
        payload = IngestPayload(
            connector=clean_conn,
            source_type=SourceType.DOCUMENT,
            raw_text=clean_note or filename,
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            external_msg_id=ext_id,
            collection_id=clean_col,
            extra_meta={"filename": filename, "card_title": filename},
            ai_directive=note_directive,
        )
    return await container.item_service.ingest(payload)


@router.post(
    "/voice",
    response_model=IngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="语音速记：上传录音文件自动 ASR 转文字 + AI 整理要点并提炼待办",
    description=(
        "复用已配置的硅基流动 SenseVoice / OpenAI Whisper ASR 接口自动转写语音，"
        "并由 AI 提取核心要点与待办清单。"
    ),
)
async def ingest_voice(
    file: UploadFile = File(
        ...,
        description="语音录音文件（支持 m4a / mp3 / wav / webm / ogg / aac，最大 24MB）",
    ),
    user_note: str | None = Form(default=None, description="可选补充备注"),
    connector: str = Form(default="app_voice", description="来源标识（默认 app_voice）"),
    duration_sec: float | None = Form(default=None, description="可选录音时长（秒）"),
    collection_id: str | None = Form(default=None, description="可选：直接归入指定专题合集 ID"),
    external_msg_id: str | None = Form(
        default=None,
        max_length=256,
        description="可选：幂等外部消息 ID（用于断网安全重试）",
    ),
    container: AppContainer = Depends(get_container),
) -> IngestResponse:
    if duration_sec is not None and not (math.isfinite(duration_sec) and 0 <= duration_sec <= 86400):
        raise HTTPException(status_code=422, detail="录音时长参数无效")
    raw_bytes = await file.read(MAX_VOICE_UPLOAD_BYTES + 1)
    if not raw_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="上传的录音文件为空")
    if len(raw_bytes) > MAX_VOICE_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="录音文件大小不能超过 24 MB",
        )
    filename = file.filename or "voice.m4a"
    raw_note = (user_note or "").strip()
    cleaned_note, note_directive = parse_user_directives(raw_note) if raw_note else ("", None)
    clean_note = cleaned_note.strip() or None
    ext_id = (external_msg_id or "").strip() or None
    extra: dict[str, Any] = {
        "filename": filename,
        "card_title": (clean_note[:36] if clean_note else "语音速记"),
    }
    if duration_sec is not None:
        extra["duration_sec"] = round(float(duration_sec), 1)
    payload = IngestPayload(
        connector=(connector or "app_voice").strip() or "app_voice",
        source_type=SourceType.VOICE,
        raw_text=clean_note or "语音速记",
        user_note=clean_note,
        media_bytes=raw_bytes,
        media_filename=filename,
        external_msg_id=ext_id,
        collection_id=(collection_id or "").strip() or None,
        extra_meta=extra,
        ai_directive=note_directive,
    )
    return await container.item_service.ingest(payload)
