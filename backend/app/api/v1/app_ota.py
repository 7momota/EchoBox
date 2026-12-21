from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse

from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token, require_owner
from app.models.domain import utc_now_iso
from app.models.schemas import AppVersionResponse, PollEventsResponse

router = APIRouter(tags=["6. 内部与回调（图片 / 企微 / OTA / 通知）"])

MAX_APK_UPLOAD_BYTES = 120 * 1024 * 1024  # 120 MB
_MAX_APK_STEM_LENGTH = 120
_SAFE_APK_NAME_RE = re.compile(rf"^[A-Za-z0-9._-]{{1,{_MAX_APK_STEM_LENGTH}}}\.apk$", re.IGNORECASE | re.ASCII)
_PUBLISH_LOCK = Lock()


@lru_cache(maxsize=8)
def _cached_apk_code(path: Path, _mtime_ns: int, _inode: int) -> int:
    data = json.loads(path.read_bytes())
    code = data.get("version_code") if isinstance(data, dict) else None
    return code if type(code) is int and code > 0 else 0


def get_latest_apk_code(releases_dir: Path) -> int:
    """Expose only the code. Atomic releases can replace the file within one clock tick."""
    path = releases_dir / "latest.json"
    try:
        stamp = path.stat()
        return _cached_apk_code(path, stamp.st_mtime_ns, stamp.st_ino)
    except (OSError, ValueError, RecursionError):
        return 0


def _read_latest_meta_sync(releases_dir: Path) -> dict[str, Any] | None:
    meta_file = releases_dir / "latest.json"
    if not meta_file.is_file():
        return None
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def watch_app_releases(container: AppContainer) -> None:
    """Also notify open streams when the deployment script atomically replaces latest.json."""
    bus = container.event_bus
    releases = container.settings.releases_path
    while True:
        await asyncio.sleep(2)
        if not bus.subscriber_count:
            continue
        code = get_latest_apk_code(releases)
        if code and code != bus.latest_apk_code:
            meta = await asyncio.to_thread(_read_latest_meta_sync, releases)
            if meta and meta.get("version_code") == code and code == get_latest_apk_code(releases):
                name = meta.get("version_name")
                bus.notify_app_update(code, name[:40] if isinstance(name, str) else "")


def _finalize_release_sync(
    releases_dir: Path,
    tmp_apk: Path,
    clean_name: str,
    sha256: str,
    size_bytes: int,
    version_code: int,
    version_name: str,
    changelog: str,
    force_update: bool,
    monotonic: bool = False,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "version_code": int(version_code),
        "version_name": version_name.strip(),
        "apk_filename": clean_name,
        "sha256": sha256,
        "size_bytes": int(size_bytes),
        "changelog": changelog.strip(),
        "force_update": bool(force_update),
        "published_at": utc_now_iso(),
    }
    with _PUBLISH_LOCK:
        if monotonic:
            old = _read_latest_meta_sync(releases_dir)
            if old and int(old.get("version_code") or 0) >= int(version_code):
                raise HTTPException(status_code=409, detail="发布版本必须高于已上线版本")
        apk_path = releases_dir / clean_name
        stem = apk_path.stem
        revision = 2
        # Keep published files stable for downloads already in progress.
        while apk_path.exists():
            suffix = f"-{revision}"
            apk_path = releases_dir / f"{stem[:_MAX_APK_STEM_LENGTH - len(suffix)]}{suffix}.apk"
            revision += 1
        meta["apk_filename"] = apk_path.name
        meta_file = releases_dir / "latest.json"
        tmp_meta = meta_file.with_name("latest.json.tmp")
        try:
            tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_apk, apk_path)
            try:
                os.replace(tmp_meta, meta_file)
            except OSError:
                apk_path.unlink(missing_ok=True)
                raise
        finally:
            tmp_meta.unlink(missing_ok=True)
    return meta


@router.get(
    "/app/version",
    response_model=AppVersionResponse,
    dependencies=[Depends(require_access_token)],
    summary="自托管 Android App 检查更新（OTA）",
)
async def get_app_version(
    request: Request,
    current_version_code: int = Query(default=0, ge=0, description="客户端当前 versionCode"),
    container: AppContainer = Depends(get_container),
) -> AppVersionResponse:
    releases_dir = container.settings.releases_path
    meta = await asyncio.to_thread(_read_latest_meta_sync, releases_dir)
    if not meta or not meta.get("apk_filename"):
        return AppVersionResponse(has_release=False, has_update=False)

    filename = str(meta["apk_filename"])
    apk_file = (releases_dir / filename).resolve()
    if not apk_file.is_relative_to(releases_dir.resolve()) or not apk_file.is_file():
        return AppVersionResponse(has_release=False, has_update=False)

    ver_code = int(meta.get("version_code") or 0)
    download_url = (
        f"/api/v1/app/apk/{filename}" if _SAFE_APK_NAME_RE.fullmatch(filename) else "/api/v1/app/apk/latest"
    )
    # A legacy Android install may still check over HTTP. Send supported clients
    # straight to TLS for the binary, without a cross-scheme redirect losing auth.
    origin = container.settings.echobox_legacy_ota_origin.rstrip("/")
    if (request.headers.get("x-echobox-legacy") == "1" and current_version_code in (5, 6)
            and re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", origin)):
        download_url = origin + download_url
    return AppVersionResponse(
        has_release=True,
        has_update=ver_code > current_version_code,
        version_code=ver_code,
        version_name=str(meta.get("version_name") or ""),
        apk_filename=filename,
        download_url=download_url,
        sha256=str(meta.get("sha256") or ""),
        size_bytes=int(meta.get("size_bytes") or apk_file.stat().st_size),
        changelog=str(meta.get("changelog") or ""),
        force_update=bool(meta.get("force_update", False)),
        published_at=str(meta.get("published_at") or ""),
    )


@router.post(
    "/app/release",
    response_model=AppVersionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_owner)],
    summary="上传并发布新版 Android APK（用于自托管 OTA 更新）",
)
async def publish_app_release(
    request: Request,
    file: UploadFile = File(..., description="新版 .apk 安装包"),
    version_code: int = Form(..., ge=1, description="递增整数版本号，例如 2"),
    version_name: str = Form(..., min_length=1, max_length=40, description="展示版本号，例如 3.0.1"),
    changelog: str = Form(default="", max_length=2000, description="更新日志"),
    force_update: bool = Form(default=False, description="是否强提醒更新"),
    container: AppContainer = Depends(get_container),
) -> AppVersionResponse:
    releases_dir = container.settings.releases_path
    if container.settings.echobox_edge and (
        not request.client or request.client.host not in ("127.0.0.1", "::1")
        or request.headers.get("x-forwarded-proto") or request.headers.get("x-forwarded-for")
    ):
        raise HTTPException(status_code=403, detail="仅允许在服务器容器内发布安装包")
    releases_dir.mkdir(parents=True, exist_ok=True)
    raw_name = file.filename or f"echobox-v{version_name}.apk"
    clean_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(raw_name).name)
    if not clean_name.lower().endswith(".apk"):
        clean_name = f"echobox-v{re.sub(r'[^A-Za-z0-9._-]', '_', version_name)}.apk"

    stem = clean_name[:-4].strip(".") or "echobox"
    clean_name = f"{stem[:_MAX_APK_STEM_LENGTH]}.apk"

    tmp_apk: Path | None = None
    hasher = hashlib.sha256()
    total_bytes = 0
    header_checked = False
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=releases_dir, suffix=".uploading.tmp", delete=False
        ) as out_f:
            tmp_apk = Path(out_f.name)
            while True:
                chunk = await file.read(256 * 1024)
                if not chunk:
                    break
                if not header_checked:
                    header_checked = True
                    if not chunk.startswith(b"PK\x03\x04"):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="上传的文件不是有效的 APK 安装包",
                        )
                total_bytes += len(chunk)
                if total_bytes > MAX_APK_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="APK 文件不能超过 120 MB",
                    )
                hasher.update(chunk)
                await asyncio.to_thread(out_f.write, chunk)
        if total_bytes == 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="APK 文件为空")
        meta = await asyncio.to_thread(
            _finalize_release_sync,
            releases_dir,
            tmp_apk,
            clean_name,
            hasher.hexdigest(),
            total_bytes,
            version_code,
            version_name,
            changelog,
            force_update,
            container.settings.echobox_edge,
        )
    finally:
        if tmp_apk is not None:
            tmp_apk.unlink(missing_ok=True)
    container.event_bus.notify_app_update(meta["version_code"], meta["version_name"])
    return AppVersionResponse(
        has_release=True,
        has_update=True,
        version_code=meta["version_code"],
        version_name=meta["version_name"],
        apk_filename=meta["apk_filename"],
        download_url=f"/api/v1/app/apk/{meta['apk_filename']}",
        sha256=meta["sha256"],
        size_bytes=meta["size_bytes"],
        changelog=meta["changelog"],
        force_update=meta["force_update"],
        published_at=meta["published_at"],
    )


@router.get(
    "/app/apk/latest",
    dependencies=[Depends(require_access_token)],
    summary="下载最新发布的 Android APK",
)
async def download_latest_apk(
    container: AppContainer = Depends(get_container),
) -> FileResponse:
    releases_dir = container.settings.releases_path.resolve()
    meta = await asyncio.to_thread(_read_latest_meta_sync, releases_dir)
    if not meta or not meta.get("apk_filename"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="当前尚未发布任何 APK")
    target = (releases_dir / str(meta["apk_filename"])).resolve()
    if not target.is_relative_to(releases_dir) or not target.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到最新 APK 文件")
    return FileResponse(
        path=target,
        filename=target.name,
        media_type="application/vnd.android.package-archive",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/app/apk/{filename}",
    dependencies=[Depends(require_access_token)],
    summary="按文件名下载已发布的 Android APK",
)
async def download_named_apk(
    filename: str,
    container: AppContainer = Depends(get_container),
) -> FileResponse:
    if not _SAFE_APK_NAME_RE.fullmatch(filename):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="无效的 APK 文件名")
    releases_dir = container.settings.releases_path.resolve()
    target = (releases_dir / filename).resolve()
    if not target.is_relative_to(releases_dir) or not target.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="找不到该 APK 文件")
    return FileResponse(
        path=target,
        filename=target.name,
        media_type="application/vnd.android.package-archive",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/events/poll",
    response_model=PollEventsResponse,
    dependencies=[Depends(require_access_token)],
    summary="Android 后台通知与桌面小组件轻量轮询接口",
)
async def poll_events(
    since: str | None = Query(default=None, description="上次轮询返回的 server_time（ISO UTC）"),
    container: AppContainer = Depends(get_container),
) -> PollEventsResponse:
    return await container.item_service.poll_events(since_iso=since)
