from __future__ import annotations

from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.api.conditional import ConditionalRoute
from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.inquiry import Challenge, CreateInquiry, MarkSource, PauseInquiry, SaveJudgment
from app.models.study import ItemId, ReviewId
from app.services.inquiry_service import InquiryConflict

router = APIRouter(route_class=ConditionalRoute, prefix="/inquiries", tags=["长期问题与证据"], dependencies=[Depends(require_access_token)])


@contextmanager
def _errors():
    try:
        yield
    except InquiryConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("", summary="问题、近期新线索与到期回访")
async def overview(c: AppContainer = Depends(get_container)):
    return await c.inquiries.overview()


@router.post("", status_code=201, summary="新增长期跟踪的问题")
async def create(body: CreateInquiry, c: AppContainer = Depends(get_container)):
    with _errors():
        return await c.inquiries.create(body)


@router.get("/{key}", summary="按问题查看依据、缺口和判断变化")
async def board(key: ReviewId, c: AppContainer = Depends(get_container)):
    with _errors():
        return await c.inquiries.board(key)


@router.put("/{key}/sources/{item_id}", summary="标记依据方向，或移除、忽略、恢复一条线索")
async def mark(key: ReviewId, item_id: ItemId, body: MarkSource, c: AppContainer = Depends(get_container)):
    with _errors():
        return await c.inquiries.mark(key, item_id, body)


@router.patch("/{key}", status_code=204, summary="暂停或恢复跟踪")
async def pause(key: ReviewId, body: PauseInquiry, c: AppContainer = Depends(get_container)) -> Response:
    with _errors():
        await c.inquiries.pause(key, body)
    return Response(status_code=204)


@router.delete("/{key}", status_code=204, summary="删除已暂停的问题与判断，保留收藏和待办")
async def delete(key: ReviewId, revision: int = Query(ge=1), c: AppContainer = Depends(get_container)) -> Response:
    with _errors():
        await c.inquiries.delete(key, revision)
    return Response(status_code=204)


@router.post("/{key}/challenge", summary="仅将问题与主动选择的摘录交给模型反向追问")
async def challenge(key: ReviewId, body: Challenge, c: AppContainer = Depends(get_container)):
    with _errors():
        return await c.inquiries.challenge(key, body)


@router.post("/{key}/judgments", status_code=201, summary="记录判断、推翻条件和可选手动待办")
async def save(key: ReviewId, body: SaveJudgment, c: AppContainer = Depends(get_container)):
    with _errors():
        return await c.inquiries.save(key, body)


@router.get("/{key}/judgments", summary="翻阅判断时间线")
async def history(key: ReviewId, before: int | None = Query(default=None, ge=1),
                  c: AppContainer = Depends(get_container)):
    with _errors():
        return await c.inquiries.history_page(key, before)
