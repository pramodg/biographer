"""Timeline + Thematic Book compiler, FTS5 search, highlights & revisions (M6-book)."""

from __future__ import annotations

from app.config import AppConfig
from app.schemas.api import (
    AnnotationCreate,
    AnnotationOut,
    AnnotationUpdate,
    BiographerAppError,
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
from app.services.interfaces import (
    LanguageServiceProtocol,
    LLMProviderClientProtocol,
    MemoryServiceProtocol,
    StoreProtocol,
)


class BookService:
    """Compiles interview turns into hybrid timeline entries and versioned book chapters."""

    def __init__(
        self,
        config: AppConfig,
        store: StoreProtocol,
        language: LanguageServiceProtocol,
        llm_client: LLMProviderClientProtocol,
        memory: MemoryServiceProtocol,
    ) -> None:
        self.config = config
        self.store = store
        self.language = language
        self.llm_client = llm_client
        self.memory = memory

    def compile_book(self, profile_id: str, payload: BookCompileRequest) -> BookCompileOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(501, "STUB_M6", "BookService.compile_book not implemented yet.")

    def get_timeline(
        self, profile_id: str, era: str | None = None, topic: str | None = None
    ) -> TimelineOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(501, "STUB_M6", "BookService.get_timeline not implemented yet.")

    def search(self, profile_id: str, query: str) -> SearchOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(501, "STUB_M6", "BookService.search not implemented yet.")

    def list_chapters(self, profile_id: str) -> list[ChapterSummaryOut]:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.list_chapters not implemented yet."
        )

    def get_chapter_detail(self, chapter_id: str) -> ChapterDetailOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.get_chapter_detail not implemented yet."
        )

    def list_revisions(self, chapter_id: str) -> list[ChapterRevisionOut]:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.list_revisions not implemented yet."
        )

    def diff_revisions(
        self, chapter_id: str, from_version: int, to_version: int
    ) -> RevisionDiffOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.diff_revisions not implemented yet."
        )

    def create_annotation(self, chapter_id: str, payload: AnnotationCreate) -> AnnotationOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.create_annotation not implemented yet."
        )

    def update_annotation(
        self, annotation_id: str, payload: AnnotationUpdate
    ) -> AnnotationOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.update_annotation not implemented yet."
        )

    def expand_chapter(
        self,
        chapter_id: str,
        payload: ChapterExpandRequest,
        ephemeral_provider: ProviderName | None = None,
        ephemeral_api_key: str | None = None,
        ephemeral_model: str | None = None,
    ) -> ChapterDetailOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.expand_chapter not implemented yet."
        )

    def restore_revision(
        self, chapter_id: str, version: int, payload: ChapterRestoreRequest
    ) -> ChapterDetailOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(
            501, "STUB_M6", "BookService.restore_revision not implemented yet."
        )

    def export_book(self, profile_id: str, fmt: str = "markdown") -> BookExportOut:
        # [A-TEAM-STUB:M6-book]
        raise BiographerAppError(501, "STUB_M6", "BookService.export_book not implemented yet.")
