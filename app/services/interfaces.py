"""Locked service Protocol seams, transport abstractions, and ServiceContainer."""

from __future__ import annotations

import urllib.request
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol

from app.config import AppConfig
from app.schemas.api import (
    AffectTag,
    AnnotationCreate,
    AnnotationOut,
    AnnotationUpdate,
    AudioAssetOut,
    BookCompileOut,
    BookCompileRequest,
    BookExportOut,
    ChapterDetailOut,
    ChapterExpandRequest,
    ChapterRestoreRequest,
    ChapterRevisionOut,
    ChapterSummaryOut,
    LanguageMode,
    MemoryItemCreate,
    MemoryItemOut,
    MemoryItemUpdate,
    ProfileCreate,
    ProfileOut,
    ProfileUpdate,
    ProviderName,
    RevisionDiffOut,
    SearchOut,
    SessionCreate,
    SessionDetailOut,
    SessionGoalPlanOut,
    SessionOut,
    SettingsOut,
    SettingsUpdate,
    TimelineOut,
    TurnCreate,
    TurnPairOut,
)


class HttpResponseLike(Protocol):
    status: int

    def read(self) -> bytes: ...


class HttpTransport(Protocol):
    """Callable compatible with urllib.request.urlopen for deterministic testing."""

    def __call__(
        self,
        req: urllib.request.Request,
        timeout: float = 25.0,
    ) -> AbstractContextManager[HttpResponseLike]: ...


@dataclass(slots=True)
class ProviderResult:
    text: str
    provider: str
    model: str
    raw_usage: dict[str, Any] = field(default_factory=dict)
    transcript_text: str | None = None


@dataclass(slots=True)
class TranscriptionResult:
    text: str
    provider: str
    model: str
    language: str | None = None


@dataclass(slots=True)
class StoredSettingsSecret:
    profile_id: str
    provider: ProviderName
    model: str | None
    api_key: str | None
    key_hint: str | None
    base_url: str | None
    updated_at: str


class StoreProtocol(Protocol):
    """Profile-scoped SQLite persistence boundary (M1-storage)."""

    def create_profile(self, payload: ProfileCreate) -> ProfileOut: ...
    def list_profiles(self) -> list[ProfileOut]: ...
    def get_profile(self, profile_id: str) -> ProfileOut: ...
    def update_profile(self, profile_id: str, payload: ProfileUpdate) -> ProfileOut: ...

    def get_settings(self, profile_id: str) -> SettingsOut: ...
    def get_settings_with_secret(self, profile_id: str) -> StoredSettingsSecret: ...
    def update_settings(self, profile_id: str, payload: SettingsUpdate) -> SettingsOut: ...


class AudioServiceProtocol(Protocol):
    """Safe audio storage, magic-byte validation, and RFC 9110 streaming (M2-audio)."""

    def save_upload(
        self,
        profile_id: str,
        filename: str | None,
        content_type: str | None,
        data: bytes,
        duration_ms: int | None = None,
    ) -> AudioAssetOut: ...

    def get_asset_meta(self, audio_id: str) -> AudioAssetOut: ...

    def open_range_stream(
        self,
        audio_id: str,
        range_header: str | None,
    ) -> tuple[int, dict[str, str], BinaryIO, int, int]: ...


class LanguageServiceProtocol(Protocol):
    """Unicode NFC, Hinglish/Hindi script detection, aliases, and affect routing (M3-language)."""

    def normalize_nfc(self, text: str) -> str: ...
    def detect_script_mode(self, text: str, requested: LanguageMode = "auto") -> str: ...
    def classify_affect(self, text: str) -> AffectTag: ...
    def build_search_aliases(self, text: str) -> str: ...
    def build_tts_hints(self, text: str, script_mode: str, affect_tag: AffectTag) -> dict[str, Any]: ...


class LLMProviderClientProtocol(Protocol):
    """Header-authenticated outbound Gemini/OpenAI/Anthropic client (M3-language)."""

    def generate_reply(
        self,
        *,
        provider: ProviderName,
        api_key: str,
        model: str | None,
        system_prompt: str,
        messages: list[dict[str, str]],
        audio_bytes: bytes | None = None,
        audio_mime: str | None = None,
        base_url: str | None = None,
    ) -> ProviderResult: ...

    def transcribe_audio(
        self,
        *,
        provider: ProviderName,
        api_key: str,
        model: str | None,
        audio_bytes: bytes,
        audio_mime: str,
        language_hint: str | None = None,
        base_url: str | None = None,
    ) -> TranscriptionResult: ...


class MemoryServiceProtocol(Protocol):
    """Cross-script memory graph & progressive session goal planner (M4-memory)."""

    def list_memories(
        self,
        profile_id: str,
        item_type: str | None = None,
        status: str | None = None,
    ) -> list[MemoryItemOut]: ...

    def create_memory(self, profile_id: str, payload: MemoryItemCreate) -> MemoryItemOut: ...
    def update_memory(
        self, profile_id: str, item_id: str, payload: MemoryItemUpdate
    ) -> MemoryItemOut: ...
    def delete_memory(self, profile_id: str, item_id: str) -> None: ...
    def extract_and_upsert(
        self,
        profile_id: str,
        session_id: str,
        text: str,
        affect_tag: AffectTag,
    ) -> list[MemoryItemOut]: ...
    def plan_next_session(self, profile_id: str) -> SessionGoalPlanOut: ...


class BiographerEngineProtocol(Protocol):
    """Conversational interview orchestration (M5-biographer)."""

    def create_session(self, profile_id: str, payload: SessionCreate) -> SessionOut: ...
    def list_sessions(self, profile_id: str) -> list[SessionOut]: ...
    def get_session_detail(self, session_id: str) -> SessionDetailOut: ...
    def submit_turn(
        self,
        session_id: str,
        payload: TurnCreate,
        ephemeral_provider: ProviderName | None = None,
        ephemeral_api_key: str | None = None,
        ephemeral_model: str | None = None,
    ) -> TurnPairOut: ...


class BookServiceProtocol(Protocol):
    """Timeline + Thematic Book compilation, FTS5 search, highlights & revisions (M6-book)."""

    def compile_book(self, profile_id: str, payload: BookCompileRequest) -> BookCompileOut: ...
    def get_timeline(
        self, profile_id: str, era: str | None = None, topic: str | None = None
    ) -> TimelineOut: ...
    def search(self, profile_id: str, query: str) -> SearchOut: ...
    def list_chapters(self, profile_id: str) -> list[ChapterSummaryOut]: ...
    def get_chapter_detail(self, chapter_id: str) -> ChapterDetailOut: ...
    def list_revisions(self, chapter_id: str) -> list[ChapterRevisionOut]: ...
    def diff_revisions(
        self, chapter_id: str, from_version: int, to_version: int
    ) -> RevisionDiffOut: ...
    def create_annotation(self, chapter_id: str, payload: AnnotationCreate) -> AnnotationOut: ...
    def update_annotation(
        self, annotation_id: str, payload: AnnotationUpdate
    ) -> AnnotationOut: ...
    def expand_chapter(
        self,
        chapter_id: str,
        payload: ChapterExpandRequest,
        ephemeral_provider: ProviderName | None = None,
        ephemeral_api_key: str | None = None,
        ephemeral_model: str | None = None,
    ) -> ChapterDetailOut: ...
    def restore_revision(
        self, chapter_id: str, version: int, payload: ChapterRestoreRequest
    ) -> ChapterDetailOut: ...
    def export_book(
        self, profile_id: str, fmt: str = "markdown"
    ) -> BookExportOut: ...


@dataclass(slots=True)
class ServiceContainer:
    config: AppConfig
    store: StoreProtocol
    audio: AudioServiceProtocol
    language: LanguageServiceProtocol
    llm_client: LLMProviderClientProtocol
    memory: MemoryServiceProtocol
    biographer: BiographerEngineProtocol
    book: BookServiceProtocol
