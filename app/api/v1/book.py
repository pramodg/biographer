"""Hybrid Timeline + Interactive Book, FTS5 search, highlights & revisions endpoints (M6-book)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Header, Query, Request, status

from app.schemas.api import (
    AnnotationCreate,
    AnnotationOut,
    AnnotationUpdate,
    BookCompileOut,
    BookCompileRequest,
    BookExportOut,
    ChapterDetailOut,
    ChapterExpandRequest,
    ChapterRestoreRequest,
    ChapterRevisionOut,
    ChapterSummaryOut,
    ProviderName,
    RevisionDiffOut,
    SearchOut,
    TimelineOut,
)

router = APIRouter(tags=["book"])


@router.post("/profiles/{profile_id}/book/compile", response_model=BookCompileOut)
def compile_book(
    request: Request, profile_id: str, payload: BookCompileRequest
) -> BookCompileOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.compile_book(profile_id, payload)


@router.get("/profiles/{profile_id}/timeline", response_model=TimelineOut)
def get_timeline(
    request: Request,
    profile_id: str,
    era: str | None = Query(default=None),
    topic: str | None = Query(default=None),
) -> TimelineOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.get_timeline(profile_id, era=era, topic=topic)


@router.get("/profiles/{profile_id}/search", response_model=SearchOut)
def search_stories(
    request: Request,
    profile_id: str,
    q: str = Query(..., min_length=1, max_length=200),
) -> SearchOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.search(profile_id, q)


@router.get("/profiles/{profile_id}/chapters", response_model=list[ChapterSummaryOut])
def list_chapters(request: Request, profile_id: str) -> list[ChapterSummaryOut]:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.list_chapters(profile_id)


@router.get("/chapters/{chapter_id}", response_model=ChapterDetailOut)
def get_chapter_detail(request: Request, chapter_id: str) -> ChapterDetailOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.get_chapter_detail(chapter_id)


@router.get("/chapters/{chapter_id}/revisions", response_model=list[ChapterRevisionOut])
def list_revisions(request: Request, chapter_id: str) -> list[ChapterRevisionOut]:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.list_revisions(chapter_id)


@router.get("/chapters/{chapter_id}/revisions/diff", response_model=RevisionDiffOut)
def diff_revisions(
    request: Request,
    chapter_id: str,
    from_version: int = Query(..., ge=1),
    to_version: int = Query(..., ge=1),
) -> RevisionDiffOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.diff_revisions(
        chapter_id, from_version=from_version, to_version=to_version
    )


@router.post(
    "/chapters/{chapter_id}/annotations",
    response_model=AnnotationOut,
    status_code=status.HTTP_201_CREATED,
)
def create_annotation(
    request: Request, chapter_id: str, payload: AnnotationCreate
) -> AnnotationOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.create_annotation(chapter_id, payload)


@router.patch("/annotations/{annotation_id}", response_model=AnnotationOut)
def update_annotation(
    request: Request, annotation_id: str, payload: AnnotationUpdate
) -> AnnotationOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.update_annotation(annotation_id, payload)


@router.post("/chapters/{chapter_id}/expand", response_model=ChapterDetailOut)
def expand_chapter(
    request: Request,
    chapter_id: str,
    payload: ChapterExpandRequest,
    x_llm_provider: ProviderName | None = Header(default=None, alias="X-LLM-Provider"),
    x_llm_api_key: str | None = Header(default=None, alias="X-LLM-Api-Key"),
    x_llm_model: str | None = Header(default=None, alias="X-LLM-Model"),
) -> ChapterDetailOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.expand_chapter(
        chapter_id=chapter_id,
        payload=payload,
        ephemeral_provider=x_llm_provider,
        ephemeral_api_key=x_llm_api_key,
        ephemeral_model=x_llm_model,
    )


@router.post("/chapters/{chapter_id}/revisions/{version}/restore", response_model=ChapterDetailOut)
def restore_revision(
    request: Request, chapter_id: str, version: int, payload: ChapterRestoreRequest
) -> ChapterDetailOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.restore_revision(chapter_id, version, payload)


@router.get("/profiles/{profile_id}/book/export", response_model=BookExportOut)
def export_book(
    request: Request,
    profile_id: str,
    fmt: Literal["markdown", "json"] = Query(default="markdown", alias="format"),
) -> BookExportOut:
    # [A-TEAM-STUB:M6-book]
    return request.app.state.container.book.export_book(profile_id, fmt=fmt)
