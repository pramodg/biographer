"""Version 1 API router assembly + live /api/v1/health endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app import __version__
from app.api.v1 import audio, book, memory, profiles, provenance, sessions, settings
from app.db.schema import check_db_health
from app.schemas.api import HealthResponse


def build_v1_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.get("/health", response_model=HealthResponse, tags=["system"])
    def health_check(request: Request) -> HealthResponse:
        container = request.app.state.container
        db_ok, fts5_ok = check_db_health(container.config.db_path)
        return HealthResponse(
            status="ok",
            version=__version__,
            db_ok=db_ok,
            fts5_ok=fts5_ok,
        )

    router.include_router(profiles.router)
    router.include_router(settings.router)
    router.include_router(audio.router)
    router.include_router(memory.router)
    router.include_router(sessions.router)
    router.include_router(book.router)
    router.include_router(provenance.router)
    return router
