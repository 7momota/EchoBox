from __future__ import annotations

from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.api.conditional import ConditionalRoute
from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.study import CoachRequest, CoachResponse, ReviewRequest, StudyCard, StudyEntry, StudyPlan
from app.services.study_service import ReviewConflict


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(route_class=ConditionalRoute, prefix="/study", tags=["研读与复习"],
                   dependencies=[Depends(require_access_token), Depends(_no_store)])


@contextmanager
def _study_errors():
    try:
        yield
    except ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="请检查研读内容或对读来源") from exc


@router.get("/today", summary="今日研读计划与近七天进度")
async def plan(limit: int = Query(default=3, ge=1, le=6),
               c: AppContainer = Depends(get_container)) -> StudyPlan:
    with _study_errors():
        return await c.study_service.today(limit)


@router.get("/cards/{item_id}", summary="根据收藏生成对读材料和回忆问题")
async def card(item_id: str, peer_id: str | None = Query(default=None, min_length=1, max_length=128),
               c: AppContainer = Depends(get_container)) -> StudyCard:
    with _study_errors():
        return await c.study_service.card(item_id, peer_id)


@router.post("/coach", summary="主动请求模型核对复述，校验引用后返回")
async def coach(body: CoachRequest, c: AppContainer = Depends(get_container)) -> CoachResponse:
    with _study_errors():
        return await c.study_service.coach(body)


@router.post("/reviews", summary="提交研读，安排下次复习，可选关联待办")
async def record(body: ReviewRequest, c: AppContainer = Depends(get_container)) -> StudyEntry:
    with _study_errors():
        return await c.study_service.record(body)


@router.get("/history", summary="按标题、复述或行动搜索研读记录")
async def history(q: str = Query(default="", max_length=100),
                  anchor_id: str | None = Query(default=None, min_length=1, max_length=128),
                  before: int | None = Query(default=None, ge=1),
                  limit: int = Query(default=20, ge=1, le=50),
                  c: AppContainer = Depends(get_container)) -> list[StudyEntry]:
    return await c.study_service.history(q, before, limit, anchor_id)


@router.delete("/reviews/{attempt}", status_code=204, summary="撤销最近一次研读并保留手动待办")
async def undo(attempt: str, c: AppContainer = Depends(get_container)) -> Response:
    with _study_errors():
        await c.study_service.undo(attempt)
    return Response(status_code=204)
