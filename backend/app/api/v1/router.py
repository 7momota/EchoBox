from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import app_ota, collections, digests, ingest, inquiry, intelligence, items, kb, media, radar, settings, study, todos

v1_router = APIRouter(prefix="/api/v1")
v1_router.include_router(ingest.router)
v1_router.include_router(items.router)
v1_router.include_router(kb.router)
v1_router.include_router(collections.router)
v1_router.include_router(digests.router)
v1_router.include_router(todos.router)
v1_router.include_router(settings.router)
v1_router.include_router(media.router)
v1_router.include_router(app_ota.router)
v1_router.include_router(intelligence.router)
v1_router.include_router(radar.router)
v1_router.include_router(study.router)
v1_router.include_router(inquiry.router)
