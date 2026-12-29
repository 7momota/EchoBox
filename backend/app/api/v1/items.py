from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status

from app.api.conditional import ConditionalRoute
from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.schemas import (
    AiActionRequest,
    AiActionResponse,
    AuditBackfillResponse,
    BatchArchiveQuarantineRequest,
    BatchItemsRequest,
    BatchItemsResponse,
    ItemChatMessage,
    ItemChatRequest,
    ItemChatResponse,
    ItemDetail,
    ItemFacetsResponse,
    ItemListItem,
    ItemListResponse,
    ItemUpdateRequest,
    PerspectiveListResponse,
    PerspectiveRequest,
    PerspectiveResponse,
    RetryRequest,
    ReviewMarkRequest,
    ReviewResponse,
    SemanticSearchResponse,
    SummaryLens,
)
from app.services.llm_service import MissingModelKey

logger = logging.getLogger(__name__)


def _get_perspective_service(container: AppContainer) -> Any:
    svc = getattr(container, "perspective_service", None)
    if svc is None:
        from app.services.perspective_service import PerspectiveService

        svc = PerspectiveService(
            db=container.db,
            settings_service=container.settings_service,
            llm_service=container.llm_service,
            event_bus=container.event_bus,
        )
        setattr(container, "perspective_service", svc)
    return svc

router = APIRouter(
    route_class=ConditionalRoute,
    prefix="/items",
    tags=["2. 情报收件箱（查看/搜索/重试）"],
    dependencies=[Depends(require_access_token)],
)


@router.get(
    "",
    response_model=ItemListResponse,
    summary="查看情报列表 / 中文全文搜索（支持搜截图）",
)
async def list_items(
    page: int = Query(default=1, ge=1, description="页码（从 1 开始）"),
    page_size: int = Query(default=20, ge=1, le=100, description="每页条数"),
    source_type: str | None = Query(default=None, description="按来源筛选：bilibili / heybox / douyin / xiaohongshu / zhihu / youtube / x / voice / github / document / image / text / web"),
    category: str | None = Query(default=None, description="按 AI 分类筛选"),
    tag: str | None = Query(default=None, description="按单个标签筛选"),
    item_status: str | None = Query(default=None, alias="status", description="按状态筛选：pending / completed / degraded / failed"),
    is_archived: bool | None = Query(default=None, description="是否查看已归档（false=活跃，true=已归档；专题视图默认不限）"),
    is_read: bool | None = Query(default=None, description="按阅读状态筛选，false 为未读"),
    is_starred: bool | None = Query(default=None, description="是否仅看标星"),
    collection_id: str | None = Query(default=None, description="按专题合集 ID 筛选"),
    quality_scope: str | None = Query(default=None, description="按鉴真范围筛选：all / trusted / quarantine / high / normal / low / caution"),
    q: str | None = Query(default=None, description="搜索关键词（可搜标题、摘要、标签及 AI 识别的截图内容）"),
    container: AppContainer = Depends(get_container),
) -> ItemListResponse:
    effective_archived = is_archived if is_archived is not None else (None if collection_id else False)
    return await container.item_service.list_items(
        page=page,
        page_size=page_size,
        source_type=source_type,
        category=category,
        tag=tag,
        status=item_status,
        is_archived=effective_archived,
        is_read=is_read,
        is_starred=is_starred,
        collection_id=collection_id,
        quality_scope=quality_scope,
        q=q,
    )


@router.get(
    "/facets",
    response_model=ItemFacetsResponse,
    summary="获取活跃收藏的分类与标签聚合统计（用于标签/分类快速浏览）",
)
async def get_item_facets(
    container: AppContainer = Depends(get_container),
) -> ItemFacetsResponse:
    return await container.item_service.get_facets()


@router.get(
    "/review",
    response_model=ReviewResponse,
    summary="「防吃灰」今日回顾与到期稍后提醒列表",
)
async def get_review_items(
    limit: int = Query(default=3, ge=1, le=6, description="今日随机/间隔唤醒条数（1~6）"),
    refresh: bool = Query(default=False, description="是否换一批随机回顾"),
    container: AppContainer = Depends(get_container),
) -> ReviewResponse:
    return await container.item_service.get_review_data(limit=limit, refresh=refresh)


@router.get(
    "/semantic-search",
    response_model=SemanticSearchResponse,
    summary="AI 语义泛化搜索（支持大白话描述与同义词联想）",
)
async def semantic_search_items(
    q: str = Query(..., min_length=1, description="自然语言描述或模糊关键词，如「之前看过的谷歌写代码工具省钱帖子」"),
    source_type: str | None = Query(default=None, description="按来源筛选：heybox / bilibili / douyin / xiaohongshu / zhihu / youtube / x / voice / github / document / image / text / web"),
    category: str | None = Query(default=None, description="按 AI 分类筛选"),
    tag: str | None = Query(default=None, description="按单个标签筛选"),
    is_archived: bool | None = Query(default=None, description="是否搜索已归档"),
    is_read: bool | None = Query(default=None, description="按阅读状态筛选，false 为未读"),
    is_starred: bool | None = Query(default=None, description="是否仅搜标星"),
    collection_id: str | None = Query(default=None, description="按专题合集 ID 筛选"),
    quality_scope: str | None = Query(default=None, description="按鉴真范围筛选：all / trusted / quarantine / high / normal / low / caution"),
    limit: int = Query(default=20, ge=1, le=50, description="最多返回条数"),
    container: AppContainer = Depends(get_container),
) -> SemanticSearchResponse:
    effective_archived = is_archived if is_archived is not None else (None if collection_id else False)
    return await container.item_service.semantic_search(
        q=q,
        tag=tag,
        source_type=source_type,
        category=category,
        is_archived=effective_archived,
        is_read=is_read,
        is_starred=is_starred,
        collection_id=collection_id,
        quality_scope=quality_scope,
        limit=limit,
    )


@router.post(
    "/audit-backfill",
    response_model=AuditBackfillResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="一键批量补全历史旧条目的第 2 阶段 AI 鉴真评估（不重抓网页）",
)
async def audit_backfill_items(
    limit: int = Query(default=200, ge=1, le=500),
    container: AppContainer = Depends(get_container),
) -> AuditBackfillResponse:
    return await container.item_service.audit_backfill_unaudited(limit=limit)


@router.post(
    "/quarantine/archive",
    summary="批量归档风险与低质库中的活跃条目",
)
async def archive_quarantine_items(
    body: BatchArchiveQuarantineRequest | None = None,
    container: AppContainer = Depends(get_container),
) -> dict:
    req = body or BatchArchiveQuarantineRequest()
    archived = await container.item_service.batch_archive_quarantine(level=req.level)
    return {"archived": archived, "level": req.level}


@router.post(
    "/batch",
    response_model=BatchItemsResponse,
    summary="批量操作多选情报（已读 / 未读 / 标星 / 归档 / 删除 / 加入专题 / 批量打标 / 批量鉴真评级）",
)
async def batch_manage_items(
    body: BatchItemsRequest,
    container: AppContainer = Depends(get_container),
) -> BatchItemsResponse:
    try:
        return await container.item_service.batch_items(body)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/cards", summary="仅刷新指定情报的列表卡片")
async def refresh_cards(
    item_ids: list[str] = Body(..., min_length=1, max_length=100),
    container: AppContainer = Depends(get_container),
) -> list[ItemListItem]:
    return await container.item_service.get_cards(item_ids)


@router.get("/{item_id}", response_model=ItemDetail, summary="查看单条情报的完整分块总结")
async def get_item(
    item_id: str,
    include_content: bool = Query(default=True, description="是否返回完整原文与原始文本"),
    container: AppContainer = Depends(get_container),
) -> ItemDetail:
    detail = await container.item_service.get_detail(item_id, include_content=include_content)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return detail


@router.patch("/{item_id}", response_model=ItemDetail, summary="标记已读 / 标星 / 归档 / 修改备注")
async def update_item(
    item_id: str,
    body: ItemUpdateRequest,
    container: AppContainer = Depends(get_container),
) -> ItemDetail:
    updated = await container.item_service.update_item(item_id, body)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return updated


@router.post("/{item_id}/retry", status_code=status.HTTP_202_ACCEPTED, summary="一键重新抓取或重新总结")
async def retry_item(
    item_id: str,
    body: RetryRequest | None = None,
    container: AppContainer = Depends(get_container),
) -> dict:
    reparse = body.reparse if body is not None else True
    ok = await container.item_service.retry_item(item_id, reparse=reparse)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return {"item_id": item_id, "status": "pending", "reparse": reparse}


@router.post("/{item_id}/audit", status_code=status.HTTP_202_ACCEPTED, summary="仅重新执行第 2 阶段 AI 鉴真与批判审视（不重抓网页）")
async def audit_single_item(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> dict:
    ok = await container.item_service.audit_item(item_id)
    if ok is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return {"item_id": item_id, "queued": ok}


@router.get("/{item_id}/snapshot", summary="获取站内保存的原文离线快照与本地配图")
async def get_item_snapshot(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> dict:
    snap = await container.item_service.get_snapshot(item_id)
    if snap is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return snap


@router.post("/{item_id}/reviewed", response_model=ItemDetail, summary="标记已回顾或延后稍后提醒")
async def mark_item_reviewed(
    item_id: str,
    body: ReviewMarkRequest | None = None,
    container: AppContainer = Depends(get_container),
) -> ItemDetail:
    req = body or ReviewMarkRequest()
    updated = await container.item_service.mark_reviewed(
        item_id=item_id,
        clear_reminder=req.clear_reminder,
        snooze_hours=req.snooze_hours,
        spaced_next=req.spaced_next,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return updated


@router.get("/{item_id}/export", summary="导出单条情报为 Markdown")
async def export_item(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    md = await container.item_service.export_markdown(item_id)
    if md is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return Response(content=md, media_type="text/markdown; charset=utf-8")


@router.get("/{item_id}/chat", response_model=list[ItemChatMessage], summary="获取某条情报的 AI 追问对话历史")
async def get_item_chat(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> list[ItemChatMessage]:
    msgs = await container.item_service.list_chat_messages(item_id)
    if msgs is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return msgs


@router.post("/{item_id}/chat", response_model=ItemChatResponse, summary="针对该条情报追问 AI（支持多轮上下文与带图追问）")
async def chat_with_item(
    item_id: str,
    body: ItemChatRequest,
    container: AppContainer = Depends(get_container),
) -> ItemChatResponse:
    try:
        res = await container.item_service.chat_with_item(
            item_id=item_id,
            message=body.message,
            include_images=body.include_images,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Item follow-up chat failed for %s: %s", item_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="AI 追问失败，请检查模型配置或稍后重试",
        ) from exc

    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return res


@router.delete("/{item_id}/chat", status_code=status.HTTP_204_NO_CONTENT, summary="清空某条情报的 AI 追问记录")
async def clear_item_chat(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.item_service.clear_chat_messages(item_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{item_id}/perspectives",
    response_model=PerspectiveListResponse,
    summary="查看某条情报已缓存的多视角总结与 AI 加工结果",
)
async def list_item_perspectives(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> PerspectiveListResponse:
    svc = _get_perspective_service(container)
    try:
        res = await svc.list_perspectives(item_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报") from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return res


@router.get(
    "/{item_id}/perspectives/{lens}",
    response_model=PerspectiveResponse,
    summary="获取某条情报指定阅读视角的已缓存结果",
)
async def get_item_perspective(
    item_id: str,
    lens: SummaryLens,
    container: AppContainer = Depends(get_container),
) -> PerspectiveResponse:
    svc = _get_perspective_service(container)
    try:
        res = await svc.get_perspective(item_id, lens)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="尚未生成该视角总结")
    return res


@router.post(
    "/{item_id}/perspectives/{lens}",
    response_model=PerspectiveResponse,
    summary="为单条情报按指定阅读视角生成或刷新总结（带内容哈希缓存）",
)
async def generate_item_perspective(
    item_id: str,
    lens: SummaryLens,
    body: PerspectiveRequest | None = None,
    container: AppContainer = Depends(get_container),
) -> PerspectiveResponse:
    svc = _get_perspective_service(container)
    req = body or PerspectiveRequest()
    try:
        res = await svc.generate_perspective(
            item_id,
            lens,
            force=req.force,
            instruction=req.instruction,
            include_images=req.include_images,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报") from exc
    except (ValueError, MissingModelKey) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Generate perspective %s failed for %s: %s", lens, item_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="视角总结生成失败，请检查模型配置或稍后重试",
        ) from exc
    if not res.cached:
        container.db.bump_version()
    return res


@router.delete(
    "/{item_id}/perspectives/{lens}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除单条情报指定视角的缓存结果",
)
async def delete_item_perspective(
    item_id: str,
    lens: SummaryLens,
    container: AppContainer = Depends(get_container),
) -> Response:
    svc = _get_perspective_service(container)
    try:
        ok = await svc.delete_perspective(item_id, lens)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该视角缓存")
    container.db.bump_version()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{item_id}/ai-actions",
    response_model=AiActionResponse,
    summary="对单条情报执行一键 AI 加工动作（行动清单 / 复习闪卡 / 批判追问）",
)
async def run_item_ai_action(
    item_id: str,
    body: AiActionRequest,
    container: AppContainer = Depends(get_container),
) -> AiActionResponse:
    svc = _get_perspective_service(container)
    try:
        res = await svc.run_ai_action(item_id, body)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报") from exc
    except (ValueError, MissingModelKey) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("AI action %s failed for %s: %s", body.action, item_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="AI 加工执行失败，请检查模型配置或稍后重试",
        ) from exc
    if not res.cached:
        container.db.bump_version()
    return res


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT, summary="删除情报（同时清理本地截图）")
async def delete_item(
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.item_service.delete_item(item_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该条情报")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
