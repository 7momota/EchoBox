from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.deps import AppContainer, get_container
from app.core.net_guard import UnsafeUrlError
from app.core.security import require_access_token
from app.models.schemas import (
    RadarFeedCreateRequest,
    RadarFeedResponse,
    RadarFeedUpdateRequest,
    RadarPlatformInfo,
    RadarPollResult,
    RadarQueryCreateRequest,
    RadarQueryProbeResult,
    RadarQueryResponse,
    RadarQueryUpdateRequest,
)

router = APIRouter(
    prefix="/radar",
    tags=["8. 主动情报雷达 (关键词热讯探测 / RSS / Atom / GitHub Releases)"],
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
            detail="找不到该订阅源",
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


# ==================== V4.6 Multi-Platform Keyword Radar ====================


@router.get(
    "/platforms",
    response_model=list[RadarPlatformInfo],
    summary="获取支持关键词探测的 5 大平台及 Cookie 就绪状态",
)
async def list_radar_platforms(
    container: AppContainer = Depends(get_container),
) -> list[RadarPlatformInfo]:
    return await container.radar_service.list_platforms()


@router.get(
    "/query-presets",
    response_model=list[dict[str, Any]],
    summary="获取内置关键词探测预设（小黑盒 / 完美世界竞技 / B站 / 小红书 / 抖音）",
)
async def list_radar_query_presets(
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return container.radar_service.list_query_presets()


@router.get(
    "/queries",
    response_model=list[RadarQueryResponse],
    summary="查看已配置的多平台关键词探测任务列表",
)
async def list_radar_queries(
    container: AppContainer = Depends(get_container),
) -> list[RadarQueryResponse]:
    return await container.radar_service.list_queries()


@router.post(
    "/queries",
    response_model=RadarQueryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="新增一个多平台关键词探测任务",
)
async def create_radar_query(
    body: RadarQueryCreateRequest,
    container: AppContainer = Depends(get_container),
) -> RadarQueryResponse:
    try:
        return await container.radar_service.create_query(body)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.patch(
    "/queries/{query_id}",
    response_model=RadarQueryResponse,
    summary="更新关键词探测任务（关键词、平台列表、探测频率、启停等）",
)
async def update_radar_query(
    query_id: str,
    body: RadarQueryUpdateRequest,
    container: AppContainer = Depends(get_container),
) -> RadarQueryResponse:
    try:
        updated = await container.radar_service.update_query(query_id, body)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="找不到该关键词探测任务",
        )
    return updated


@router.delete(
    "/queries/{query_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除关键词探测任务",
)
async def delete_radar_query(
    query_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.radar_service.delete_query(query_id)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="找不到该关键词探测任务",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/queries/probe-all",
    response_model=list[RadarQueryProbeResult],
    summary="立即探测全部已启用的关键词任务",
)
async def probe_all_radar_queries(
    force_all: bool = Query(default=True, description="是否忽略探测频率立即探测全部已启用任务"),
    container: AppContainer = Depends(get_container),
) -> list[RadarQueryProbeResult]:
    return await container.radar_service.probe_due_queries(force_all=force_all)


@router.post(
    "/queries/{query_id}/probe",
    response_model=RadarQueryProbeResult,
    summary="立即执行单个多平台关键词探测并自动去重入库",
)
async def probe_radar_query(
    query_id: str,
    container: AppContainer = Depends(get_container),
) -> RadarQueryProbeResult:
    try:
        return await container.radar_service.probe_query(query_id)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="找不到该关键词探测任务",
        ) from exc
