from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse

from app.api.conditional import ConditionalRoute
from app.api.deps import AppContainer, get_container
from app.core.devices import issue_device, rate_limit
from app.core.http_client import get_http_pool_stats
from app.core.security import (
    MEDIA_SESSION_COOKIE,
    MEDIA_SESSION_TTL,
    make_media_session_value,
    require_access_token,
    require_owner,
)
from app.models.schemas import (
    CookieSettingsUpdate,
    DigestScheduleUpdate,
    LlmSettingsUpdate,
    PromptSettingsUpdate,
    PromptStudioConfig,
    PromptStudioPreviewRequest,
    PromptStudioPreviewResponse,
    PromptStudioResetRequest,
    PromptStudioUpdateRequest,
    TestConnectionRequest,
    TestConnectionResponse,
)
from app.services import prompt_builder
from app.services.prompt_defaults import LENS_LABELS, STUDIO_PRESETS, STUDIO_SCENARIO_LABELS

logger = logging.getLogger(__name__)

router = APIRouter(
    route_class=ConditionalRoute,
    prefix="/settings",
    tags=["5. 系统设置（API Key / Cookie / 提示词）"],
)


def _is_https_request(request: Request, settings) -> bool:
    return (settings.echobox_edge or request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https")


@router.post(
    "/session",
    dependencies=[Depends(require_access_token)],
    summary="签发 HttpOnly 媒体会话 Cookie（避免图片 URL 暴露 ACCESS_TOKEN）",
)
async def create_media_session(
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    val = make_media_session_value(container.settings, getattr(request.state, "device_id", None))
    response.set_cookie(
        key=MEDIA_SESSION_COOKIE,
        value=val,
        httponly=True,
        samesite="strict",
        secure=_is_https_request(request, container.settings),
        path="/api/v1/",
        max_age=MEDIA_SESSION_TTL,
    )
    return {"ok": True}


@router.post("/logout", summary="清除 HttpOnly 媒体会话 Cookie")
async def clear_media_session(request: Request, response: Response,
                              container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    response.delete_cookie(key=MEDIA_SESSION_COOKIE, path="/api/v1/", httponly=True, samesite="strict",
                           secure=_is_https_request(request, container.settings))
    return {"ok": True}


@router.get("", dependencies=[Depends(require_access_token)], summary="查看当前全部配置（敏感密钥已脱敏）")
async def get_settings_snapshot(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    snapshot = await container.settings_service.get_masked_settings()
    snapshot["is_owner"] = not getattr(request.state, "device_id", None)
    snapshot["connectors"] = container.connectors.all_status()
    snapshot["kf_gate"] = await container.settings_service.kf_gate.status()
    snapshot["supported_parsers"] = container.parser_registry.list_supported_types()
    return snapshot


class KfGateEdit(BaseModel):
    action: Literal["issue", "cancel", "confirm", "remove"]
    member: str = Field(default="", max_length=12)


@router.get("/kf-gate", dependencies=[Depends(require_access_token)], summary="查看客服收件保护")
async def get_kf_gate(container: AppContainer = Depends(get_container)):
    return await container.settings_service.kf_gate.status()


@router.post("/kf-gate", dependencies=[Depends(require_owner)], summary="管理微信客服可信发送人")
async def change_kf_gate(body: KfGateEdit, container: AppContainer = Depends(get_container)):
    try:
        return await container.settings_service.kf_gate.edit(body.action, body.member)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class DevicePairAction(BaseModel):
    action: Literal["issue", "cancel", "status"]


class DevicePairClaim(BaseModel):
    label: str = Field(default="", max_length=48)
    code: str = Field(min_length=4, max_length=24)


@router.post("/pair", dependencies=[Depends(require_owner)], summary="生成或撤销一次性新设备配对码（3 分钟有效）")
async def manage_device_pair(
    body: DevicePairAction, container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    gate = container.settings_service.pair_gate
    if body.action == "issue":
        return gate.issue()
    if body.action == "cancel":
        return gate.cancel()
    return gate.status()


@router.post("/pair/claim", summary="使用一次性配对码换取本机访问密钥（单次有效，防爆破）")
async def claim_device_pair(
    request: Request, body: DevicePairClaim, container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    rate_limit(request, "pair", request.client.host if request.client else "", 12)
    if not container.settings_service.pair_gate.claim(body.code):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="配对码无效、已过期或已失效，请在已登录设备（手机/网页）设置中重新生成",
        )
    device = await issue_device(container.db, container.settings, body.label)
    return {"ok": True, **device}


@router.get("/devices", dependencies=[Depends(require_owner)], summary="查看配对设备")
async def list_devices(container: AppContainer = Depends(get_container)) -> list[dict[str, Any]]:
    async with container.db.connect() as conn:
        rows = await (await conn.execute(
            "SELECT id, label, created_at, last_seen FROM paired_devices ORDER BY last_seen DESC, id"
        )).fetchall()
        return [dict(row) for row in rows]


@router.delete("/devices/{device_id}", dependencies=[Depends(require_owner)], summary="撤销指定设备及其媒体会话")
async def revoke_device(device_id: str, container: AppContainer = Depends(get_container)) -> dict[str, bool]:
    async with container.db.connect() as conn:
        await conn.execute("DELETE FROM paired_devices WHERE id=?", (device_id,))
        await conn.commit()
    return {"ok": True}


@router.put("/llm", dependencies=[Depends(require_owner)], summary="配置或更换大模型 API Key 与模型名")
async def update_llm_settings(
    body: LlmSettingsUpdate,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.settings_service.update_llm(body)
    except ValueError as exc:
        raise HTTPException(422, "模型服务地址无效") from exc


@router.put("/cookies", dependencies=[Depends(require_owner)], summary="热更新 B站 / 小黑盒 / 抖音 / 小红书 / 知乎 Cookie")
async def update_cookie_settings(
    body: CookieSettingsUpdate,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.settings_service.update_cookies(body)


@router.put("/prompts", dependencies=[Depends(require_access_token)], summary="自定义各来源的 AI 总结提示词（Prompt）")
async def update_prompt_settings(
    body: PromptSettingsUpdate,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.settings_service.update_prompts(body)


@router.get("/prompt-studio", dependencies=[Depends(require_access_token)])
async def get_prompt_studio(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return {
        "config": await container.settings_service.get_prompt_studio(),
        "presets": STUDIO_PRESETS,
        "lenses": LENS_LABELS,
        "scenarios": STUDIO_SCENARIO_LABELS,
    }


@router.put("/prompt-studio", dependencies=[Depends(require_access_token)])
async def update_prompt_studio(
    body: PromptStudioUpdateRequest, container: AppContainer = Depends(get_container),
) -> PromptStudioConfig:
    try:
        return await container.settings_service.update_prompt_studio(body)
    except ValueError as exc:
        raise HTTPException(422, "无效的提示词设置") from exc


@router.post("/prompt-studio/reset", dependencies=[Depends(require_access_token)])
async def reset_prompt_studio(
    body: PromptStudioResetRequest | None = None, container: AppContainer = Depends(get_container),
) -> PromptStudioConfig:
    try:
        return await container.settings_service.reset_prompt_studio(body.scenario if body else None)
    except ValueError as exc:
        raise HTTPException(422, "无效的提示词场景") from exc


@router.post("/prompt-studio/preview", dependencies=[Depends(require_access_token)])
async def preview_prompt_studio(body: PromptStudioPreviewRequest) -> PromptStudioPreviewResponse:
    if body.scenario not in STUDIO_SCENARIO_LABELS:
        raise HTTPException(422, "未知的提示词场景")
    sample = prompt_builder.render_studio_preview_sample(body.scenario, body.tuning, body.user_profile)
    return PromptStudioPreviewResponse.model_validate(sample)


@router.put("/digest_schedule", dependencies=[Depends(require_access_token)], summary="修改日报/周报自动定时时间")
async def update_digest_schedule(
    body: DigestScheduleUpdate,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    updated = await container.settings_service.update_digest_schedule(body)
    await container.digest_service.reschedule()
    return updated


@router.post("/test", response_model=TestConnectionResponse,
             dependencies=[Depends(require_access_token)], summary="一键测试大模型 / ASR 连通性或 B站 / 小黑盒等平台登录态")
async def test_settings_connection(
    body: TestConnectionRequest,
    container: AppContainer = Depends(get_container),
) -> TestConnectionResponse:
    return await container.settings_service.test_connection(body.target)


@router.post("/wecom-kf/sync", dependencies=[Depends(require_access_token)],
             summary="手动触发一次微信客服消息增量拉取（测试/补拉用）")
async def trigger_wecom_kf_sync(
    open_kfid: str = "",
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    if not container.connectors.wecom_kf.is_enabled():
        return {"ok": False, "message": "尚未启用微信客服配置"}
    try:
        stats = await container.connectors.wecom_kf.sync_messages(
            settings_service=container.settings_service,
            item_service=container.item_service,
            open_kfid=open_kfid,
        )
        return {"ok": True, **stats}
    except Exception as exc:
        logger.warning("Manual WeCom KF sync failed: %s", exc)
        return {"ok": False, "message": str(exc) if isinstance(exc, RuntimeError) else "拉取微信客服消息失败，请稍后重试"}


@router.get("/usage", dependencies=[Depends(require_access_token)], summary="查看今日/本月/累计 Token 消耗与预估花费")
async def get_token_usage(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.usage_service.get_summary()


@router.get("/backups", dependencies=[Depends(require_access_token)], summary="查看数据库自动/手动备份列表")
async def list_backups(
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await asyncio.to_thread(container.backup_service.list_backups)


@router.post("/optimize-db", dependencies=[Depends(require_owner)],
             summary="一键执行 SQLite PRAGMA optimize + WAL 检查点压缩并返回实时引擎诊断")
async def optimize_database(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    db_stats = await container.db.optimize_db()
    return {
        "ok": True,
        "db": db_stats,
        "http_pool": get_http_pool_stats(),
        "worker": {
            "concurrency": container.queue_worker.concurrency,
            "active": container.queue_worker.active_count,
            "pending": container.queue_worker.pending_count,
        },
        "sse_clients": container.event_bus.subscriber_count,
    }


@router.post("/backup", dependencies=[Depends(require_owner)], summary="立即创建一份 SQLite 热备份")
async def create_backup(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.backup_service.create_backup(keep_last=7)


@router.get("/backups/{filename}", dependencies=[Depends(require_owner)], summary="下载指定 SQLite 备份文件")
async def download_backup(
    filename: str,
    container: AppContainer = Depends(get_container),
) -> FileResponse:
    target = container.backup_service.resolve_backup_path(filename)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该备份文件")
    return FileResponse(
        path=target,
        filename=target.name,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/wecom/test-push", dependencies=[Depends(require_access_token)], summary="发送一条测试卡片到个人微信验证日报推送")
async def test_wecom_push(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    if not container.connectors.wecom.is_enabled():
        return {"ok": False, "message": "尚未配置企业微信自建应用"}
    try:
        schedule = await container.settings_service.get_digest_schedule()
        url = container.settings.card_link(schedule.get("wecom_push_url"))
        await container.connectors.wecom.send_textcard(
            title="EchoBox 微信日报推送测试成功",
            description="<div class=\"normal\">每晚定时日报和待办提醒已就绪，点击可直接打开你的私人 AI 情报箱。</div>",
            url=url,
            btntxt="打开箱子",
        )
        return {"ok": True, "message": "测试卡片已发送到你的微信！"}
    except Exception as exc:
        logger.warning("WeCom test push failed: %s", exc)
        return {"ok": False, "message": str(exc) if isinstance(exc, RuntimeError) else "发送测试卡片失败，请检查企微配置"}
