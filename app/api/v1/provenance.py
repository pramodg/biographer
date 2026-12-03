"""Raw transcript log and provenance REST endpoints (M2-provenance-api)."""

from __future__ import annotations

import re
from typing import Literal

from fastapi import APIRouter, Query, Request, Response

from app.schemas.api import (
    BiographerAppError,
    ChapterProvenanceOut,
    MemoryProvenanceOut,
    ProfileProvenanceSummaryOut,
    TranscriptLogListOut,
)
from app.services.interfaces import TranscriptLogServiceProtocol

router = APIRouter(tags=["provenance"])

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _require_transcript_logs(request: Request) -> TranscriptLogServiceProtocol:
    svc = getattr(request.app.state.container, "transcript_logs", None)
    if svc is None:
        raise BiographerAppError(
            503,
            "SERVICE_UNAVAILABLE",
            "Transcript log and provenance service is not available.",
        )
    return svc


def _sanitize_export_filename(filename: str, fallback_ext: str = "jsonl") -> str:
    raw_name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", raw_name)
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip("._-")
    if not cleaned or not _SAFE_FILENAME_RE.fullmatch(cleaned):
        return f"transcript_logs.{fallback_ext}"
    if len(cleaned) > 180:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and ext:
            cleaned = f"{stem[:160]}.{ext[:16]}"
        else:
            cleaned = cleaned[:180]
    return cleaned


@router.get(
    "/profiles/{profile_id}/transcript-logs",
    response_model=TranscriptLogListOut,
)
def list_profile_transcript_logs(
    request: Request,
    profile_id: str,
    session_id: str | None = Query(default=None),
    chapter_id: str | None = Query(default=None),
    speaker: str | None = Query(default=None),
    source: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    include_interim: bool = Query(default=True),
    q: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> TranscriptLogListOut:
    svc = _require_transcript_logs(request)
    return svc.list_logs(
        profile_id,
        session_id=session_id,
        chapter_id=chapter_id,
        speaker=speaker,
        source=source,
        event_type=event_type,
        include_interim=include_interim,
        query=q,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/sessions/{session_id}/transcript-logs",
    response_model=TranscriptLogListOut,
)
def list_session_transcript_logs(
    request: Request,
    session_id: str,
    profile_id: str | None = Query(default=None),
    speaker: str | None = Query(default=None),
    source: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    include_interim: bool = Query(default=True),
    q: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> TranscriptLogListOut:
    svc = _require_transcript_logs(request)
    session_detail = request.app.state.container.biographer.get_session_detail(session_id)
    resolved_profile_id = session_detail.session.profile_id
    if profile_id is not None and profile_id != resolved_profile_id:
        raise BiographerAppError(
            404,
            "SESSION_NOT_FOUND",
            f"Session '{session_id}' was not found.",
        )
    return svc.list_logs(
        resolved_profile_id,
        session_id=session_id,
        speaker=speaker,
        source=source,
        event_type=event_type,
        include_interim=include_interim,
        query=q,
        limit=limit,
        offset=offset,
    )


@router.get("/profiles/{profile_id}/transcript-logs/export")
def export_profile_transcript_logs(
    request: Request,
    profile_id: str,
    session_id: str | None = Query(default=None),
    fmt: Literal["jsonl", "json"] = Query(default="jsonl", alias="format"),
    include_interim: bool = Query(default=True),
) -> Response:
    svc = _require_transcript_logs(request)
    filename, media_type, content = svc.export_logs(
        profile_id,
        session_id=session_id,
        fmt=fmt,
        include_interim=include_interim,
    )
    safe_filename = _sanitize_export_filename(filename, fallback_ext=fmt)
    safe_media_type = (
        media_type.strip()
        if isinstance(media_type, str)
        and media_type.strip()
        and "\r" not in media_type
        and "\n" not in media_type
        else ("application/x-ndjson" if fmt == "jsonl" else "application/json")
    )
    return Response(
        content=content,
        media_type=safe_media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/profiles/{profile_id}/memory/{item_id}/provenance",
    response_model=MemoryProvenanceOut,
)
def get_memory_provenance(
    request: Request,
    profile_id: str,
    item_id: str,
) -> MemoryProvenanceOut:
    svc = _require_transcript_logs(request)
    return svc.get_memory_provenance(profile_id, item_id)


@router.get(
    "/chapters/{chapter_id}/provenance",
    response_model=ChapterProvenanceOut,
)
def get_chapter_provenance(
    request: Request,
    chapter_id: str,
    profile_id: str | None = Query(default=None),
    version: int | None = Query(default=None, ge=1),
) -> ChapterProvenanceOut:
    svc = _require_transcript_logs(request)
    provenance = svc.get_chapter_provenance(chapter_id, version=version)
    if profile_id is not None and provenance.profile_id != profile_id:
        raise BiographerAppError(
            404,
            "CHAPTER_NOT_FOUND",
            f"Chapter '{chapter_id}' was not found.",
        )
    return provenance


@router.get(
    "/profiles/{profile_id}/provenance",
    response_model=ProfileProvenanceSummaryOut,
)
def get_profile_provenance(
    request: Request,
    profile_id: str,
) -> ProfileProvenanceSummaryOut:
    svc = _require_transcript_logs(request)
    return svc.get_profile_provenance(profile_id)
