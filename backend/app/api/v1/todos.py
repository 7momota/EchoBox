from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.conditional import ConditionalRoute
from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.schemas import ReplacedTodo, TodoCreateRequest, TodoResponse, TodoUpdateRequest

router = APIRouter(
    route_class=ConditionalRoute,
    prefix="/todos",
    tags=["4. 待办清单（AI 提取与溯源）"],
    dependencies=[Depends(require_access_token)],
)


@router.get("", response_model=list[TodoResponse], summary="查看待办列表（附来源卡片标题）")
async def list_todos(
    completed: str = Query(default="all", pattern="^(all|true|false)$", description="筛选：false=未完成 / true=已完成 / all=全部"),
    container: AppContainer = Depends(get_container),
) -> list[TodoResponse]:
    return await container.todo_service.list_todos(completed=completed)


@router.post("", response_model=TodoResponse, status_code=status.HTTP_201_CREATED, summary="手动新增一条待办")
async def create_todo(
    body: TodoCreateRequest,
    container: AppContainer = Depends(get_container),
) -> TodoResponse:
    try:
        return await container.todo_service.create_todo(body)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/replacements", response_model=list[ReplacedTodo], summary="查看重算前的 AI 待办")
async def replacements(container: AppContainer = Depends(get_container)) -> list[ReplacedTodo]:
    return await container.todo_service.replacements()


@router.post("/replacements/{todo_id}/restore", summary="找回待办并标为手动保留")
async def restore(todo_id: str, container: AppContainer = Depends(get_container)) -> dict[str, str]:
    try:
        saved = await container.todo_service.restore(todo_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not saved:
        raise HTTPException(status_code=404, detail="这条记录已不可用，请刷新后核对")
    return {"id": saved}


@router.delete("/replacements/{todo_id}", status_code=204, summary="移除找回记录")
async def discard(todo_id: str, container: AppContainer = Depends(get_container)) -> Response:
    await container.todo_service.discard(todo_id)
    return Response(status_code=204)


@router.patch("/{todo_id}", response_model=TodoResponse, summary="勾选完成或修改待办")
async def update_todo(
    todo_id: str,
    body: TodoUpdateRequest,
    container: AppContainer = Depends(get_container),
) -> TodoResponse:
    try:
        updated = await container.todo_service.update_todo(todo_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该待办")
    return updated


@router.delete("/{todo_id}", status_code=status.HTTP_204_NO_CONTENT, summary="删除待办")
async def delete_todo(
    todo_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.todo_service.delete_todo(todo_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该待办")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
