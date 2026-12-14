from __future__ import annotations

import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse

from app.api.deps import AppContainer, get_container
from app.core.security import require_media_token

router = APIRouter(
    prefix="/media",
    tags=["6. 内部与回调（图片 / 企微 / 健康检查）"],
    dependencies=[Depends(require_media_token)],
)

# Only safe raster images and sandboxed audio streams may be rendered inline;
# all other files (HTML/SVG/XML/PDF/DOCX/JSON) are served as forced attachments to prevent same-origin stored XSS.
_INLINE_SAFE_MIME: dict[str, str] = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}


@router.get("/{rel_path:path}", summary="获取服务器保存的高清压缩截图、缩略图或文档附件")
async def serve_media(
    rel_path: str,
    container: AppContainer = Depends(get_container),
) -> FileResponse:
    if not rel_path or "\x00" in rel_path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该文件")
    try:
        media_root = container.settings.media_path.resolve()
        target = (media_root / rel_path).resolve()
        if not target.is_relative_to(media_root) or not target.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该文件")
    except HTTPException:
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该文件") from exc

    ext = target.suffix.lower()
    headers = {
        "Cache-Control": "private, max-age=604800, stale-while-revalidate=86400",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    if ext in _INLINE_SAFE_MIME:
        return FileResponse(
            path=target,
            media_type=_INLINE_SAFE_MIME[ext],
            headers=headers,
        )

    encoded_name = urllib.parse.quote(target.name)
    headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_name}"
    return FileResponse(
        path=target,
        media_type="application/octet-stream",
        headers=headers,
    )
