from __future__ import annotations

import asyncio
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from pathlib import Path

from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.domain import IngestPayload, SourceType
from app.models.schemas import IngestRequest, IngestResponse
from app.parsers.document_parser import IMAGE_EXTENSIONS, _is_image_bytes, is_document_filename
from app.parsers.voice_parser import is_audio_filename
from app.parsers.wechat_zip_utils import is_zip_archive, unpack_wechat_chat_zip

router = APIRouter(
    prefix="/ingest",
    tags=["1. 投递内容（发文字/链接/截图/语音）"],
    dependencies=[Depends(require_access_token)],
)

MAX_IMAGE_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_VOICE_UPLOAD_BYTES = 24 * 1024 * 1024  # 24 MB (under standard 25 MB ASR limit)


@router.post(
    "",
    response_model=IngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="投递文字或链接（B站 / 小黑盒 / 抖音 / 小红书 / 知乎 / YouTube / X / GitHub / 网页）",
    description="粘贴任意链接或随手文字即可，后端会自动规范化 URL 去重并在后台调用大模型生成分块总结。",
)
async def ingest_text_or_url(
    body: IngestRequest,
    container: AppContainer = Depends(get_container),
) -> IngestResponse:
    raw_url = (body.raw_url or "").strip() or None
    raw_text = (body.raw_text or "").strip() or None
    user_note = (body.user_note or "").strip() or None
    if not (raw_url or raw_text or user_note):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="请至少填写链接、正文内容或批注中的一项",
        )
    payload = IngestPayload(
        connector=(body.connector or "app_manual").strip() or "app_manual",
        source_type=(body.source_type or "").strip() or None,
        raw_url=raw_url,
        raw_text=raw_text,
        user_note=user_note,
        external_msg_id=(body.external_msg_id or "").strip() or None,
        collection_id=(body.collection_id or "").strip() or None,
        force_duplicate=bool(body.force_duplicate),
        append_note_on_duplicate=bool(body.append_note_on_duplicate),
    )
    return await container.item_service.ingest(payload)


@router.post(
    "/media",
    response_model=IngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传截图/图片、PDF/Word/Markdown 文档或语音文件进行 AI 总结",
    description="上传图片自动走视觉识图，上传 PDF / DOCX / MD / TXT 等文档自动提取全文，上传音频自动走语音转文字速记。",
)
async def ingest_media(
    file: UploadFile = File(..., description="选择截图图片、PDF/DOCX/MD/TXT 文档或音频文件（最大 20MB）"),
    user_note: str | None = Form(default=None, description="可选：顺手补一句备注，如「周末抄配装」"),
    connector: str = Form(default="app_manual", description="来源标识（默认 app_manual）"),
    collection_id: str | None = Form(default=None, description="可选：直接归入指定专题合集 ID"),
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
    clean_note = (user_note or "").strip() or None
    clean_col = (collection_id or "").strip() or None

    # 1. WeChat Android "Share to Other App" wraps shared link cards / messages into `聊天记录_*.zip`.
    #    Unpack it automatically so links route to their native parsers (HeyBox / Bilibili / XHS / Web)
    #    and images/docs/chat logs are ingested cleanly instead of being misclassified as broken images.
    if is_zip_archive(filename, ct, raw_bytes):
        unpacked = await asyncio.to_thread(unpack_wechat_chat_zip, raw_bytes, filename)
        if unpacked.is_chat_export and unpacked.mode == "urls" and unpacked.urls:
            first_resp: IngestResponse | None = None
            for idx, entry in enumerate(unpacked.urls):
                text_parts = []
                if entry.title and entry.title not in entry.url:
                    text_parts.append(entry.title)
                text_parts.append(entry.url)
                if idx == 0 and len(unpacked.urls) == 1 and unpacked.extra_prose:
                    text_parts.append(unpacked.extra_prose)
                extra_meta: dict = {"from_wechat_zip": True, "source_zip_filename": filename}
                if entry.title:
                    extra_meta["card_title"] = entry.title
                payload = IngestPayload(
                    connector=connector,
                    source_type=None,
                    raw_url=entry.url,
                    raw_text="\n".join(text_parts),
                    user_note=clean_note,
                    collection_id=clean_col,
                    append_note_on_duplicate=bool(clean_note),
                    extra_meta=extra_meta,
                )
                resp = await container.item_service.ingest(payload)
                if first_resp is None:
                    first_resp = resp
            if first_resp is not None:
                return first_resp

        if unpacked.is_chat_export and unpacked.mode == "files" and unpacked.files:
            first_resp = None
            merged_note = "\n".join(p for p in (clean_note, unpacked.extra_prose) if p).strip() or None
            for f_entry in unpacked.files:
                if f_entry.kind == "audio":
                    st = SourceType.VOICE
                elif f_entry.kind == "document":
                    st = SourceType.DOCUMENT
                else:
                    st = SourceType.IMAGE
                payload = IngestPayload(
                    connector=connector,
                    source_type=st,
                    raw_text=merged_note or f_entry.filename,
                    user_note=merged_note,
                    media_bytes=f_entry.data,
                    media_filename=f_entry.filename,
                    collection_id=clean_col,
                    extra_meta={
                        "filename": f_entry.filename,
                        "card_title": f_entry.filename,
                        "from_wechat_zip": True,
                    },
                )
                resp = await container.item_service.ingest(payload)
                if first_resp is None:
                    first_resp = resp
            if first_resp is not None:
                return first_resp

        if unpacked.is_chat_export and unpacked.mode == "chat_text" and unpacked.chat_text:
            chat_payload = IngestPayload(
                connector=connector,
                source_type=SourceType.TEXT,
                raw_text=unpacked.chat_text,
                user_note=clean_note,
                collection_id=clean_col,
                extra_meta={
                    "card_title": unpacked.title or "微信聊天记录",
                    "from_wechat_zip": True,
                    "source_zip_filename": filename,
                },
            )
            first_resp = await container.item_service.ingest(chat_payload)
            for f_entry in unpacked.files:
                st = (
                    SourceType.VOICE
                    if f_entry.kind == "audio"
                    else (SourceType.DOCUMENT if f_entry.kind == "document" else SourceType.IMAGE)
                )
                attach_note = "\n".join(
                    p for p in (clean_note, f"来自微信聊天记录附件：{unpacked.title or filename}") if p
                )
                await container.item_service.ingest(
                    IngestPayload(
                        connector=connector,
                        source_type=st,
                        raw_text=f_entry.filename,
                        user_note=attach_note,
                        media_bytes=f_entry.data,
                        media_filename=f_entry.filename,
                        collection_id=clean_col,
                        extra_meta={
                            "filename": f_entry.filename,
                            "card_title": f_entry.filename,
                            "from_wechat_zip": True,
                        },
                    )
                )
            return first_resp

        # Non-chat or unsupported ZIP: route to DOCUMENT rather than misclassifying as an image
        payload = IngestPayload(
            connector=connector,
            source_type=SourceType.DOCUMENT,
            raw_text=clean_note or filename,
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            collection_id=clean_col,
            extra_meta={"filename": filename, "card_title": filename},
        )
        return await container.item_service.ingest(payload)

    ext = Path(filename).suffix.lower()
    is_audio = is_audio_filename(filename) or ct.startswith("audio/")
    is_image = (not is_audio) and (
        ext in IMAGE_EXTENSIONS or ct.startswith("image/") or _is_image_bytes(raw_bytes)
    )

    if is_audio:
        payload = IngestPayload(
            connector=connector,
            source_type=SourceType.VOICE,
            raw_text=clean_note or filename or "语音速记",
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            collection_id=clean_col,
            extra_meta={"filename": filename, "card_title": clean_note[:36] if clean_note else "语音速记"},
        )
    elif is_image:
        payload = IngestPayload(
            connector=connector,
            source_type=SourceType.IMAGE,
            raw_text=clean_note or filename or "上传截图",
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            collection_id=clean_col,
        )
    else:
        payload = IngestPayload(
            connector=connector,
            source_type=SourceType.DOCUMENT,
            raw_text=clean_note or filename,
            user_note=clean_note,
            media_bytes=raw_bytes,
            media_filename=filename,
            collection_id=clean_col,
            extra_meta={"filename": filename, "card_title": filename},
        )
    return await container.item_service.ingest(payload)


@router.post(
    "/voice",
    response_model=IngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="语音速记：上传录音文件自动 ASR 转文字 + AI 整理要点并提炼待办",
    description="复用已配置的硅基流动 SenseVoice / OpenAI Whisper ASR 接口自动转写语音，并由 AI 提取核心要点与待办清单。",
)
async def ingest_voice(
    file: UploadFile = File(..., description="语音录音文件（支持 m4a / mp3 / wav / webm / ogg / aac，最大 24MB）"),
    user_note: str | None = Form(default=None, description="可选补充备注"),
    connector: str = Form(default="app_voice", description="来源标识（默认 app_voice）"),
    duration_sec: float | None = Form(default=None, description="可选录音时长（秒）"),
    collection_id: str | None = Form(default=None, description="可选：直接归入指定专题合集 ID"),
    container: AppContainer = Depends(get_container),
) -> IngestResponse:
    raw_bytes = await file.read(MAX_VOICE_UPLOAD_BYTES + 1)
    if not raw_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="上传的录音文件为空")
    if len(raw_bytes) > MAX_VOICE_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="录音文件大小不能超过 24 MB",
        )
    filename = file.filename or "voice.m4a"
    extra: dict = {"filename": filename, "card_title": (user_note[:36] if user_note else "语音速记")}
    if duration_sec is not None and duration_sec >= 0:
        extra["duration_sec"] = round(float(duration_sec), 1)
    payload = IngestPayload(
        connector=(connector or "app_voice").strip() or "app_voice",
        source_type=SourceType.VOICE,
        raw_text=user_note or "语音速记",
        user_note=(user_note or "").strip() or None,
        media_bytes=raw_bytes,
        media_filename=filename,
        collection_id=(collection_id or "").strip() or None,
        extra_meta=extra,
    )
    return await container.item_service.ingest(payload)
