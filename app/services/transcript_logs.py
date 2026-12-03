"""Append-only raw transcript log dual-writer and provenance query service (M1-transcript-logs)."""

from __future__ import annotations

import sqlite3
from contextlib import AbstractContextManager
from typing import Any

from app.config import AppConfig
from app.schemas.api import (
    ChapterProvenanceOut,
    MemoryProvenanceOut,
    ProfileProvenanceSummaryOut,
    ProvenanceRecordOut,
    TranscriptLogListOut,
    TranscriptLogOut,
)
from app.services.interfaces import (
    LanguageServiceProtocol,
    TranscriptWriteBatchProtocol,
)


class TranscriptLogService:
    """Unlocked Wave 1 leaf placeholder implementing TranscriptLogServiceProtocol."""

    def __init__(
        self,
        config: AppConfig,
        language: LanguageServiceProtocol | None = None,
    ) -> None:
        self._config = config
        self._language = language

    def profile_write_guard(
        self, profile_id: str
    ) -> AbstractContextManager[TranscriptWriteBatchProtocol]:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def stage_log_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str,
        speaker: str,
        source: str,
        event_type: str,
        raw_text: str = "",
        session_id: str | None = None,
        chapter_id: str | None = None,
        is_final: bool = True,
        language: str = "auto",
        audio_id: str | None = None,
        turn_id: str | None = None,
        annotation_id: str | None = None,
        response_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: str | None = None,
        timestamp_ms: int | None = None,
    ) -> TranscriptLogOut:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def stage_provenance_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str,
        target_type: str,
        target_id: str,
        source_kind: str,
        target_sub_index: int | None = None,
        target_excerpt: str = "",
        session_id: str | None = None,
        turn_id: str | None = None,
        annotation_id: str | None = None,
        transcript_log_id: str | None = None,
        audio_id: str | None = None,
        source_quote: str = "",
        source_timestamp: str | None = None,
        source_timestamp_ms: int | None = None,
        confidence: float = 1.0,
        created_at: str | None = None,
    ) -> ProvenanceRecordOut:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def append_log(
        self,
        *,
        profile_id: str,
        speaker: str,
        source: str,
        event_type: str,
        raw_text: str = "",
        session_id: str | None = None,
        chapter_id: str | None = None,
        is_final: bool = True,
        language: str = "auto",
        audio_id: str | None = None,
        turn_id: str | None = None,
        annotation_id: str | None = None,
        response_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: str | None = None,
        timestamp_ms: int | None = None,
    ) -> TranscriptLogOut:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def list_logs(
        self,
        profile_id: str,
        *,
        session_id: str | None = None,
        chapter_id: str | None = None,
        speaker: str | None = None,
        source: str | None = None,
        event_type: str | None = None,
        include_interim: bool = True,
        query: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> TranscriptLogListOut:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def export_logs(
        self,
        profile_id: str,
        *,
        session_id: str | None = None,
        fmt: str = "jsonl",
        include_interim: bool = True,
    ) -> tuple[str, str, str]:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def get_memory_provenance(
        self, profile_id: str, memory_item_id: str
    ) -> MemoryProvenanceOut:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def get_chapter_provenance(
        self, chapter_id: str, *, version: int | None = None
    ) -> ChapterProvenanceOut:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")

    def get_profile_provenance(
        self, profile_id: str
    ) -> ProfileProvenanceSummaryOut:
        # [A-TEAM-STUB:m1-transcript-logs]
        raise NotImplementedError("[A-TEAM-STUB:m1-transcript-logs]")
