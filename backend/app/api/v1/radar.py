from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.deps import AppContainer, get_container
from app.core.net_guard import UnsafeUrlError
from app.core.security import require_access_token
from app.models.schemas import (
    RadarFeedCreateRequest,
    RadarFeedResponse,
    RadarFeedUpdateRequest,
    RadarPollResult,
)

router = APIRouter(
    prefix="/radar",
    tags=["8. 主动情报雷达 (RSS / Atom / GitHub Releases)"],
    dependencies=[Depends(require_access_token)],
)


@router.get(
    "/presets",
    response_model=list[dict[str, str]],
    summary="获取内置精选订阅源预设（RSS / Atom / GitHub Releases）",
)
async def list_radar_presets(
    container: AppContainer = Depends(get_container),
) -> list[dict[str, str]]:
    return container.radar_service.list_presets()


@router.get(
    "/feeds",
    response_model=list[RadarFeedResponse],
    summary="查看已配置的主动情报雷达订阅源列表",
)
async def list_radar_feeds(
    container: AppContainer = Depends(get_container),
) -> list[RadarFeedResponse]:
    return await container.radar_service.list_feeds()


@router.post(
    "/feeds",
    response_model=RadarFeedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="新增一个情报雷达订阅源",
)
async def create_radar_feed(
    body: RadarFeedCreateRequest,
    container: AppContainer = Depends(get_container),
) -> RadarFeedResponse:
    try:
        return await container.radar_service.create_feed(body)
    except (UnsafeUrlError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.patch(
    "/feeds/{feed_id}",
    response_model=RadarFeedResponse,
    summary="更新情报雷达订阅源配置（关键词过滤、频率、启停等）",
)
async def update_radar_feed(
    feed_id: str,
    body: RadarFeedUpdateRequest,
    container: AppContainer = Depends(get_container),
) -> RadarFeedResponse:
    try:
        updated = await container.radar_service.update_feed(feed_id, body)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="找不到该订阅源",
        )
    return updated


@router.delete(
    "/feeds/{feed_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除情报雷达订阅源",
)
async def delete_radar_feed(
    feed_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.radar_service.delete_feed(feed_id)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="找不到该订阅源",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/feeds/{feed_id}/poll",
    response_model=RadarPollResult,
    summary="立即抓取并过滤单个订阅源",
)
async def poll_radar_feed(
    feed_id: str,
    force: bool = Query(default=False, description="是否忽略 ETag / Last-Modified 缓存强制拉取"),
    container: AppContainer = Depends(get_container),
) -> RadarPollResult:
    try:
        return await container.radar_service.poll_feed(feed_id, force=force)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@router.post(
    "/poll-all",
    response_model=list[RadarPollResult],
    summary="立即巡检全部已启用的订阅源",
)
async def poll_all_radar_feeds(
    force_all: bool = Query(default=True, description="是否忽略轮询间隔立即巡检全部已启用订阅源"),
    container: AppContainer = Depends(get_container),
) -> list[RadarPollResult]:
    return await container.radar_service.poll_due_feeds(force_all=force_all)
