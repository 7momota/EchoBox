from __future__ import annotations

import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.api.conditional import ConditionalRoute
from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.schemas import (
    ApplyCollectionSuggestionRequest,
    CollectionCreateRequest,
    CollectionResponse,
    CollectionSuggestion,
)

router = APIRouter(
    route_class=ConditionalRoute,
    prefix="/collections",
    tags=["2. 情报收件箱（查看/搜索/重试）"],
)


@router.get(
    "",
    response_model=list[CollectionResponse],
    dependencies=[Depends(require_access_token)],
    summary="查看全部专题合集",
)
async def list_collections(
    container: AppContainer = Depends(get_container),
) -> list[CollectionResponse]:
    return await container.collection_service.list_collections()


@router.post(
    "",
    response_model=CollectionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_access_token)],
    summary="创建专题合集",
)
async def create_collection(
    body: CollectionCreateRequest,
    container: AppContainer = Depends(get_container),
) -> CollectionResponse:
    try:
        return await container.collection_service.create_collection(body)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete(
    "/{collection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_access_token)],
    summary="删除专题合集（不会删除里面的情报条目）",
)
async def delete_collection(
    collection_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.collection_service.delete_collection(collection_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该专题")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{collection_id}/items/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_access_token)],
    summary="把情报加入专题合集",
)
async def add_item_to_collection(
    collection_id: str,
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    ok = await container.collection_service.add_item(collection_id, item_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="专题或情报不存在")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/{collection_id}/items/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_access_token)],
    summary="从专题合集移出情报",
)
async def remove_item_from_collection(
    collection_id: str,
    item_id: str,
    container: AppContainer = Depends(get_container),
) -> Response:
    await container.collection_service.remove_item(collection_id, item_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/suggest",
    response_model=list[CollectionSuggestion],
    dependencies=[Depends(require_access_token)],
    summary="零成本智能聚簇推荐专题合集（基于知识图谱实体与分类）",
)
async def suggest_smart_collections(
    container: AppContainer = Depends(get_container),
) -> list[CollectionSuggestion]:
    return await container.collection_service.suggest_smart_collections()


@router.post(
    "/apply-suggestion",
    response_model=CollectionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_access_token)],
    summary="一键采纳智能推荐专题并批量归档匹配条目",
)
async def apply_smart_collection(
    body: ApplyCollectionSuggestionRequest,
    container: AppContainer = Depends(get_container),
) -> CollectionResponse:
    return await container.collection_service.apply_smart_collection(body)


@router.get(
    "/export/all",
    dependencies=[Depends(require_access_token)],
    summary="打包导出全部情报为 Markdown ZIP（适合导入 Obsidian / Notion）",
)
async def export_all_zip(
    container: AppContainer = Depends(get_container),
) -> FileResponse:
    res = await container.collection_service.export_zip_to_file(collection_id=None)
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="暂无可导出的情报")
    filename, tmp_path = res
    encoded = urllib.parse.quote(filename)
    return FileResponse(
        path=tmp_path,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(tmp_path.unlink, missing_ok=True),
    )


@router.get(
    "/{collection_id}/export",
    dependencies=[Depends(require_access_token)],
    summary="打包导出专题合集为 Markdown ZIP",
)
async def export_collection_zip(
    collection_id: str,
    container: AppContainer = Depends(get_container),
) -> FileResponse:
    res = await container.collection_service.export_zip_to_file(collection_id=collection_id)
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该专题")
    filename, tmp_path = res
    encoded = urllib.parse.quote(filename)
    return FileResponse(
        path=tmp_path,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(tmp_path.unlink, missing_ok=True),
    )
