"""Append-only raw transcript log dual-writer and provenance query service (M1-transcript-logs)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import AppConfig, redact_secrets
from app.db.schema import begin_immediate, get_connection
from app.schemas.api import (
    BiographerAppError,
    ChapterProvenanceOut,
    MemoryProvenanceOut,
    ParagraphProvenanceOut,
    ProfileProvenanceSummaryOut,
    ProvenanceRecordOut,
    TranscriptLogListOut,
    TranscriptLogOut,
)
from app.services.interfaces import (
    LanguageServiceProtocol,
    TranscriptWriteBatchProtocol,
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_VALID_SPEAKERS: frozenset[str] = frozenset({"user", "assistant", "system"})

# Process-wide lock registry & coordination state keyed by (resolved_db_path, profile_id).
# _REGISTRY_LOCK is strictly a leaf lock held only for O(1) dict access — never across SQLite or disk I/O.
_REGISTRY_LOCK = threading.Lock()
_PROFILE_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_PROFILE_MAX_TS_MS: dict[tuple[str, str], int] = {}
_THREAD_STATE = threading.local()


def _thread_batches() -> dict[tuple[str, str], "_TranscriptWriteBatch"]:
    batches = getattr(_THREAD_STATE, "batches", None)
    if batches is None:
        batches = {}
        _THREAD_STATE.batches = batches
    return batches


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _format_utc_ms(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return _format_utc_iso(dt)


def _parse_utc_ms(iso_str: str) -> int:
    raw = iso_str.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _parse_utc_ms_safe(iso_str: str | None) -> int | None:
    if not iso_str:
        return None
    try:
        return _parse_utc_ms(iso_str)
    except ValueError:
        return None


def _normalize_utc_iso(iso_str: str) -> str:
    raw = iso_str.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return iso_str
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return _format_utc_iso(dt)


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {
            (redact_secrets(k) if isinstance(k, str) else str(k)): _sanitize_value(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_secrets(str(value))


def _sanitize_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    if not metadata:
        return {}
    cleaned = _sanitize_value(dict(metadata))
    return cleaned if isinstance(cleaned, dict) else {}


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return _sanitize_metadata(parsed)


def _get_profile_lock(key: tuple[str, str]) -> threading.RLock:
    with _REGISTRY_LOCK:
        lock = _PROFILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROFILE_LOCKS[key] = lock
        return lock


@dataclass(slots=True)
class _TranscriptWriteBatch:
    """Active per-profile batch under PerProfileLock coordinating SQLite commit and JSONL flush."""

    service: TranscriptLogService
    key: tuple[str, str]
    profile_id: str
    owner_thread_id: int
    cached_ts_ms: int = 0
    _staged_logs: list[TranscriptLogOut] = field(default_factory=list)
    _depth: int = 0
    _flush_requested: bool = False

    def stage_in_tx(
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
        if profile_id != self.profile_id:
            raise BiographerAppError(
                404,
                "PROFILE_NOT_FOUND",
                f"Profile '{profile_id}' does not match guarded profile '{self.profile_id}'.",
            )
        return self.service._stage_log_in_tx_impl(
            conn,
            profile_id=profile_id,
            speaker=speaker,
            source=source,
            event_type=event_type,
            raw_text=raw_text,
            session_id=session_id,
            chapter_id=chapter_id,
            is_final=is_final,
            language=language,
            audio_id=audio_id,
            turn_id=turn_id,
            annotation_id=annotation_id,
            response_id=response_id,
            metadata=metadata,
            created_at=created_at,
            timestamp_ms=timestamp_ms,
            batch=self,
        )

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
        if profile_id != self.profile_id:
            raise BiographerAppError(
                404,
                "PROFILE_NOT_FOUND",
                f"Profile '{profile_id}' does not match guarded profile '{self.profile_id}'.",
            )
        return self.service.stage_provenance_in_tx(
            conn,
            profile_id=profile_id,
            target_type=target_type,
            target_id=target_id,
            source_kind=source_kind,
            target_sub_index=target_sub_index,
            target_excerpt=target_excerpt,
            session_id=session_id,
            turn_id=turn_id,
            annotation_id=annotation_id,
            transcript_log_id=transcript_log_id,
            audio_id=audio_id,
            source_quote=source_quote,
            source_timestamp=source_timestamp,
            source_timestamp_ms=source_timestamp_ms,
            confidence=confidence,
            created_at=created_at,
        )

    def flush_after_commit(self) -> None:
        if self._depth > 1:
            self._flush_requested = True
            return
        self._flush_requested = False
        self.service._flush_batch_files(self)


class TranscriptLogService:
    """Append-only raw transcript log dual-writer and provenance query engine (M1-transcript-logs)."""

    def __init__(
        self,
        config: AppConfig,
        language: LanguageServiceProtocol | None = None,
    ) -> None:
        self._config = config
        self._language = language

    @staticmethod
    def _validate_safe_id(value: str, error_code: str, label: str) -> str:
        if not isinstance(value, str) or not _SAFE_ID_RE.fullmatch(value):
            raise BiographerAppError(
                404,
                error_code,
                f"{label} '{value}' was not found.",
            )
        return value

    def _transcript_root(self) -> Path:
        base = self._config.transcript_dir
        if base is None:
            base = self._config.db_path.parent / "transcripts"
        return Path(base).resolve()

    def _resolve_jsonl_path(
        self, profile_id: str, session_id: str | None
    ) -> Path:
        self._validate_safe_id(profile_id, "PROFILE_NOT_FOUND", "Profile")
        root = self._transcript_root()
        if session_id is not None:
            self._validate_safe_id(session_id, "SESSION_NOT_FOUND", "Session")
            candidate = (root / profile_id / "sessions" / f"{session_id}.jsonl").resolve()
        else:
            candidate = (root / profile_id / "book_events.jsonl").resolve()
        if not candidate.is_relative_to(root):
            err_code = "SESSION_NOT_FOUND" if session_id is not None else "PROFILE_NOT_FOUND"
            raise BiographerAppError(404, err_code, "Invalid transcript log path.")
        return candidate

    def _lock_key(self, profile_id: str) -> tuple[str, str]:
        return (str(Path(self._config.db_path).resolve()), profile_id)

    @contextmanager
    def profile_write_guard(
        self, profile_id: str
    ) -> Iterator[TranscriptWriteBatchProtocol]:
        self._validate_safe_id(profile_id, "PROFILE_NOT_FOUND", "Profile")
        key = self._lock_key(profile_id)
        lock = _get_profile_lock(key)
        lock.acquire()
        thread_batches = _thread_batches()
        batch: _TranscriptWriteBatch | None = None
        start_idx = 0
        prev_flush_requested = False
        prev_cached_ts_ms = 0
        try:
            existing = thread_batches.get(key)
            if existing is None:
                with _REGISTRY_LOCK:
                    cached_ts_ms = _PROFILE_MAX_TS_MS.get(key, 0)
                batch = _TranscriptWriteBatch(
                    service=self,
                    key=key,
                    profile_id=profile_id,
                    owner_thread_id=threading.get_ident(),
                    cached_ts_ms=cached_ts_ms,
                )
                thread_batches[key] = batch
            else:
                batch = existing
            start_idx = len(batch._staged_logs)
            prev_flush_requested = batch._flush_requested
            prev_cached_ts_ms = batch.cached_ts_ms
            batch._depth += 1

            try:
                yield batch
            except BaseException:
                batch._staged_logs = batch._staged_logs[:start_idx]
                batch._flush_requested = prev_flush_requested
                batch.cached_ts_ms = prev_cached_ts_ms
                raise
            else:
                if batch._depth == 1 and batch._flush_requested:
                    batch._flush_requested = False
                    self._flush_batch_files(batch)
        finally:
            if batch is not None:
                batch._depth -= 1
                if batch._depth <= 0:
                    batch._staged_logs.clear()
                    batch._flush_requested = False
                    thread_batches.pop(key, None)
            lock.release()

    def _stage_log_in_tx_impl(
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
        batch: _TranscriptWriteBatch | None = None,
    ) -> TranscriptLogOut:
        self._validate_safe_id(profile_id, "PROFILE_NOT_FOUND", "Profile")
        if session_id is not None:
            self._validate_safe_id(session_id, "SESSION_NOT_FOUND", "Session")
        if chapter_id is not None:
            self._validate_safe_id(chapter_id, "CHAPTER_NOT_FOUND", "Chapter")

        if speaker not in _VALID_SPEAKERS:
            raise BiographerAppError(
                422,
                "INVALID_SPEAKER",
                f"Speaker '{speaker}' must be one of user, assistant, system.",
            )
        clean_source = (source or "").strip()
        clean_event_type = (event_type or "").strip()
        if not clean_source or not clean_event_type:
            raise BiographerAppError(
                422,
                "INVALID_LOG_EVENT",
                "Transcript log source and event_type must be non-empty.",
            )

        prof_row = conn.execute(
            "SELECT id FROM profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()
        if prof_row is None:
            raise BiographerAppError(
                404,
                "PROFILE_NOT_FOUND",
                f"Profile '{profile_id}' was not found.",
            )

        session_created_at: str | None = None
        if session_id is not None:
            sess_row = conn.execute(
                "SELECT id, profile_id, created_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if sess_row is None or sess_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' was not found.",
                )
            session_created_at = sess_row["created_at"]

        if chapter_id is not None:
            chap_row = conn.execute(
                "SELECT id, profile_id FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if chap_row is None or chap_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )

        if audio_id is not None:
            audio_row = conn.execute(
                "SELECT id, profile_id FROM audio_assets WHERE id = ?",
                (audio_id,),
            ).fetchone()
            if audio_row is None or audio_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "AUDIO_NOT_FOUND",
                    f"Audio asset '{audio_id}' was not found.",
                )

        if turn_id is not None:
            turn_row = conn.execute(
                "SELECT id, profile_id, session_id FROM turns WHERE id = ?",
                (turn_id,),
            ).fetchone()
            if (
                turn_row is None
                or turn_row["profile_id"] != profile_id
                or (session_id is not None and turn_row["session_id"] != session_id)
            ):
                raise BiographerAppError(
                    404,
                    "TURN_NOT_FOUND",
                    f"Turn '{turn_id}' was not found.",
                )

        if annotation_id is not None:
            ann_row = conn.execute(
                "SELECT id, profile_id, chapter_id FROM annotations WHERE id = ?",
                (annotation_id,),
            ).fetchone()
            if (
                ann_row is None
                or ann_row["profile_id"] != profile_id
                or (chapter_id is not None and ann_row["chapter_id"] != chapter_id)
            ):
                raise BiographerAppError(
                    404,
                    "ANNOTATION_NOT_FOUND",
                    f"Annotation '{annotation_id}' was not found.",
                )

        seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM transcript_logs WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
        seq = int(seq_row["max_seq"]) + 1

        session_seq: int | None = None
        if session_id is not None:
            sseq_row = conn.execute(
                "SELECT COALESCE(MAX(session_seq), 0) AS max_sseq FROM transcript_logs WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            session_seq = int(sseq_row["max_sseq"]) + 1

        db_ts_row = conn.execute(
            "SELECT COALESCE(MAX(timestamp_ms), 0) AS max_ts FROM transcript_logs WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
        db_max_ts_ms = int(db_ts_row["max_ts"])

        key = self._lock_key(profile_id)
        target_batch = batch
        if target_batch is None:
            target_batch = _thread_batches().get(key)
        cached_ts_ms = target_batch.cached_ts_ms if target_batch is not None else 0

        now_dt = _utc_now_dt()
        if timestamp_ms is not None:
            requested_ms = int(timestamp_ms)
        elif created_at is not None:
            parsed = _parse_utc_ms_safe(created_at)
            requested_ms = parsed if parsed is not None else int(now_dt.timestamp() * 1000)
        else:
            requested_ms = int(now_dt.timestamp() * 1000)

        final_ts_ms = max(requested_ms, db_max_ts_ms, cached_ts_ms)
        if created_at is not None:
            parsed_created_ms = _parse_utc_ms_safe(created_at)
            if parsed_created_ms is not None and final_ts_ms > parsed_created_ms:
                final_created_at = _format_utc_ms(final_ts_ms)
            else:
                final_created_at = _normalize_utc_iso(created_at)
        elif timestamp_ms is not None or final_ts_ms > requested_ms:
            final_created_at = _format_utc_ms(final_ts_ms)
        else:
            final_created_at = _format_utc_iso(now_dt)

        session_offset_ms: int | None = None
        if session_id is not None:
            session_start_ms = _parse_utc_ms_safe(session_created_at)
            if session_start_ms is None:
                session_offset_ms = 0
            else:
                session_offset_ms = max(0, final_ts_ms - session_start_ms)

        scrubbed_text = redact_secrets(raw_text or "")
        cleaned_meta = _sanitize_metadata(metadata)
        metadata_json_str = json.dumps(cleaned_meta, ensure_ascii=False, sort_keys=True)

        log_id = str(uuid.uuid4())
        clean_lang = (language or "auto").strip() or "auto"
        conn.execute(
            """
            INSERT INTO transcript_logs (
                id, profile_id, session_id, chapter_id, seq, session_seq,
                created_at, timestamp_ms, session_offset_ms, speaker, source,
                event_type, is_final, language, raw_text, audio_id, turn_id,
                annotation_id, response_id, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                log_id,
                profile_id,
                session_id,
                chapter_id,
                seq,
                session_seq,
                final_created_at,
                final_ts_ms,
                session_offset_ms,
                speaker,
                clean_source,
                clean_event_type,
                1 if is_final else 0,
                clean_lang,
                scrubbed_text,
                audio_id,
                turn_id,
                annotation_id,
                response_id,
                metadata_json_str,
            ),
        )

        log_out = TranscriptLogOut(
            id=log_id,
            profile_id=profile_id,
            session_id=session_id,
            chapter_id=chapter_id,
            seq=seq,
            session_seq=session_seq,
            created_at=final_created_at,
            timestamp_ms=final_ts_ms,
            session_offset_ms=session_offset_ms,
            speaker=speaker,  # type: ignore[arg-type]
            source=clean_source,
            event_type=clean_event_type,
            is_final=bool(is_final),
            language=clean_lang,
            raw_text=scrubbed_text,
            audio_id=audio_id,
            turn_id=turn_id,
            annotation_id=annotation_id,
            response_id=response_id,
            metadata=cleaned_meta,
        )

        if target_batch is not None:
            if final_ts_ms > target_batch.cached_ts_ms:
                target_batch.cached_ts_ms = final_ts_ms
            target_batch._staged_logs.append(log_out)

        return log_out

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
        return self._stage_log_in_tx_impl(
            conn,
            profile_id=profile_id,
            speaker=speaker,
            source=source,
            event_type=event_type,
            raw_text=raw_text,
            session_id=session_id,
            chapter_id=chapter_id,
            is_final=is_final,
            language=language,
            audio_id=audio_id,
            turn_id=turn_id,
            annotation_id=annotation_id,
            response_id=response_id,
            metadata=metadata,
            created_at=created_at,
            timestamp_ms=timestamp_ms,
            batch=None,
        )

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
        self._validate_safe_id(profile_id, "PROFILE_NOT_FOUND", "Profile")
        if session_id is not None:
            self._validate_safe_id(session_id, "SESSION_NOT_FOUND", "Session")

        clean_target_type = (target_type or "").strip()
        clean_target_id = (target_id or "").strip()
        clean_source_kind = (source_kind or "").strip()
        if not clean_target_type or not clean_target_id or not clean_source_kind:
            raise BiographerAppError(
                422,
                "INVALID_PROVENANCE_LINK",
                "target_type, target_id, and source_kind must be non-empty.",
            )
        if target_sub_index is not None and target_sub_index < 0:
            raise BiographerAppError(
                422,
                "INVALID_PROVENANCE_LINK",
                "target_sub_index must be non-negative.",
            )

        prof_row = conn.execute(
            "SELECT id FROM profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()
        if prof_row is None:
            raise BiographerAppError(
                404,
                "PROFILE_NOT_FOUND",
                f"Profile '{profile_id}' was not found.",
            )

        # Cross-profile target guard when target_id refers to an existing entity.
        if clean_target_type == "memory_item":
            m_row = conn.execute(
                "SELECT profile_id FROM memory_items WHERE id = ?",
                (clean_target_id,),
            ).fetchone()
            if m_row is not None and m_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "MEMORY_NOT_FOUND",
                    f"Memory item '{clean_target_id}' was not found.",
                )
        elif clean_target_type == "story_entry":
            se_row = conn.execute(
                "SELECT profile_id FROM story_entries WHERE id = ?",
                (clean_target_id,),
            ).fetchone()
            if se_row is not None and se_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "STORY_ENTRY_NOT_FOUND",
                    f"Story entry '{clean_target_id}' was not found.",
                )
        elif clean_target_type in {"chapter_revision", "chapter_paragraph"}:
            rev_row = conn.execute(
                "SELECT profile_id FROM chapter_revisions WHERE id = ?",
                (clean_target_id,),
            ).fetchone()
            if rev_row is not None and rev_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter revision '{clean_target_id}' was not found.",
                )

        session_number: int | None = None
        session_title: str | None = None
        if session_id is not None:
            s_row = conn.execute(
                "SELECT id, profile_id, session_number, title FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if s_row is None or s_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' was not found.",
                )
            session_number = int(s_row["session_number"])
            session_title = s_row["title"]

        turn_index: int | None = None
        turn_role: str | None = None
        turn_provider: str | None = None
        turn_audio_id: str | None = None
        turn_created_at: str | None = None
        turn_text: str | None = None
        if turn_id is not None:
            t_row = conn.execute(
                """
                SELECT id, profile_id, session_id, turn_index, role, provider,
                       audio_id, text, created_at
                FROM turns
                WHERE id = ?
                """,
                (turn_id,),
            ).fetchone()
            if t_row is None or t_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "TURN_NOT_FOUND",
                    f"Turn '{turn_id}' was not found.",
                )
            turn_index = int(t_row["turn_index"])
            turn_role = t_row["role"]
            turn_provider = t_row["provider"]
            turn_audio_id = t_row["audio_id"]
            turn_created_at = t_row["created_at"]
            turn_text = t_row["text"]

        ann_audio_id: str | None = None
        ann_created_at: str | None = None
        if annotation_id is not None:
            a_row = conn.execute(
                "SELECT id, profile_id, audio_id, created_at FROM annotations WHERE id = ?",
                (annotation_id,),
            ).fetchone()
            if a_row is None or a_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "ANNOTATION_NOT_FOUND",
                    f"Annotation '{annotation_id}' was not found.",
                )
            ann_audio_id = a_row["audio_id"]
            ann_created_at = a_row["created_at"]

        log_seq: int | None = None
        log_offset_ms: int | None = None
        log_speaker: str | None = None
        log_source: str | None = None
        log_audio_id: str | None = None
        log_created_at: str | None = None
        log_ts_ms: int | None = None
        if transcript_log_id is not None:
            tl_row = conn.execute(
                """
                SELECT id, profile_id, seq, session_offset_ms, speaker, source,
                       audio_id, created_at, timestamp_ms
                FROM transcript_logs
                WHERE id = ?
                """,
                (transcript_log_id,),
            ).fetchone()
            if tl_row is None or tl_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "TRANSCRIPT_LOG_NOT_FOUND",
                    f"Transcript log '{transcript_log_id}' was not found.",
                )
            log_seq = int(tl_row["seq"])
            log_offset_ms = (
                int(tl_row["session_offset_ms"])
                if tl_row["session_offset_ms"] is not None
                else None
            )
            log_speaker = tl_row["speaker"]
            log_source = tl_row["source"]
            log_audio_id = tl_row["audio_id"]
            log_created_at = tl_row["created_at"]
            log_ts_ms = int(tl_row["timestamp_ms"])

        if audio_id is not None:
            aa_row = conn.execute(
                "SELECT id, profile_id FROM audio_assets WHERE id = ?",
                (audio_id,),
            ).fetchone()
            if aa_row is None or aa_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "AUDIO_NOT_FOUND",
                    f"Audio asset '{audio_id}' was not found.",
                )

        resolved_audio_id = audio_id or log_audio_id or turn_audio_id or ann_audio_id
        resolved_ts = source_timestamp or log_created_at or turn_created_at or ann_created_at
        if resolved_ts is not None:
            resolved_ts = _normalize_utc_iso(resolved_ts)
        resolved_ts_ms = (
            int(source_timestamp_ms)
            if source_timestamp_ms is not None
            else (log_ts_ms if log_ts_ms is not None else _parse_utc_ms_safe(resolved_ts))
        )

        scrubbed_excerpt = redact_secrets(target_excerpt or "")
        scrubbed_quote = redact_secrets(source_quote or turn_text or "")
        prov_created_at = (
            _normalize_utc_iso(created_at)
            if created_at is not None
            else _format_utc_iso(_utc_now_dt())
        )
        clamped_conf = max(0.0, min(1.0, float(confidence)))

        prov_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO provenance_links (
                id, profile_id, target_type, target_id, target_sub_index,
                target_excerpt, session_id, turn_id, annotation_id,
                transcript_log_id, audio_id, source_kind, source_quote,
                source_timestamp, source_timestamp_ms, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                prov_id,
                profile_id,
                clean_target_type,
                clean_target_id,
                target_sub_index,
                scrubbed_excerpt,
                session_id,
                turn_id,
                annotation_id,
                transcript_log_id,
                audio_id,
                clean_source_kind,
                scrubbed_quote,
                resolved_ts,
                resolved_ts_ms,
                clamped_conf,
                prov_created_at,
            ),
        )

        return ProvenanceRecordOut(
            id=prov_id,
            profile_id=profile_id,
            target_type=clean_target_type,
            target_id=clean_target_id,
            target_sub_index=target_sub_index,
            target_excerpt=scrubbed_excerpt,
            session_id=session_id,
            session_number=session_number,
            session_title=session_title,
            turn_id=turn_id,
            turn_index=turn_index,
            annotation_id=annotation_id,
            transcript_log_id=transcript_log_id,
            log_seq=log_seq,
            session_offset_ms=log_offset_ms,
            speaker=log_speaker or turn_role or ("user" if annotation_id else None),
            source=log_source or turn_provider or ("annotation" if annotation_id else None),
            audio_id=resolved_audio_id,
            audio_playback_url=(
                f"/api/v1/audio/{resolved_audio_id}" if resolved_audio_id else None
            ),
            source_kind=clean_source_kind,
            source_quote=scrubbed_quote,
            source_timestamp=resolved_ts,
            source_timestamp_ms=resolved_ts_ms,
            confidence=clamped_conf,
            created_at=prov_created_at,
        )

    def _serialize_jsonl_line(self, item: TranscriptLogOut) -> bytes:
        payload = _sanitize_value(item.model_dump(mode="json"))
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        return encoded.encode("utf-8")

    @staticmethod
    def _row_to_transcript_log(row: sqlite3.Row) -> TranscriptLogOut:
        return TranscriptLogOut(
            id=row["id"],
            profile_id=row["profile_id"],
            session_id=row["session_id"],
            chapter_id=row["chapter_id"],
            seq=int(row["seq"]),
            session_seq=(
                int(row["session_seq"]) if row["session_seq"] is not None else None
            ),
            created_at=row["created_at"],
            timestamp_ms=int(row["timestamp_ms"]),
            session_offset_ms=(
                int(row["session_offset_ms"])
                if row["session_offset_ms"] is not None
                else None
            ),
            speaker=row["speaker"],
            source=row["source"],
            event_type=row["event_type"],
            is_final=bool(row["is_final"]),
            language=row["language"] or "auto",
            raw_text=redact_secrets(row["raw_text"] or ""),
            audio_id=row["audio_id"],
            turn_id=row["turn_id"],
            annotation_id=row["annotation_id"],
            response_id=row["response_id"],
            metadata=_safe_json_dict(row["metadata_json"]),
        )

    def _flush_batch_files(self, batch: _TranscriptWriteBatch) -> None:
        if not batch._staged_logs:
            return

        grouped: dict[str | None, list[TranscriptLogOut]] = {}
        for item in batch._staged_logs:
            grouped.setdefault(item.session_id, []).append(item)

        remaining = list(batch._staged_logs)
        try:
            for session_id, items in grouped.items():
                target_path = self._resolve_jsonl_path(batch.profile_id, session_id)
                self._reconcile_and_append_file(
                    key=batch.key,
                    profile_id=batch.profile_id,
                    session_id=session_id,
                    target_path=target_path,
                    pending_items=items,
                )
                flushed_ids = {item.id for item in items}
                remaining = [item for item in remaining if item.id not in flushed_ids]
        finally:
            batch._staged_logs = remaining

    def _reconcile_and_append_file(
        self,
        *,
        key: tuple[str, str],
        profile_id: str,
        session_id: str | None,
        target_path: Path,
        pending_items: list[TranscriptLogOut],
    ) -> None:
        del pending_items  # Committed rows are read directly from SQLite in ORDER BY seq ASC.
        target_path.parent.mkdir(parents=True, exist_ok=True)

        recorded_seqs: set[int] = set()
        repair_fd = os.open(target_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            chunks: list[bytes] = []
            while True:
                buf = os.read(repair_fd, 65536)
                if not buf:
                    break
                chunks.append(buf)
            existing_bytes = b"".join(chunks)

            valid_end_offset = 0
            offset = 0
            for raw_line in existing_bytes.splitlines(keepends=True):
                if not raw_line.endswith(b"\n"):
                    break
                stripped = raw_line.strip()
                if not stripped:
                    break
                try:
                    parsed = json.loads(stripped.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    break
                if (
                    not isinstance(parsed, dict)
                    or isinstance(parsed.get("seq"), bool)
                    or not isinstance(parsed.get("seq"), int)
                ):
                    break
                recorded_seqs.add(parsed["seq"])
                offset += len(raw_line)
                valid_end_offset = offset

            if valid_end_offset < len(existing_bytes):
                os.ftruncate(repair_fd, valid_end_offset)
                os.fsync(repair_fd)
        finally:
            os.close(repair_fd)

        with closing(get_connection(self._config.db_path)) as conn:
            if session_id is not None:
                rows = conn.execute(
                    """
                    SELECT *
                    FROM transcript_logs
                    WHERE profile_id = ? AND session_id = ?
                    ORDER BY seq ASC
                    """,
                    (profile_id, session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT *
                    FROM transcript_logs
                    WHERE profile_id = ? AND session_id IS NULL
                    ORDER BY seq ASC
                    """,
                    (profile_id,),
                ).fetchall()

        payloads_to_write: list[bytes] = []
        needs_fsync = False
        max_flushed_ts_ms = 0

        for row in rows:
            row_seq = int(row["seq"])
            if row_seq in recorded_seqs:
                continue
            item = self._row_to_transcript_log(row)
            payloads_to_write.append(self._serialize_jsonl_line(item))
            recorded_seqs.add(row_seq)
            if item.is_final:
                needs_fsync = True
            if item.timestamp_ms > max_flushed_ts_ms:
                max_flushed_ts_ms = item.timestamp_ms

        if payloads_to_write:
            blob = b"".join(payloads_to_write)
            append_fd = os.open(
                target_path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o644,
            )
            try:
                view = memoryview(blob)
                written = 0
                while written < len(blob):
                    n = os.write(append_fd, view[written:])
                    if n <= 0:
                        raise OSError("Short write appending to transcript JSONL file.")
                    written += n
                if needs_fsync:
                    os.fsync(append_fd)
            finally:
                os.close(append_fd)

        if max_flushed_ts_ms > 0:
            with _REGISTRY_LOCK:
                prev = _PROFILE_MAX_TS_MS.get(key, 0)
                if max_flushed_ts_ms > prev:
                    _PROFILE_MAX_TS_MS[key] = max_flushed_ts_ms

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
        with self.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self._config.db_path)) as conn:
                with begin_immediate(conn):
                    log_out = batch.stage_in_tx(
                        conn,
                        profile_id=profile_id,
                        speaker=speaker,
                        source=source,
                        event_type=event_type,
                        raw_text=raw_text,
                        session_id=session_id,
                        chapter_id=chapter_id,
                        is_final=is_final,
                        language=language,
                        audio_id=audio_id,
                        turn_id=turn_id,
                        annotation_id=annotation_id,
                        response_id=response_id,
                        metadata=metadata,
                        created_at=created_at,
                        timestamp_ms=timestamp_ms,
                    )
            batch.flush_after_commit()
            return log_out

    def _query_logs_rows(
        self,
        conn: sqlite3.Connection,
        profile_id: str,
        *,
        session_id: str | None = None,
        chapter_id: str | None = None,
        speaker: str | None = None,
        source: str | None = None,
        event_type: str | None = None,
        include_interim: bool = True,
        query: str | None = None,
    ) -> list[TranscriptLogOut]:
        self._validate_safe_id(profile_id, "PROFILE_NOT_FOUND", "Profile")
        prof_row = conn.execute(
            "SELECT id FROM profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()
        if prof_row is None:
            raise BiographerAppError(
                404,
                "PROFILE_NOT_FOUND",
                f"Profile '{profile_id}' was not found.",
            )

        if session_id is not None:
            self._validate_safe_id(session_id, "SESSION_NOT_FOUND", "Session")
            sess_row = conn.execute(
                "SELECT id, profile_id FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if sess_row is None or sess_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' was not found.",
                )

        if chapter_id is not None:
            self._validate_safe_id(chapter_id, "CHAPTER_NOT_FOUND", "Chapter")
            chap_row = conn.execute(
                "SELECT id, profile_id FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if chap_row is None or chap_row["profile_id"] != profile_id:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )

        clauses: list[str] = ["profile_id = ?"]
        params: list[Any] = [profile_id]

        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if chapter_id is not None:
            clauses.append("chapter_id = ?")
            params.append(chapter_id)
        if speaker is not None:
            clauses.append("speaker = ?")
            params.append(speaker)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if not include_interim:
            clauses.append("is_final = 1")

        sql = f"""
            SELECT *
            FROM transcript_logs
            WHERE {' AND '.join(clauses)}
            ORDER BY seq ASC
        """
        rows = conn.execute(sql, tuple(params)).fetchall()
        items = [self._row_to_transcript_log(row) for row in rows]

        if query is not None and query.strip():
            q_norm = unicodedata.normalize("NFC", query.strip()).casefold()
            items = [
                item
                for item in items
                if q_norm in unicodedata.normalize("NFC", item.raw_text).casefold()
            ]
        return items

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
        if limit < 1:
            raise BiographerAppError(
                422,
                "VALIDATION_ERROR",
                "limit must be at least 1.",
            )
        if offset < 0:
            raise BiographerAppError(
                422,
                "VALIDATION_ERROR",
                "offset must be non-negative.",
            )

        with closing(get_connection(self._config.db_path)) as conn:
            matching = self._query_logs_rows(
                conn,
                profile_id,
                session_id=session_id,
                chapter_id=chapter_id,
                speaker=speaker,
                source=source,
                event_type=event_type,
                include_interim=include_interim,
                query=query,
            )

        total_count = len(matching)
        sliced = matching[offset : offset + limit]
        return TranscriptLogListOut(
            profile_id=profile_id,
            session_id=session_id,
            total_count=total_count,
            logs=sliced,
        )

    def export_logs(
        self,
        profile_id: str,
        *,
        session_id: str | None = None,
        fmt: str = "jsonl",
        include_interim: bool = True,
    ) -> tuple[str, str, str]:
        fmt_norm = (fmt or "jsonl").strip().lower()
        if fmt_norm not in {"jsonl", "json"}:
            raise BiographerAppError(
                422,
                "INVALID_EXPORT_FORMAT",
                f"Unsupported export format '{fmt}'. Expected 'jsonl' or 'json'.",
            )

        with closing(get_connection(self._config.db_path)) as conn:
            logs = self._query_logs_rows(
                conn,
                profile_id,
                session_id=session_id,
                include_interim=include_interim,
            )

        if session_id is not None:
            filename = f"transcript_logs_{profile_id}_{session_id}.{fmt_norm}"
        else:
            filename = f"transcript_logs_{profile_id}.{fmt_norm}"

        if fmt_norm == "jsonl":
            media_type = "application/x-ndjson"
            lines = [
                json.dumps(
                    _sanitize_value(item.model_dump(mode="json")),
                    ensure_ascii=False,
                )
                for item in logs
            ]
            content = ("\n".join(lines) + "\n") if lines else ""
            return filename, media_type, content

        media_type = "application/json"
        payload = {
            "profile_id": profile_id,
            "session_id": session_id,
            "total_count": len(logs),
            "logs": [
                _sanitize_value(item.model_dump(mode="json")) for item in logs
            ],
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        return filename, media_type, content

    @staticmethod
    def _enriched_row_to_provenance(row: sqlite3.Row) -> ProvenanceRecordOut:
        resolved_audio_id = (
            row["audio_id"]
            or row["tl_audio_id"]
            or row["t_audio_id"]
            or row["a_audio_id"]
        )
        source_timestamp = (
            row["source_timestamp"]
            or row["tl_created_at"]
            or row["t_created_at"]
            or row["a_created_at"]
        )
        if source_timestamp is not None:
            source_timestamp = _normalize_utc_iso(source_timestamp)

        if row["source_timestamp_ms"] is not None:
            source_timestamp_ms: int | None = int(row["source_timestamp_ms"])
        elif row["tl_timestamp_ms"] is not None:
            source_timestamp_ms = int(row["tl_timestamp_ms"])
        else:
            source_timestamp_ms = _parse_utc_ms_safe(source_timestamp)

        raw_quote = (
            row["source_quote"]
            or row["t_text"]
            or row["a_note_text"]
            or row["a_selected_quote"]
            or ""
        )
        speaker = (
            row["tl_speaker"]
            or row["t_role"]
            or ("user" if row["annotation_id"] else None)
        )
        source = (
            row["tl_source"]
            or row["t_provider"]
            or ("annotation" if row["annotation_id"] else None)
        )
        return ProvenanceRecordOut(
            id=row["id"],
            profile_id=row["profile_id"],
            target_type=row["target_type"],
            target_id=row["target_id"],
            target_sub_index=(
                int(row["target_sub_index"])
                if row["target_sub_index"] is not None
                else None
            ),
            target_excerpt=redact_secrets(row["target_excerpt"] or ""),
            session_id=row["session_id"],
            session_number=(
                int(row["s_session_number"])
                if row["s_session_number"] is not None
                else None
            ),
            session_title=row["s_session_title"],
            turn_id=row["turn_id"],
            turn_index=(
                int(row["t_turn_index"]) if row["t_turn_index"] is not None else None
            ),
            annotation_id=row["annotation_id"],
            transcript_log_id=row["transcript_log_id"],
            log_seq=int(row["tl_seq"]) if row["tl_seq"] is not None else None,
            session_offset_ms=(
                int(row["tl_session_offset_ms"])
                if row["tl_session_offset_ms"] is not None
                else None
            ),
            speaker=speaker,
            source=source,
            audio_id=resolved_audio_id,
            audio_playback_url=(
                f"/api/v1/audio/{resolved_audio_id}" if resolved_audio_id else None
            ),
            source_kind=row["source_kind"],
            source_quote=redact_secrets(raw_quote),
            source_timestamp=source_timestamp,
            source_timestamp_ms=source_timestamp_ms,
            confidence=float(row["confidence"]),
            created_at=row["created_at"],
        )

    def _fetch_enriched_provenance(
        self,
        conn: sqlite3.Connection,
        where_sql: str,
        params: tuple[Any, ...],
        order_sql: str = "COALESCE(pl.source_timestamp_ms, 0) ASC, pl.created_at ASC, pl.id ASC",
    ) -> list[ProvenanceRecordOut]:
        sql = f"""
            SELECT
                pl.*,
                s.session_number AS s_session_number,
                s.title AS s_session_title,
                t.turn_index AS t_turn_index,
                t.role AS t_role,
                t.provider AS t_provider,
                t.audio_id AS t_audio_id,
                t.text AS t_text,
                t.created_at AS t_created_at,
                tl.seq AS tl_seq,
                tl.session_offset_ms AS tl_session_offset_ms,
                tl.speaker AS tl_speaker,
                tl.source AS tl_source,
                tl.audio_id AS tl_audio_id,
                tl.created_at AS tl_created_at,
                tl.timestamp_ms AS tl_timestamp_ms,
                a.audio_id AS a_audio_id,
                a.note_text AS a_note_text,
                a.selected_quote AS a_selected_quote,
                a.created_at AS a_created_at
            FROM provenance_links pl
            LEFT JOIN sessions s ON s.id = pl.session_id
            LEFT JOIN turns t ON t.id = pl.turn_id
            LEFT JOIN transcript_logs tl ON tl.id = pl.transcript_log_id
            LEFT JOIN annotations a ON a.id = pl.annotation_id
            WHERE {where_sql}
            ORDER BY {order_sql}
        """
        rows = conn.execute(sql, params).fetchall()
        return [self._enriched_row_to_provenance(row) for row in rows]

    def get_memory_provenance(
        self, profile_id: str, memory_item_id: str
    ) -> MemoryProvenanceOut:
        self._validate_safe_id(profile_id, "PROFILE_NOT_FOUND", "Profile")
        self._validate_safe_id(memory_item_id, "MEMORY_NOT_FOUND", "Memory item")

        with closing(get_connection(self._config.db_path)) as conn:
            prof_row = conn.execute(
                "SELECT id FROM profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if prof_row is None:
                raise BiographerAppError(
                    404,
                    "PROFILE_NOT_FOUND",
                    f"Profile '{profile_id}' was not found.",
                )

            mem_row = conn.execute(
                """
                SELECT id, profile_id, item_type, label, mention_count,
                       last_prompted_session_id, created_at
                FROM memory_items
                WHERE id = ? AND profile_id = ?
                """,
                (memory_item_id, profile_id),
            ).fetchone()
            if mem_row is None:
                raise BiographerAppError(
                    404,
                    "MEMORY_NOT_FOUND",
                    f"Memory item '{memory_item_id}' was not found.",
                )

            sources = self._fetch_enriched_provenance(
                conn,
                "pl.profile_id = ? AND pl.target_type = 'memory_item' AND pl.target_id = ?",
                (profile_id, memory_item_id),
            )

            # Pre-migration fallback if no provenance_links exist yet but last_prompted_session_id was recorded.
            if not sources and mem_row["last_prompted_session_id"]:
                sess_row = conn.execute(
                    """
                    SELECT id, session_number, title, created_at
                    FROM sessions
                    WHERE id = ? AND profile_id = ?
                    """,
                    (mem_row["last_prompted_session_id"], profile_id),
                ).fetchone()
                if sess_row is not None:
                    ts = _normalize_utc_iso(sess_row["created_at"])
                    sources = [
                        ProvenanceRecordOut(
                            id=f"legacy-memory-{memory_item_id}",
                            profile_id=profile_id,
                            target_type="memory_item",
                            target_id=memory_item_id,
                            target_excerpt=redact_secrets(mem_row["label"]),
                            session_id=sess_row["id"],
                            session_number=int(sess_row["session_number"]),
                            session_title=sess_row["title"],
                            transcript_log_id=None,
                            source_kind="legacy_session",
                            source_quote=redact_secrets(mem_row["label"]),
                            source_timestamp=ts,
                            source_timestamp_ms=_parse_utc_ms_safe(ts),
                            confidence=0.8,
                            created_at=mem_row["created_at"],
                        )
                    ]

        return MemoryProvenanceOut(
            profile_id=profile_id,
            memory_item_id=memory_item_id,
            label=redact_secrets(mem_row["label"]),
            item_type=mem_row["item_type"],
            mention_count=int(mem_row["mention_count"]),
            sources=sources,
        )

    def get_chapter_provenance(
        self, chapter_id: str, *, version: int | None = None
    ) -> ChapterProvenanceOut:
        self._validate_safe_id(chapter_id, "CHAPTER_NOT_FOUND", "Chapter")

        with closing(get_connection(self._config.db_path)) as conn:
            chap_row = conn.execute(
                """
                SELECT id, profile_id, title, current_version, current_revision_id
                FROM chapters
                WHERE id = ?
                """,
                (chapter_id,),
            ).fetchone()
            if chap_row is None:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )

            profile_id: str = chap_row["profile_id"]
            if version is not None:
                rev_row = conn.execute(
                    """
                    SELECT *
                    FROM chapter_revisions
                    WHERE chapter_id = ? AND version = ?
                    """,
                    (chapter_id, version),
                ).fetchone()
                if rev_row is None:
                    raise BiographerAppError(
                        404,
                        "REVISION_NOT_FOUND",
                        f"Revision version {version} for chapter '{chapter_id}' was not found.",
                    )
            else:
                rev_row = conn.execute(
                    "SELECT * FROM chapter_revisions WHERE id = ?",
                    (chap_row["current_revision_id"],),
                ).fetchone()
                if rev_row is None:
                    rev_row = conn.execute(
                        """
                        SELECT *
                        FROM chapter_revisions
                        WHERE chapter_id = ?
                        ORDER BY version DESC
                        LIMIT 1
                        """,
                        (chapter_id,),
                    ).fetchone()
                if rev_row is None:
                    raise BiographerAppError(
                        404,
                        "REVISION_NOT_FOUND",
                        f"No revisions found for chapter '{chapter_id}'.",
                    )

            revision_id: str = rev_row["id"]
            revision_version = int(rev_row["version"])

            revision_sources = self._fetch_enriched_provenance(
                conn,
                "pl.profile_id = ? AND pl.target_type = 'chapter_revision' AND pl.target_id = ?",
                (profile_id, revision_id),
            )

            # Pre-migration fallback: applied annotations on parent_revision_id when no provenance_links exist.
            if not revision_sources and rev_row["parent_revision_id"]:
                ann_rows = conn.execute(
                    """
                    SELECT id, audio_id, selected_quote, note_text, created_at
                    FROM annotations
                    WHERE profile_id = ?
                      AND chapter_id = ?
                      AND chapter_revision_id = ?
                      AND status = 'applied'
                    ORDER BY created_at ASC, id ASC
                    """,
                    (profile_id, chapter_id, rev_row["parent_revision_id"]),
                ).fetchall()
                for a_row in ann_rows:
                    ts = _normalize_utc_iso(a_row["created_at"])
                    a_audio = a_row["audio_id"]
                    revision_sources.append(
                        ProvenanceRecordOut(
                            id=f"legacy-ann-{a_row['id']}",
                            profile_id=profile_id,
                            target_type="chapter_revision",
                            target_id=revision_id,
                            target_excerpt=redact_secrets(
                                (a_row["selected_quote"] or "")[:160]
                            ),
                            annotation_id=a_row["id"],
                            transcript_log_id=None,
                            speaker="user",
                            source="annotation",
                            audio_id=a_audio,
                            audio_playback_url=(
                                f"/api/v1/audio/{a_audio}" if a_audio else None
                            ),
                            source_kind="annotation",
                            source_quote=redact_secrets(
                                a_row["note_text"] or a_row["selected_quote"] or ""
                            ),
                            source_timestamp=ts,
                            source_timestamp_ms=_parse_utc_ms_safe(ts),
                            confidence=1.0,
                            created_at=a_row["created_at"],
                        )
                    )

            # Story entry sources (live provenance_links + legacy pre-migration fallback via story_entries/turns).
            story_entry_sources = self._fetch_enriched_provenance(
                conn,
                """
                pl.profile_id = ?
                AND pl.target_type = 'story_entry'
                AND pl.target_id IN (
                    SELECT id FROM story_entries WHERE profile_id = ? AND chapter_id = ?
                )
                """,
                (profile_id, profile_id, chapter_id),
            )
            linked_story_ids = {rec.target_id for rec in story_entry_sources}
            legacy_story_rows = conn.execute(
                """
                SELECT
                    se.id AS se_id,
                    se.title AS se_title,
                    se.narrative_text AS se_narrative_text,
                    se.source_turn_id AS se_turn_id,
                    se.source_audio_id AS se_audio_id,
                    se.created_at AS se_created_at,
                    t.session_id AS t_session_id,
                    t.turn_index AS t_turn_index,
                    t.role AS t_role,
                    t.provider AS t_provider,
                    t.audio_id AS t_audio_id,
                    t.text AS t_text,
                    t.created_at AS t_created_at,
                    s.session_number AS s_session_number,
                    s.title AS s_session_title
                FROM story_entries se
                LEFT JOIN turns t ON t.id = se.source_turn_id
                LEFT JOIN sessions s ON s.id = t.session_id
                WHERE se.profile_id = ? AND se.chapter_id = ?
                ORDER BY COALESCE(se.year_start, 9999) ASC, se.created_at ASC, se.id ASC
                """,
                (profile_id, chapter_id),
            ).fetchall()
            for se_row in legacy_story_rows:
                se_id = se_row["se_id"]
                if se_id in linked_story_ids:
                    continue
                if se_row["se_turn_id"] is None and se_row["se_audio_id"] is None:
                    continue
                resolved_audio = se_row["se_audio_id"] or se_row["t_audio_id"]
                src_ts = se_row["t_created_at"] or se_row["se_created_at"]
                norm_ts = _normalize_utc_iso(src_ts) if src_ts else None
                quote = se_row["t_text"] or se_row["se_narrative_text"] or ""
                story_entry_sources.append(
                    ProvenanceRecordOut(
                        id=f"legacy-story-{se_id}",
                        profile_id=profile_id,
                        target_type="story_entry",
                        target_id=se_id,
                        target_excerpt=redact_secrets(
                            (se_row["se_title"] or se_row["se_narrative_text"] or "")[
                                :160
                            ]
                        ),
                        session_id=se_row["t_session_id"],
                        session_number=(
                            int(se_row["s_session_number"])
                            if se_row["s_session_number"] is not None
                            else None
                        ),
                        session_title=se_row["s_session_title"],
                        turn_id=se_row["se_turn_id"],
                        turn_index=(
                            int(se_row["t_turn_index"])
                            if se_row["t_turn_index"] is not None
                            else None
                        ),
                        transcript_log_id=None,
                        speaker=se_row["t_role"],
                        source=se_row["t_provider"] or "legacy",
                        audio_id=resolved_audio,
                        audio_playback_url=(
                            f"/api/v1/audio/{resolved_audio}"
                            if resolved_audio
                            else None
                        ),
                        source_kind="story_entry",
                        source_quote=redact_secrets(quote[:280]),
                        source_timestamp=norm_ts,
                        source_timestamp_ms=_parse_utc_ms_safe(norm_ts),
                        confidence=1.0,
                        created_at=se_row["se_created_at"],
                    )
                )

            para_links = self._fetch_enriched_provenance(
                conn,
                "pl.profile_id = ? AND pl.target_type = 'chapter_paragraph' AND pl.target_id = ?",
                (profile_id, revision_id),
                order_sql="COALESCE(pl.target_sub_index, 0) ASC, COALESCE(pl.source_timestamp_ms, 0) ASC, pl.created_at ASC, pl.id ASC",
            )
            para_map: dict[int, list[ProvenanceRecordOut]] = {}
            for rec in para_links:
                if rec.target_sub_index is not None:
                    para_map.setdefault(rec.target_sub_index, []).append(rec)

            nfc_content = unicodedata.normalize("NFC", rev_row["content"] or "")
            para_texts = [p for p in nfc_content.split("\n\n") if p.strip()]
            paragraphs: list[ParagraphProvenanceOut] = []
            for idx, para_text in enumerate(para_texts):
                paragraphs.append(
                    ParagraphProvenanceOut(
                        paragraph_index=idx,
                        paragraph_excerpt=redact_secrets(para_text[:160]),
                        sources=para_map.get(idx, []),
                    )
                )

            total_links = (
                len(revision_sources)
                + len(story_entry_sources)
                + sum(len(p.sources) for p in paragraphs)
            )

        return ChapterProvenanceOut(
            profile_id=profile_id,
            chapter_id=chapter_id,
            chapter_title=redact_secrets(chap_row["title"]),
            revision_id=revision_id,
            version=revision_version,
            total_links=total_links,
            revision_sources=revision_sources,
            story_entry_sources=story_entry_sources,
            paragraphs=paragraphs,
        )

    def get_profile_provenance(
        self, profile_id: str
    ) -> ProfileProvenanceSummaryOut:
        self._validate_safe_id(profile_id, "PROFILE_NOT_FOUND", "Profile")

        with closing(get_connection(self._config.db_path)) as conn:
            prof_row = conn.execute(
                "SELECT id FROM profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if prof_row is None:
                raise BiographerAppError(
                    404,
                    "PROFILE_NOT_FOUND",
                    f"Profile '{profile_id}' was not found.",
                )

            log_stats = conn.execute(
                """
                SELECT COUNT(*) AS total_cnt,
                       COALESCE(SUM(CASE WHEN is_final = 1 THEN 1 ELSE 0 END), 0) AS final_cnt
                FROM transcript_logs
                WHERE profile_id = ?
                """,
                (profile_id,),
            ).fetchone()

            latest_row = conn.execute(
                """
                SELECT created_at, timestamp_ms
                FROM transcript_logs
                WHERE profile_id = ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (profile_id,),
            ).fetchone()

            session_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM sessions WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()["cnt"]
            )
            mem_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM memory_items WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()["cnt"]
            )
            mem_prov_cnt = int(
                conn.execute(
                    """
                    SELECT COUNT(DISTINCT pl.target_id) AS cnt
                    FROM provenance_links pl
                    INNER JOIN memory_items m
                        ON m.id = pl.target_id AND m.profile_id = pl.profile_id
                    WHERE pl.profile_id = ? AND pl.target_type = 'memory_item'
                    """,
                    (profile_id,),
                ).fetchone()["cnt"]
            )
            story_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM story_entries WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()["cnt"]
            )
            story_prov_cnt = int(
                conn.execute(
                    """
                    SELECT COUNT(DISTINCT se.id) AS cnt
                    FROM story_entries se
                    LEFT JOIN provenance_links pl
                        ON pl.profile_id = se.profile_id
                       AND pl.target_type = 'story_entry'
                       AND pl.target_id = se.id
                    WHERE se.profile_id = ?
                      AND (
                          pl.id IS NOT NULL
                          OR se.source_turn_id IS NOT NULL
                          OR se.source_audio_id IS NOT NULL
                      )
                    """,
                    (profile_id,),
                ).fetchone()["cnt"]
            )
            chapter_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM chapters WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()["cnt"]
            )
            para_prov_cnt = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM (
                        SELECT DISTINCT pl.target_id, pl.target_sub_index
                        FROM provenance_links pl
                        INNER JOIN chapters c
                            ON c.profile_id = pl.profile_id
                           AND c.current_revision_id = pl.target_id
                        WHERE pl.profile_id = ?
                          AND pl.target_type = 'chapter_paragraph'
                          AND pl.target_sub_index IS NOT NULL
                    )
                    """,
                    (profile_id,),
                ).fetchone()["cnt"]
            )
            prov_link_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM provenance_links WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()["cnt"]
            )

        return ProfileProvenanceSummaryOut(
            profile_id=profile_id,
            transcript_log_count=int(log_stats["total_cnt"]),
            final_log_count=int(log_stats["final_cnt"]),
            session_count=session_cnt,
            memory_item_count=mem_cnt,
            memory_items_with_provenance=mem_prov_cnt,
            story_entry_count=story_cnt,
            story_entries_with_provenance=story_prov_cnt,
            chapter_count=chapter_cnt,
            chapter_paragraphs_with_provenance=para_prov_cnt,
            provenance_link_count=prov_link_cnt,
            latest_log_timestamp=latest_row["created_at"] if latest_row else None,
            latest_log_timestamp_ms=(
                int(latest_row["timestamp_ms"]) if latest_row else None
            ),
        )
