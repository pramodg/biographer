"""Locked FastAPI application factory, lifespan wiring, and ErrorEnvelope handlers."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api.v1 import build_v1_router
from app.config import AppConfig, SecretRedactingFilter, redact_secrets
from app.db.schema import init_db
from app.db.store import SqliteStore
from app.schemas.api import BiographerAppError, ErrorDetail, ErrorEnvelope
from app.services.audio import AudioService
from app.services.biographer import BiographerEngine
from app.services.book import BookService
from app.services.interfaces import ServiceContainer
from app.services.language import LanguageService
from app.services.live_session import LiveSessionService
from app.services.llm_providers import LLMProviderClient
from app.services.memory import MemoryService
from app.services.transcript_logs import TranscriptLogService


def _install_secret_redaction_filter() -> None:
    redactor = SecretRedactingFilter()
    for logger_name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "app"):
        target = logging.getLogger(logger_name)
        if not any(isinstance(f, SecretRedactingFilter) for f in target.filters):
            target.addFilter(redactor)


def _build_container(config: AppConfig) -> ServiceContainer:
    init_db(config.db_path)
    config.media_dir.mkdir(parents=True, exist_ok=True)
    if config.transcript_dir is not None:
        config.transcript_dir.mkdir(parents=True, exist_ok=True)
    store = SqliteStore(config)
    audio_svc = AudioService(config)
    language_svc = LanguageService()
    llm_client = LLMProviderClient(config=config)
    transcript_logs_svc = TranscriptLogService(config=config, language=language_svc)
    memory_svc = MemoryService(config=config, language=language_svc)
    biographer_svc = BiographerEngine(
        config=config,
        store=store,
        audio=audio_svc,
        language=language_svc,
        llm_client=llm_client,
        memory=memory_svc,
    )
    book_svc = BookService(
        config=config,
        store=store,
        language=language_svc,
        llm_client=llm_client,
        memory=memory_svc,
    )
    live_session_svc = LiveSessionService(
        config=config,
        store=store,
        audio=audio_svc,
        language=language_svc,
        memory=memory_svc,
        biographer=biographer_svc,
    )
    return ServiceContainer(
        config=config,
        store=store,
        audio=audio_svc,
        language=language_svc,
        llm_client=llm_client,
        memory=memory_svc,
        biographer=biographer_svc,
        book=book_svc,
        live_session=live_session_svc,
        transcript_logs=transcript_logs_svc,
    )


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or AppConfig()
    _install_secret_redaction_filter()

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        app_instance.state.container = _build_container(cfg)
        yield

    app = FastAPI(
        title="Biographer API",
        version=__version__,
        lifespan=lifespan,
    )
    # Initialize eagerly as well so direct ASGI/non-lifespan callers have container ready.
    app.state.container = _build_container(cfg)

    @app.exception_handler(BiographerAppError)
    def handle_app_error(_request: Request, exc: BiographerAppError) -> JSONResponse:
        envelope = ErrorEnvelope(
            error=ErrorDetail(
                code=exc.code,
                message=redact_secrets(exc.message),
                details=exc.details,
            )
        )
        return JSONResponse(status_code=exc.status_code, content=envelope.model_dump())

    @app.exception_handler(RequestValidationError)
    def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        safe_errors = []
        for err in exc.errors():
            cleaned = dict(err)
            if "input" in cleaned:
                cleaned.pop("input", None)
            if "msg" in cleaned and isinstance(cleaned["msg"], str):
                cleaned["msg"] = redact_secrets(cleaned["msg"])
            safe_errors.append(cleaned)
        envelope = ErrorEnvelope(
            error=ErrorDetail(
                code="VALIDATION_ERROR",
                message="Request validation failed.",
                details=safe_errors,
            )
        )
        return JSONResponse(status_code=422, content=envelope.model_dump())

    @app.exception_handler(HTTPException)
    def handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        envelope = ErrorEnvelope(
            error=ErrorDetail(
                code=f"HTTP_{exc.status_code}",
                message=redact_secrets(str(exc.detail)),
                details=None,
            )
        )
        return JSONResponse(status_code=exc.status_code, content=envelope.model_dump())

    app.include_router(build_v1_router())

    web_dir: Path = cfg.web_dir
    if web_dir.exists():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        index_path = web_dir / "index.html"
        if not index_path.exists():
            raise BiographerAppError(404, "WEB_MISSING", "Web UI index.html not found.")
        return FileResponse(str(index_path), media_type="text/html; charset=utf-8")

    return app
