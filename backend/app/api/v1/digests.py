from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.conditional import ConditionalRoute
from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.schemas import DigestDetail, DigestListItem, GenerateDigestRequest

logger = logging.getLogger(__name__)

router = APIRouter(
    route_class=ConditionalRoute,
    prefix="/digests",
    tags=["3. 日报与周报（聚合复盘）"],
    dependencies=[Depends(require_access_token)],
)


@router.get("", response_model=list[DigestListItem], summary="查看历史日报 / 周报列表")
async def list_digests(
    digest_type: Literal["daily", "weekly"] | None = Query(
        default=None, alias="type", description="筛选类型：daily（日报）或 weekly（周报）"
    ),
    limit: int = Query(default=30, ge=1, le=100),
    container: AppContainer = Depends(get_container),
) -> list[DigestListItem]:
    return await container.digest_service.list_digests(digest_type=digest_type, limit=limit)


@router.get("/{digest_id}", response_model=DigestDetail, summary="查看某期日报 / 周报完整分块内容")
async def get_digest(
    digest_id: str,
    container: AppContainer = Depends(get_container),
) -> DigestDetail:
    detail = await container.digest_service.get_detail(digest_id)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该期总结")
    return detail


@router.post(
    "/generate",
    response_model=DigestDetail,
    summary="立即手动生成今日日报 / 本周周报",
    description="digest_type 填 daily 生成今天日报，填 weekly 基于本周单条摘要做跨平台主题聚类周报。",
)
async def generate_digest(
    body: GenerateDigestRequest,
    container: AppContainer = Depends(get_container),
) -> DigestDetail:
    try:
        detail = await container.digest_service.generate(
            digest_type=body.digest_type,
            period_key=body.period_key,
            force=body.force,
            skip_if_empty=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Generate digest failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="生成日报/周报失败，请检查大模型配置或稍后重试",
        ) from exc

    if not detail:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="暂无可汇总的情报条目")
    return detail


@router.get("/{digest_id}/export", summary="导出整期日报 / 周报为 Markdown")
async def export_digest(
    digest_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    detail = await container.digest_service.get_detail(digest_id)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该期总结")
    return Response(
        content=detail.markdown_cache or f"# {detail.title}\n\n{detail.overview}\n",
        media_type="text/markdown; charset=utf-8",
    )


@router.post("/{digest_id}/push-wecom", summary="将本期日报/周报摘要卡片推送到个人微信（企微应用）")
async def push_digest_wecom(
    digest_id: str,
    container: AppContainer = Depends(get_container),
) -> dict:
    detail = await container.digest_service.get_detail(digest_id)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该期总结")
    try:
        await container.digest_service.push_digest_to_wecom(detail)
        return {"ok": True, "message": "已推送到微信"}
    except Exception as exc:
        logger.warning("Push digest to WeCom failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"推送到微信失败：{exc}" if isinstance(exc, RuntimeError) else "推送到微信失败，请检查企微配置与网络",
        ) from exc
