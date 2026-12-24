from __future__ import annotations

import logging
import urllib.parse
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from app.api.conditional import ConditionalRoute
from app.api.v1.app_ota import get_latest_apk_code
from app.core.events import SubscriberLimitError
from app.api.deps import AppContainer, get_container
from app.core.devices import device_active
from app.core.security import require_access_token, require_media_token
from app.models.schemas import (
    AutoRuleCreateRequest,
    AutoRuleResponse,
    AutoRuleUpdateRequest,
    DossierDetail,
    DossierGenerateRequest,
    DossierListItem,
    KnowledgeGraphResponse,
    TelemetryAnalyticsResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(route_class=ConditionalRoute, tags=["7. 情报星图、决策研报与自动化规则"])


@router.get(
    "/intelligence/graph",
    response_model=KnowledgeGraphResponse,
    dependencies=[Depends(require_access_token)],
    summary="获取情报知识图谱与实体关联星图",
)
async def get_knowledge_graph(
    max_items: int = Query(default=80, ge=5, le=150),
    min_entity_degree: int = Query(default=1, ge=1, le=10),
    source_type: str | None = Query(default=None),
    collection_id: str | None = Query(default=None),
    include_quarantined: bool = Query(default=False),
    container: AppContainer = Depends(get_container),
) -> KnowledgeGraphResponse:
    return await container.intelligence_service.get_knowledge_graph(
        max_items=max_items,
        min_entity_degree=min_entity_degree,
        source_type=source_type,
        collection_id=collection_id,
        include_quarantined=include_quarantined,
    )


@router.get(
    "/intelligence/graph/neighbors",
    dependencies=[Depends(require_access_token)],
    summary="按实体/概念查询知识图谱 1-hop 邻域关联",
)
async def get_graph_neighbors(
    q: str = Query(..., min_length=1, max_length=120),
    limit: int = Query(default=12, ge=1, le=30),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.intelligence_service.get_entity_neighbors(query=q, limit=limit)


@router.get(
    "/intelligence/analytics",
    response_model=TelemetryAnalyticsResponse,
    dependencies=[Depends(require_access_token)],
    summary="获取情报遥测仪表盘（平台信噪比排行 / 30 天热力图 / 实体热榜）",
)
async def get_telemetry_analytics(
    container: AppContainer = Depends(get_container),
) -> TelemetryAnalyticsResponse:
    return await container.intelligence_service.get_telemetry_analytics()


@router.get(
    "/intelligence/dossiers",
    response_model=list[DossierListItem],
    dependencies=[Depends(require_access_token)],
    summary="查看已生成的跨源决策研报列表",
)
async def list_dossiers(
    limit: int = Query(default=30, ge=1, le=100),
    container: AppContainer = Depends(get_container),
) -> list[DossierListItem]:
    return await container.intelligence_service.list_dossiers(limit=limit)


@router.post(
    "/intelligence/dossiers/generate",
    response_model=DossierDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_access_token)],
    summary="一键生成跨源决策研报与观点冲突雷达（支持模式与自定义评判维度）",
)
async def generate_dossier(
    body: DossierGenerateRequest,
    container: AppContainer = Depends(get_container),
) -> DossierDetail:
    try:
        return await container.intelligence_service.generate_dossier(body)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Generate decision dossier failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="生成决策研报失败，请检查大模型配置或稍后重试",
        ) from exc


@router.get(
    "/intelligence/dossiers/{dossier_id}",
    response_model=DossierDetail,
    dependencies=[Depends(require_access_token)],
    summary="查看单份决策研报详情",
)
async def get_dossier(
    dossier_id: str,
    container: AppContainer = Depends(get_container),
) -> DossierDetail:
    detail = await container.intelligence_service.get_dossier(dossier_id)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该决策研报")
    return detail


@router.delete(
    "/intelligence/dossiers/{dossier_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_access_token)],
    summary="删除决策研报",
)
async def delete_dossier(
    dossier_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.intelligence_service.delete_dossier(dossier_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该决策研报")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/intelligence/dossiers/{dossier_id}/export",
    dependencies=[Depends(require_access_token)],
    summary="导出出版级独立 HTML 或 Markdown 决策研报",
)
async def export_dossier(
    dossier_id: str,
    fmt: Literal["html", "md"] = Query(default="html", alias="format"),
    container: AppContainer = Depends(get_container),
) -> Response:
    detail = await container.intelligence_service.get_dossier(dossier_id)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该决策研报")
    safe_stem = "".join(ch if ch.isalnum() or ch in "-_ " else "_" for ch in detail.title).strip()[:48] or "dossier"
    if fmt == "md":
        fname = urllib.parse.quote(f"{safe_stem}.md")
        return Response(
            content=detail.markdown_cache or f"# {detail.title}\n",
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}", "Cache-Control": "no-store"},
        )
    from app.services.intelligence_service import render_dossier_html

    html_str = render_dossier_html(detail)
    fname = urllib.parse.quote(f"{safe_stem}.html")
    return Response(
        content=html_str,
        media_type="text/html; charset=utf-8",
        headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                            "base-uri 'none'; form-action 'none'; sandbox",
                 "X-Content-Type-Options": "nosniff",
                 "Content-Disposition": f"attachment; filename*=UTF-8''{fname}", "Cache-Control": "no-store"},
    )


@router.get(
    "/intelligence/rules",
    response_model=list[AutoRuleResponse],
    dependencies=[Depends(require_access_token)],
    summary="查看智能自动路由规则列表",
)
async def list_rules(
    container: AppContainer = Depends(get_container),
) -> list[AutoRuleResponse]:
    return await container.intelligence_service.list_rules()


@router.post(
    "/intelligence/rules",
    response_model=AutoRuleResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_access_token)],
    summary="创建智能自动路由规则（自动归类/加标/标星/归档/高优企微推送）",
)
async def create_rule(
    body: AutoRuleCreateRequest,
    container: AppContainer = Depends(get_container),
) -> AutoRuleResponse:
    return await container.intelligence_service.create_rule(body)


@router.patch(
    "/intelligence/rules/{rule_id}",
    response_model=AutoRuleResponse,
    dependencies=[Depends(require_access_token)],
    summary="修改或启停自动路由规则",
)
async def update_rule(
    rule_id: str,
    body: AutoRuleUpdateRequest,
    container: AppContainer = Depends(get_container),
) -> AutoRuleResponse:
    updated = await container.intelligence_service.update_rule(rule_id, body)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该自动规则")
    return updated


@router.delete(
    "/intelligence/rules/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_access_token)],
    summary="删除自动路由规则",
)
async def delete_rule(
    rule_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.intelligence_service.delete_rule(rule_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该自动规则")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class _EventStream(StreamingResponse):
    """Release the reservation even if the client disconnects before the first frame."""

    def __init__(self, frames, subscription, **kwargs):
        super().__init__(frames, **kwargs)
        self.subscription = subscription

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.subscription.aclose()


@router.get(
    "/events/stream",
    dependencies=[Depends(require_media_token)],
    summary="实时 SSE 事件流（推送解析阶段进度、新入库、研报与雷达通知）",
)
async def stream_events(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> StreamingResponse:
    # Reserve before sending headers, without an await between check and add.
    last_event_id = request.headers.get("last-event-id") if "headers" in request.scope else None
    events = container.event_bus.subscribe(
        latest_apk_code=get_latest_apk_code(container.settings.releases_path),
        last_event_id=last_event_id,
    )
    try:
        hello = await anext(events)
    except SubscriberLimitError as exc:
        raise HTTPException(429, "实时连接已达上限") from exc

    async def authorized_events():
        device_id = getattr(request.state, "device_id", None)
        if device_id and not await device_active(request, device_id):
            return
        yield hello
        async for frame in events:
            if device_id and not await device_active(request, device_id):
                break
            yield frame

    return _EventStream(
        authorized_events(), events,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
