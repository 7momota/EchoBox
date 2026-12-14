from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Response, status

from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.schemas import KbChatMessage, KbChatRequest, KbChatResponse

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/kb",
    tags=["2. 情报收件箱（查看/搜索/重试）"],
    dependencies=[Depends(require_access_token)],
)


@router.get("/chat", response_model=list[KbChatMessage], summary="获取全局知识库联合问答历史")
async def list_kb_chat(
    container: AppContainer = Depends(get_container),
) -> list[KbChatMessage]:
    return await container.item_service.list_kb_messages()


@router.post("/chat", response_model=KbChatResponse, summary="跨多条收藏联合问答（全局知识库 RAG）")
async def ask_kb_chat(
    body: KbChatRequest,
    container: AppContainer = Depends(get_container),
) -> KbChatResponse:
    try:
        return await container.item_service.chat_with_kb(
            message=body.message,
            collection_id=body.collection_id,
            source_type=body.source_type,
            include_quarantined=body.include_quarantined,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Global KB chat failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="知识库问答失败，请检查模型配置或稍后重试",
        ) from exc


@router.delete("/chat", status_code=status.HTTP_204_NO_CONTENT, summary="清空全局知识库对话历史")
async def clear_kb_chat(
    container: AppContainer = Depends(get_container),
) -> Response:
    await container.item_service.clear_kb_messages()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
