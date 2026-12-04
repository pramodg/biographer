"""Full-duplex WebSocket live conversation & barge-in orchestrator (M3-live-session)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
import threading
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from app.db.schema import begin_immediate, get_connection

from app.config import (
    DEFAULT_LIVE_MODELS,
    DEFAULT_LIVE_VOICES,
    DEFAULT_PROVIDER_MODELS,
    AppConfig,
    is_masked_hint,
    redact_secrets,
    resolve_env_key,
)
from app.schemas.api import (
    AffectTag,
    BiographerAppError,
    InteractionMode,
    LanguageMode,
    LifeEra,
    MemoryItemOut,
    ProviderName,
    SessionOut,
    SessionPauseOut,
    SessionPauseRequest,
    SessionResumeRequest,
    TranscriptStatus,
    TurnOut,
)
from app.schemas.live import (
    LiveBargeInPayload,
    LiveInputCommitPayload,
    LivePausePayload,
    LivePingPayload,
    LiveResumePayload,
    LiveSessionConfigPayload,
    LiveSessionStartPayload,
    LiveTextInputPayload,
    LiveUserTranscriptPayload,
    build_assistant_interrupted_event,
    build_assistant_speak_event,
    build_assistant_transcript_event,
    build_audio_output_delta_event,
    build_audio_output_done_event,
    build_error_event,
    build_live_state_event,
    build_pong_event,
    build_session_paused_event,
    build_session_ready_event,
    build_session_resumed_event,
    build_turn_committed_event,
    build_user_transcript_event,
    parse_live_client_event,
)
from app.services.biographer import (
    _BLOCKED_WEAK_TOKENS,
    _KEYWORD_STOPWORDS,
    _TOKEN_RE,
    LocalBiographerEngine,
    _pick_non_repeating,
)
from app.services.interfaces import (
    AudioServiceProtocol,
    BiographerEngineProtocol,
    LanguageServiceProtocol,
    LiveUpstreamConnection,
    LiveUpstreamTransport,
    MemoryServiceProtocol,
    StoreProtocol,
    TranscriptLogServiceProtocol,
)
from app.services.live_providers import (
    DefaultLiveUpstreamTransport,
    GeminiLiveAdapter,
    OpenAIRealtimeAdapter,
    create_live_provider_adapter,
)
from app.services.transcript_logs import TranscriptLogService

if TYPE_CHECKING:
    from app.services.interfaces import StoredSettingsSecret

logger = logging.getLogger("app.services.live_session")

_LOG_FLUSH_SENTINEL = object()
_LOG_STOP_SENTINEL = object()

_FORBIDDEN_QUERY_PARAMS: frozenset[str] = frozenset(
    {"key", "api_key", "apikey", "token", "access_token"}
)
_MAX_CANCELLED_RESPONSE_IDS = 256
_LOCAL_INPUT_SAMPLE_RATE = 16000
_LOCAL_OUTPUT_SAMPLE_RATE = 24000
_LOCAL_MIN_UTTERANCE_MS = 320
_LOCAL_CHUNK_MS = 120
_LOCAL_CHUNK_INTERVAL_SEC = 0.06
_ALL_LIFE_ERAS: tuple[LifeEra, ...] = (
    "bachpan",
    "youth",
    "career",
    "family",
    "milestones",
    "reflections",
)
_ENGLISH_ERA_TOPICS: dict[LifeEra, str] = {
    "bachpan": "your early childhood and family roots",
    "youth": "your school, college, or early youth years",
    "career": "your work, career, and daily responsibilities",
    "family": "family life, marriage, or raising children",
    "milestones": "major turning points and proud milestones",
    "reflections": "the life lessons and reflections you hold dearest today",
}


def _build_wav_bytes(
    pcm_bytes: bytes, *, sample_rate: int = 16000, channels: int = 1
) -> bytes:
    """Wrap mono 16-bit LE PCM bytes in a valid 44-byte RIFF/WAVE header."""
    even_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    payload = pcm_bytes[:even_len]
    data_size = len(payload)
    byte_rate = sample_rate * channels * 2
    block_align = channels * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        16,
        b"data",
        data_size,
    )
    return header + payload


def _synthesize_warm_pcm24k_chunks(
    text: str,
    *,
    affect_tag: AffectTag = "neutral_detail",
    chunk_ms: int = _LOCAL_CHUNK_MS,
) -> list[bytes]:
    """Emit >= 800ms of silent all-zero 24kHz PCM16 timing frames for zero-TTS fallback."""
    _ = affect_tag
    min_chunks = 8  # 8 * 120ms = 960ms (>= 800ms and >= 4 chunks)
    max_chunks = 12  # up to 1440ms
    estimated_chunks = 8 + min(4, len(text.strip()) // 60)
    num_chunks = max(min_chunks, min(max_chunks, estimated_chunks))

    samples_per_chunk = int(_LOCAL_OUTPUT_SAMPLE_RATE * chunk_ms / 1000)
    bytes_per_chunk = samples_per_chunk * 2
    zero_chunk = b"\x00" * bytes_per_chunk
    return [zero_chunk for _ in range(num_chunks)]


@dataclass(slots=True)
class _ActivePlaybackSpec:
    response_id: str
    task: asyncio.Task[None] | None = None
    commit_on_finish: bool = False
    delivered_output: bool = False
    committed: bool = False
    user_text: str = ""
    audio_id: str | None = None
    transcript_status: TranscriptStatus = "none"
    assistant_text: str = ""
    language_mode: LanguageMode = "hinglish"
    provider: ProviderName = "local"
    model: str | None = None


@dataclass(slots=True)
class _PendingUserTurn:
    text: str = ""
    audio_id: str | None = None
    transcript_status: TranscriptStatus = "none"

    def has_content(self) -> bool:
        return bool(self.text.strip() or self.audio_id)

    def append_text(self, text: str, transcript_status: TranscriptStatus) -> None:
        clean = text.strip()
        if not clean:
            return
        if self.text:
            self.text = f"{self.text} {clean}".strip()
        else:
            self.text = clean
        if transcript_status != "none":
            self.transcript_status = transcript_status

    def clear(self) -> None:
        self.text = ""
        self.audio_id = None
        self.transcript_status = "none"


@dataclass
class _LiveSessionRuntime:
    session_id: str
    profile_id: str
    websocket: WebSocket
    loop: asyncio.AbstractEventLoop
    interaction_mode: InteractionMode
    language_mode: LanguageMode
    provider: ProviderName
    model: str | None
    voice: str | None
    has_tts_voices: bool
    session_status: str
    extra_secrets: tuple[str, ...]
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    commit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    disconnected: bool = False

    # Active playback & response fencing
    active_playback: _ActivePlaybackSpec | None = None
    active_cloud_response_id: str | None = None
    cancelling_cloud_response_id: str | None = None
    latest_response_id: str | None = None
    cancelled_response_ids: set[str] = field(default_factory=set)
    cancelled_order: deque[str] = field(default_factory=deque)
    committed_cloud_response_ids: set[str] = field(default_factory=set)
    response_seq: int = 0

    # Local audio buffering
    pcm_buffer: bytearray = field(default_factory=bytearray)
    final_captions: list[str] = field(default_factory=list)
    interim_caption: str = ""

    # Cloud relay state
    adapter: GeminiLiveAdapter | OpenAIRealtimeAdapter | None = None
    upstream_conn: LiveUpstreamConnection | None = None
    resolved_api_key: str | None = None
    resolved_base_url: str | None = None
    cloud_reader_task: asyncio.Task[None] | None = None
    pending_user: _PendingUserTurn = field(default_factory=_PendingUserTurn)
    cloud_user_transcript_buf: str = ""
    cloud_assistant_transcript_buf: str = ""
    cloud_sent_audio_delta: bool = False
    system_instructions: str = ""
    on_external_pause: Callable[[SessionPauseOut], None] | None = None
    background_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    shutdown_event: asyncio.Event = field(default_factory=asyncio.Event)
    log_queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    log_worker_task: asyncio.Task[None] | None = None
    log_worker_stopped: bool = False

    async def flush_logs(self, timeout: float = 2.0) -> None:
        """Wait up to timeout seconds for all previously queued raw WS logs to persist."""
        worker = self.log_worker_task
        if worker is None or worker.done() or self.log_worker_stopped:
            return
        loop = asyncio.get_running_loop()
        ack: asyncio.Future[None] = loop.create_future()
        self.log_queue.put_nowait((_LOG_FLUSH_SENTINEL, ack))
        try:
            await asyncio.wait_for(ack, timeout=max(0.05, float(timeout)))
        except asyncio.TimeoutError:
            logger.warning(
                "Timed out flushing live transcript logs for session %s",
                self.session_id,
            )

    def next_response_id(self, preferred: str | None = None) -> str:
        self.response_seq += 1
        if (
            preferred
            and preferred not in self.cancelled_response_ids
            and preferred not in self.committed_cloud_response_ids
            and preferred != self.active_cloud_response_id
            and preferred != self.cancelling_cloud_response_id
        ):
            chosen = preferred
        else:
            chosen = f"resp-{self.response_seq}-{uuid.uuid4().hex[:8]}"
        self.latest_response_id = chosen
        return chosen

    def record_cancelled_response(self, response_id: str | None) -> None:
        if not response_id or response_id in self.cancelled_response_ids:
            return
        self.cancelled_response_ids.add(response_id)
        self.cancelled_order.append(response_id)
        while len(self.cancelled_order) > _MAX_CANCELLED_RESPONSE_IDS:
            oldest = self.cancelled_order.popleft()
            self.cancelled_response_ids.discard(oldest)


@dataclass(slots=True, eq=False)
class _ActiveConnectionHandle:
    loop: asyncio.AbstractEventLoop
    pause_callback: Callable[[SessionPauseOut], None]


class LiveSessionService:
    """Coordinates client WS frames, barge-in fencing, local PCM fallback, and cloud live adapters."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: StoreProtocol,
        audio: AudioServiceProtocol,
        language: LanguageServiceProtocol,
        memory: MemoryServiceProtocol,
        biographer: BiographerEngineProtocol,
        transport: LiveUpstreamTransport | None = None,
        transcript_logs: TranscriptLogServiceProtocol | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.audio = audio
        self.language = language
        self.memory = memory
        self.biographer = biographer
        self.transport = transport
        self.transcript_logs: TranscriptLogServiceProtocol = (
            transcript_logs
            if transcript_logs is not None
            else TranscriptLogService(config=config, language=language)
        )
        self._local_engine = LocalBiographerEngine(language=language)
        self._registry_lock = threading.RLock()
        self._active_connections: dict[str, set[_ActiveConnectionHandle]] = {}

    def _enqueue_ws_log(
        self,
        runtime: _LiveSessionRuntime,
        *,
        speaker: str,
        source: str,
        event_type: str,
        raw_text: str = "",
        is_final: bool = True,
        language: str | None = None,
        audio_id: str | None = None,
        turn_id: str | None = None,
        response_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if runtime.log_worker_stopped:
            return
        payload = {
            "profile_id": runtime.profile_id,
            "session_id": runtime.session_id,
            "speaker": speaker,
            "source": source,
            "event_type": event_type,
            "raw_text": raw_text,
            "is_final": is_final,
            "language": language or runtime.language_mode or "hinglish",
            "audio_id": audio_id,
            "turn_id": turn_id,
            "response_id": response_id,
            "metadata": metadata,
        }
        runtime.log_queue.put_nowait(payload)

    async def _log_writer_loop(self, runtime: _LiveSessionRuntime) -> None:
        try:
            while True:
                item = await runtime.log_queue.get()
                try:
                    if item is _LOG_STOP_SENTINEL:
                        return
                    if (
                        isinstance(item, tuple)
                        and len(item) == 2
                        and item[0] is _LOG_FLUSH_SENTINEL
                    ):
                        ack = item[1]
                        if isinstance(ack, asyncio.Future) and not ack.done():
                            ack.set_result(None)
                        continue
                    if isinstance(item, dict):
                        try:
                            await asyncio.to_thread(
                                self.transcript_logs.append_log,
                                **item,
                            )
                        except Exception as exc:
                            safe_msg = redact_secrets(
                                f"Live WS transcript log write error: {exc}",
                                runtime.extra_secrets,
                            )
                            logger.warning("%s", safe_msg)
                finally:
                    runtime.log_queue.task_done()
        finally:
            while not runtime.log_queue.empty():
                try:
                    leftover = runtime.log_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                try:
                    if (
                        isinstance(leftover, tuple)
                        and len(leftover) == 2
                        and leftover[0] is _LOG_FLUSH_SENTINEL
                    ):
                        ack = leftover[1]
                        if isinstance(ack, asyncio.Future) and not ack.done():
                            ack.set_result(None)
                finally:
                    runtime.log_queue.task_done()

    async def _stop_log_worker(
        self, runtime: _LiveSessionRuntime, *, timeout: float = 2.0
    ) -> None:
        worker = runtime.log_worker_task
        if worker is None:
            runtime.log_worker_stopped = True
            return
        runtime.log_worker_stopped = True
        if not worker.done():
            runtime.log_queue.put_nowait(_LOG_STOP_SENTINEL)
            try:
                await asyncio.wait_for(worker, timeout=max(0.05, float(timeout)))
            except asyncio.TimeoutError:
                logger.warning(
                    "Timed out stopping live log worker for session %s",
                    runtime.session_id,
                )
                worker.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await worker
        runtime.log_worker_task = None

    def _register_handle(
        self, session_id: str, handle: _ActiveConnectionHandle
    ) -> None:
        with self._registry_lock:
            bucket = self._active_connections.setdefault(session_id, set())
            bucket.add(handle)

    def _unregister_handle(
        self, session_id: str, handle: _ActiveConnectionHandle
    ) -> None:
        with self._registry_lock:
            bucket = self._active_connections.get(session_id)
            if not bucket:
                return
            bucket.discard(handle)
            if not bucket:
                self._active_connections.pop(session_id, None)

    def notify_session_paused(
        self, session_id: str, pause_out: SessionPauseOut
    ) -> None:
        """Cancel active WS playback/upstream tasks and notify clients when REST /pause fires."""
        with self._registry_lock:
            handles = list(self._active_connections.get(session_id, ()))
        for handle in handles:
            try:
                if not handle.loop.is_closed():
                    handle.loop.call_soon_threadsafe(handle.pause_callback, pause_out)
            except RuntimeError:
                pass

    @staticmethod
    def _has_forbidden_query_secret(websocket: WebSocket) -> bool:
        return any(
            key.strip().lower() in _FORBIDDEN_QUERY_PARAMS
            for key in websocket.query_params.keys()
        )

    @staticmethod
    def _collect_extra_secrets(
        *,
        ephemeral_api_key: str | None = None,
        stored_api_key: str | None = None,
        resolved_api_key: str | None = None,
    ) -> tuple[str, ...]:
        secrets: list[str] = []
        seen: set[str] = set()
        for candidate in (ephemeral_api_key, stored_api_key, resolved_api_key):
            if not isinstance(candidate, str):
                continue
            cleaned = candidate.strip()
            if len(cleaned) >= 4 and not is_masked_hint(cleaned) and cleaned not in seen:
                seen.add(cleaned)
                secrets.append(cleaned)
        return tuple(secrets)

    def _build_blocked_memory_filter(
        self, memories: list[MemoryItemOut]
    ) -> tuple[set[str], set[str], set[str]]:
        blocked_keys: set[str] = set()
        blocked_exact_forms: set[str] = set()
        blocked_tokens: set[str] = set()

        for mem in memories:
            if mem.status not in ("deferred", "resolved", "archived"):
                continue
            if mem.canonical_key:
                blocked_keys.add(mem.canonical_key.strip().casefold())
            strong_tokens: set[str] = set()
            weak_tokens: set[str] = set()
            forms = [mem.label, *mem.aliases, mem.canonical_key.replace("_", " ")]
            for form in forms:
                nfc_form = self.language.normalize_nfc(form).strip()
                if not nfc_form:
                    continue
                blocked_exact_forms.add(nfc_form.casefold())
                cand_tokens = set(_TOKEN_RE.findall(nfc_form))
                cand_tokens.update(self.language.build_search_aliases(nfc_form).split())
                for tok in cand_tokens:
                    low = tok.casefold()
                    if low in _KEYWORD_STOPWORDS:
                        continue
                    if len(low) < 3 and (low.isascii() or len(low) < 2):
                        continue
                    if low in _BLOCKED_WEAK_TOKENS:
                        weak_tokens.add(low)
                    else:
                        strong_tokens.add(low)
            blocked_tokens.update(strong_tokens if strong_tokens else weak_tokens)

        return blocked_keys, blocked_exact_forms, blocked_tokens

    def _text_mentions_blocked(
        self,
        text: str | None,
        blocked_keys: set[str],
        blocked_exact_forms: set[str],
        blocked_tokens: set[str],
    ) -> bool:
        if not text:
            return False
        nfc = self.language.normalize_nfc(text).strip()
        if not nfc:
            return False
        fold = nfc.casefold()
        if fold in blocked_exact_forms or fold in blocked_keys:
            return True
        normalized = nfc.replace("_", " ")
        tokens: set[str] = {t.casefold() for t in _TOKEN_RE.findall(normalized)}
        tokens.update(
            t.casefold() for t in self.language.build_search_aliases(normalized).split()
        )
        return bool(tokens & blocked_tokens)

    def _is_memory_blocked(
        self,
        mem: MemoryItemOut,
        blocked_keys: set[str],
        blocked_exact_forms: set[str],
        blocked_tokens: set[str],
    ) -> bool:
        if mem.status in ("deferred", "resolved", "archived"):
            return True
        if mem.canonical_key and mem.canonical_key.strip().casefold() in blocked_keys:
            return True
        if self._text_mentions_blocked(
            mem.label, blocked_keys, blocked_exact_forms, blocked_tokens
        ):
            return True
        return any(
            self._text_mentions_blocked(
                alias, blocked_keys, blocked_exact_forms, blocked_tokens
            )
            for alias in mem.aliases
        )

    def _filter_unexplored_eras(
        self,
        candidate_eras: list[LifeEra] | None,
        memories: list[MemoryItemOut],
        *,
        chapter_eras: set[LifeEra] | None = None,
    ) -> list[LifeEra]:
        """Compute blocked-safe unexplored eras excluding all covered and deferred/resolved/archived eras (INV-6)."""
        blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
            memories
        )
        covered_or_blocked_eras: set[LifeEra] = {
            m.era for m in memories if m.era in _ALL_LIFE_ERAS
        }
        if chapter_eras:
            covered_or_blocked_eras.update(
                e for e in chapter_eras if e in _ALL_LIFE_ERAS
            )

        source: list[LifeEra] = (
            list(candidate_eras) if candidate_eras is not None else list(_ALL_LIFE_ERAS)
        )
        safe: list[LifeEra] = []
        seen: set[LifeEra] = set()
        for era in source:
            if era not in _ALL_LIFE_ERAS or era in seen:
                continue
            if era in covered_or_blocked_eras:
                continue
            if self._text_mentions_blocked(
                era, blocked_keys, blocked_exact, blocked_tokens
            ):
                continue
            seen.add(era)
            safe.append(era)
        return safe

    def _resolve_unexplored_eras_sync(
        self,
        profile_id: str,
        memories: list[MemoryItemOut],
    ) -> list[LifeEra]:
        """Safely resolve unexplored eras via MemoryService.plan_next_session with chapters+memories fallback."""
        chapter_eras: set[LifeEra] = set()
        try:
            with closing(get_connection(self.config.db_path)) as conn:
                rows = conn.execute(
                    "SELECT DISTINCT era FROM chapters WHERE profile_id = ?",
                    (profile_id,),
                ).fetchall()
                for row in rows:
                    era_val = row["era"]
                    if era_val in _ALL_LIFE_ERAS:
                        chapter_eras.add(era_val)
        except Exception:
            pass

        plan_unexplored: list[LifeEra] = []
        plan_fn = getattr(self.memory, "plan_next_session", None)
        if callable(plan_fn):
            try:
                plan = plan_fn(profile_id)
                raw_eras = getattr(plan, "unexplored_eras", None)
                if isinstance(raw_eras, list):
                    plan_unexplored = [e for e in raw_eras if e in _ALL_LIFE_ERAS]
            except Exception:
                plan_unexplored = []

        if plan_unexplored:
            return self._filter_unexplored_eras(
                plan_unexplored, memories, chapter_eras=chapter_eras
            )
        return self._filter_unexplored_eras(
            None, memories, chapter_eras=chapter_eras
        )

    def _build_live_system_instructions(
        self,
        *,
        session: SessionOut,
        requested_lang: LanguageMode,
        memories: list[MemoryItemOut],
        turns: list[TurnOut],
        unexplored_eras: list[LifeEra] | None = None,
    ) -> str:
        """Build culturally attuned live system instructions excluding deferred/resolved/archived topics (INV-6)."""
        blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
            memories
        )

        active_anchors = [
            f"{m.item_type}: {m.label}"
            for m in memories
            if m.status in ("active", "explored")
            and not self._is_memory_blocked(m, blocked_keys, blocked_exact, blocked_tokens)
        ][:8]

        excluded_labels: list[str] = []
        seen_excluded: set[str] = set()
        for mem in memories:
            if mem.status in ("deferred", "resolved", "archived"):
                label_clean = self.language.normalize_nfc(mem.label).strip()
                if label_clean and label_clean.casefold() not in seen_excluded:
                    seen_excluded.add(label_clean.casefold())
                    excluded_labels.append(label_clean)

        latest_affect: AffectTag = "neutral_detail"
        for turn in reversed(turns):
            if turn.role == "user" and turn.text.strip():
                latest_affect = turn.affect_tag
                break
        else:
            if turns:
                latest_affect = turns[-1].affect_tag

        has_user_turn = any(t.role == "user" and t.text.strip() for t in turns)
        if latest_affect != "grief_loss" and (
            not has_user_turn or latest_affect == "neutral_detail"
        ):
            for mem in memories:
                if (
                    mem.status in ("active", "explored")
                    and mem.emotional_valence in ("tender_grief", "grief_loss")
                    and not self._is_memory_blocked(
                        mem, blocked_keys, blocked_exact, blocked_tokens
                    )
                ):
                    latest_affect = "grief_loss"
                    break

        lang_guidance_map: dict[str, str] = {
            "hindi": (
                "Respond in warm, natural Devanagari Hindi. "
                "If the user switches mid-conversation to pure English or Romanized Hinglish, "
                "smoothly mirror their language while maintaining gentle warmth."
            ),
            "hinglish": (
                "Respond in warm, natural Romanized Hinglish. "
                "If the user switches mid-conversation to pure English or Devanagari Hindi, "
                "smoothly mirror their language while maintaining gentle warmth."
            ),
            "english": (
                "Respond in warm, natural, empathetic English. "
                "If the user switches mid-conversation to Devanagari Hindi or Hinglish, "
                "smoothly mirror their language while maintaining gentle warmth."
            ),
            "auto": (
                "Match the user's language and script smoothly "
                "(English, Hinglish, Devanagari Hindi, or code-mixed)."
            ),
        }
        norm_lang = (requested_lang or "hinglish").strip().lower()
        lang_guidance = lang_guidance_map.get(norm_lang, lang_guidance_map["hinglish"])

        affect_guidance_map: dict[str, str] = {
            "grief_loss": (
                "The user is sharing grief or loss. Offer tender condolence, gentle pacing, and "
                "ZERO celebratory or upbeat phrasing."
            ),
            "hesitant_skip": (
                "The user wants to skip or defer a sensitive topic. Respect the boundary immediately "
                "without probing further, and gently pivot to an unrelated topic."
            ),
            "struggle_conflict": (
                "The user is describing hardship or struggle. Validate their resilience warmly without minimizing."
            ),
            "pride_milestone": (
                "The user is sharing a proud milestone. Appreciate it warmly in respectful 'aap' register."
            ),
            "nostalgia_warm": (
                "The user is sharing a warm memory. Reflect sensory/emotional details and ask one focused follow-up."
            ),
            "neutral_detail": (
                "Acknowledge concrete details warmly and ask one focused, curious follow-up question."
            ),
        }
        affect_guidance = affect_guidance_map.get(
            latest_affect, affect_guidance_map["neutral_detail"]
        )

        safe_unexplored = self._filter_unexplored_eras(unexplored_eras, memories)

        lines = [
            "You are an empathetic, culturally attuned Indian life biographer.",
            "ALWAYS use respectful 'aap' honorific register (never 'tum' or 'tu').",
            lang_guidance,
            affect_guidance,
            f"Current session goal: {session.session_goal}",
        ]
        if session.session_number == 1:
            lines.append(
                "Session 1 introductory arc: warmly welcome the storyteller, briefly orient them on how this relaxed life-book conversation works, "
                "and guide early turns from introduction and family roots toward household life and formative people (always prioritizing grief or skip boundaries and anchoring on concrete details shared)."
            )
        elif safe_unexplored:
            lines.append(
                f"Session {session.session_number} progression: deepen prior-session threads with concrete follow-ups without repeating earlier questions, "
                f"and gently bridge into unexplored life eras ({', '.join(safe_unexplored[:3])}) when natural."
            )
        else:
            lines.append(
                f"Session {session.session_number} progression: deepen prior-session threads with fresh, specific follow-ups without repeating earlier questions."
            )
        lines.append(
            "Keep replies concise (2-4 sentences) ending with at most one gentle question, never repeating earlier questions."
        )
        if active_anchors:
            lines.append("Known profile memories: " + "; ".join(active_anchors))
        if excluded_labels:
            lines.append(
                "DO NOT bring up, mention, or ask about these deferred, resolved, or archived topics: "
                + "; ".join(excluded_labels)
            )
        return "\n".join(lines)

    async def _send_json(
        self,
        websocket: WebSocket,
        payload: dict[str, Any],
        *,
        send_lock: asyncio.Lock | None = None,
        runtime: _LiveSessionRuntime | None = None,
    ) -> bool:
        if runtime is not None and runtime.disconnected:
            return False
        lock = send_lock or (runtime.send_lock if runtime is not None else None)
        try:
            if lock is not None:
                async with lock:
                    if runtime is not None and runtime.disconnected:
                        return False
                    await websocket.send_json(payload)
            else:
                await websocket.send_json(payload)
            return True
        except (WebSocketDisconnect, RuntimeError, OSError):
            if runtime is not None:
                runtime.disconnected = True
            return False

    async def _close_ws(
        self,
        websocket: WebSocket,
        *,
        code: int = 1000,
        reason: str = "",
        runtime: _LiveSessionRuntime | None = None,
    ) -> None:
        if runtime is not None and runtime.disconnected:
            return
        try:
            await websocket.close(code=code, reason=reason)
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        if runtime is not None:
            runtime.disconnected = True
            runtime.shutdown_event.set()

    def _load_session_bootstrap_sync(
        self,
        session_id: str,
        start: LiveSessionStartPayload,
    ) -> dict[str, Any]:
        """Run all Store/Memory/Biographer bootstrap queries inside worker thread (DP-4)."""
        detail = self.biographer.get_session_detail(session_id)
        session = detail.session
        if session.profile_id != start.profile_id:
            raise BiographerAppError(
                404,
                "SESSION_NOT_FOUND",
                f"Session '{session_id}' was not found.",
            )
        profile = self.store.get_profile(start.profile_id)
        stored = self.store.get_settings_with_secret(start.profile_id)
        memories = self.memory.list_memories(start.profile_id)
        unexplored_eras = self._resolve_unexplored_eras_sync(start.profile_id, memories)
        return {
            "session": session,
            "turns": detail.turns,
            "profile": profile,
            "stored": stored,
            "memories": memories,
            "unexplored_eras": unexplored_eras,
        }

    @staticmethod
    def _anchor_phrase_english(
        anchors: dict[str, Any], *, include_cue: bool = True
    ) -> str:
        bits: list[str] = []
        if anchors["year"]:
            bits.append(anchors["year"])
        elif anchors["era"]:
            bits.append(
                LocalBiographerEngine._localize_era_anchor(anchors["era"], "english")
            )
        if anchors["place"]:
            bits.append(anchors["place"])
        if anchors["person"]:
            bits.append(anchors["person"])
        if include_cue and anchors["cue"]:
            bits.append(anchors["cue"])
        elif anchors.get("theme") and len(bits) < 2:
            bits.append(anchors["theme"])
        elif anchors["keyword"] and len(bits) < 2:
            bits.append(anchors["keyword"])

        if not bits:
            return "this memory"
        if len(bits) == 1:
            return bits[0]
        if len(bits) == 2:
            return f"{bits[0]} and {bits[1]}"
        return f"{bits[0]}, {bits[1]}, and {bits[2]}"

    @staticmethod
    def _compose_english_audio_only_reply(
        *,
        prior_assistant_texts: list[str],
        session_turn_count: int,
    ) -> str:
        candidates = [
            (
                "Your voice note has been saved safely. In offline local mode, "
                "audio transcripts are never fabricated automatically — you can add a brief "
                "caption below whenever you wish, or simply share the next memory in your story."
            ),
            (
                "Thank you, your audio recording is stored safely. Local mode does not invent "
                "words without transcription — please feel free to write a short note with it, "
                "or continue telling us about this moment in your own words."
            ),
            (
                "Your recording is saved securely. Whenever you feel ready, you can type a quick "
                "caption or tell us about another memory from your family history."
            ),
        ]
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=session_turn_count,
        )

    def _compose_english_live_reply(
        self,
        *,
        user_text: str,
        affect_tag: AffectTag,
        extracted_memories: list[MemoryItemOut],
        all_memories: list[MemoryItemOut],
        prior_turns: list[TurnOut],
        session: SessionOut | None = None,
        unexplored_eras: list[LifeEra] | None = None,
    ) -> str:
        prior_assistant_texts = [t.text for t in prior_turns if t.role == "assistant"]
        turn_count = len(prior_turns)
        user_turn_num = sum(1 for t in prior_turns if t.role == "user") + 1
        anchors = self._local_engine._collect_anchors(
            user_text=user_text,
            extracted_memories=extracted_memories,
            all_memories=all_memories,
            reply_style="english",
        )

        if affect_tag == "grief_loss":
            person = anchors["person"]
            place = anchors["place"]
            subj = f"losing {person}" if person else "this loss"
            place_note = f" from that time in {place}" if place else ""
            candidates = [
                (
                    f"I am deeply sorry for your loss — carrying the grief of {subj}{place_note} is never easy. "
                    "There is no rush at all, please move at your own pace. Whenever you feel comfortable, "
                    "would you like to share one quiet, tender memory of them, or rest here for a moment?"
                ),
                (
                    f"My heart goes out to you — the sorrow around {subj}{place_note} runs very deep. "
                    "Take your time and share only what brings you peace. Is there a gentle habit or lesson "
                    "from your loved one that you still hold close?"
                ),
                (
                    f"Thank you for trusting me with something so tender about {subj}{place_note}. "
                    "Please feel no pressure — whenever you are ready, we can stay with a quiet memory, "
                    "or gently move to another topic."
                ),
            ]
            return _pick_non_repeating(
                candidates,
                prior_assistant_texts,
                session_turn_count=turn_count,
            )

        if affect_tag == "hesitant_skip":
            blocked_keys, blocked_exact, blocked_tokens = (
                self._build_blocked_memory_filter(all_memories)
            )
            deferred_ids = {d.id for d in extracted_memories}
            skip_tokens: set[str] = set()
            deferred_forms = [
                form
                for m in all_memories
                if m.status in ("deferred", "resolved", "archived")
                for form in (m.label, *m.aliases)
            ]
            deferred_preview_forms = [
                form for d in extracted_memories for form in (d.label, *d.aliases)
            ]
            for item in [user_text, *deferred_preview_forms, *deferred_forms]:
                for tok in self.language.build_search_aliases(item).split():
                    if len(tok) >= 3:
                        skip_tokens.add(tok.casefold())

            pivot_label: str | None = None
            for mem in all_memories:
                if mem.id in deferred_ids:
                    continue
                if mem.status not in ("active", "explored"):
                    continue
                if mem.item_type not in (
                    "open_thread",
                    "place",
                    "person",
                    "era",
                    "theme",
                ):
                    continue
                if self._is_memory_blocked(
                    mem, blocked_keys, blocked_exact, blocked_tokens
                ):
                    continue
                mem_tokens = {
                    tok.casefold()
                    for form in (mem.label, *mem.aliases)
                    for tok in self.language.build_search_aliases(form).split()
                    if len(tok) >= 3
                }
                if skip_tokens & mem_tokens:
                    continue
                pivot_label = self._local_engine._localize_memory_label(
                    mem, "english", user_text
                )
                if mem.item_type == "open_thread":
                    break

            if pivot_label:
                candidates = [
                    (
                        "Of course, your comfort comes first — we will leave that topic right here. "
                        f"Whenever you feel ready, would you like to move on to '{pivot_label}' instead?"
                    ),
                    (
                        "I completely respect your boundary, and there is no need to talk about this. "
                        f"At your own pace, what memory comes to mind when you think of '{pivot_label}'?"
                    ),
                ]
            else:
                candidates = [
                    (
                        "Of course, your comfort comes first — we can leave that aside completely. "
                        "Whenever you are ready, feel free to share a different memory from your childhood, "
                        "a favorite festival, or an old friend."
                    ),
                    (
                        "No problem at all, we will skip that and move on gently. "
                        "You are always welcome to choose another topic from your family or school days."
                    ),
                ]
            return _pick_non_repeating(
                candidates,
                prior_assistant_texts,
                session_turn_count=turn_count,
            )

        if affect_tag == "struggle_conflict":
            focus = self._anchor_phrase_english(anchors, include_cue=False)
            candidates = [
                (
                    f"Going through that difficult period around {focus} took real courage and resilience. "
                    "During those hard days, who or what gave you the strength to keep going?"
                ),
                (
                    f"The challenges you faced with {focus} clearly shaped your journey. "
                    "What was the toughest part of daily life back then, and how did you find a way through?"
                ),
                (
                    f"Thank you for sharing how hard things were around {focus}. "
                    "Looking back now, how did overcoming that chapter change your outlook on life?"
                ),
            ]
        elif affect_tag == "pride_milestone":
            focus = self._anchor_phrase_english(anchors)
            candidates = [
                (
                    f"What a proud milestone around {focus} in your life story. "
                    "When that moment arrived, who did you share the news with first and how did your family respond?"
                ),
                (
                    f"The success you earned with {focus} came from steady dedication. "
                    "What small detail or smile from that day do you still remember most clearly?"
                ),
                (
                    f"It is heartwarming to hear about {focus} and what it meant to you. "
                    "Whose encouragement helped you most along the way to that achievement?"
                ),
            ]
        else:
            focus = self._anchor_phrase_english(anchors)
            has_concrete_anchor = any(
                anchors.get(k)
                for k in ("person", "place", "year", "era", "theme", "cue", "keyword")
            )
            safe_unexplored = (
                self._filter_unexplored_eras(unexplored_eras, all_memories)
                if session is not None and session.session_number > 1
                else []
            )
            active_thread = anchors.get("active_thread")

            if session is not None and session.session_number == 1 and user_turn_num == 1:
                if has_concrete_anchor:
                    if affect_tag == "nostalgia_warm":
                        candidates = [
                            (
                                f"Your memory of {focus} carries such warmth and tenderness. "
                                "As we begin tracing your roots for your life book, who else was in your family or household back then, and what was daily life like at home?"
                            ),
                            (
                                f"Hearing about {focus} brings that early scene to life. "
                                "To help capture your roots, who were the family members around your home in those days, and what made that household feel special?"
                            ),
                        ]
                    else:
                        candidates = [
                            (
                                f"Thank you for sharing those clear details about {focus} as we begin your life story. "
                                "As we start from your roots, who was part of your household back then, and what was your family home like?"
                            ),
                            (
                                f"That detail about {focus} gives us a warm starting point for your book. "
                                "Who were the people in your family home during those early years, and what rhythm shaped everyday life?"
                            ),
                        ]
                else:
                    candidates = [
                        (
                            "Thank you for introducing yourself — I am glad we are beginning your life story together at a calm pace. "
                            "To start at your roots, where did you grow up, and who was part of your family household in those early years?"
                        ),
                        (
                            "Welcome, and thank you for beginning this conversation for your life book. "
                            "Could you share where your family is from and what your childhood home and household felt like?"
                        ),
                    ]
            elif session is not None and session.session_number == 1 and user_turn_num == 2:
                if has_concrete_anchor:
                    if affect_tag == "nostalgia_warm":
                        candidates = [
                            (
                                f"Those warm memories around {focus} add real heart to your opening chapter. "
                                "Who was a formative person from your childhood or growing-up years whose kindness or guidance still stays with you?"
                            ),
                            (
                                f"There is so much quiet joy in remembering {focus}. "
                                "Beyond that moment, which formative friend, relative, or teacher left a lasting memory from your early years?"
                            ),
                        ]
                    else:
                        candidates = [
                            (
                                f"Thank you for sharing about {focus} — it paints a vivid picture of your early chapters. "
                                "Who were the most formative people around you during those growing-up years, and what memory with them stands out most?"
                            ),
                            (
                                f"Hearing about {focus} adds a meaningful thread to how your story began. "
                                "Which childhood friend, elder, or mentor shaped your outlook most strongly back then?"
                            ),
                        ]
                else:
                    candidates = [
                        (
                            "Thank you for sharing that with me as we build the opening chapter of your life book. "
                            "Thinking back to your growing-up years, who were the most formative people in your life, and what memory with them stands out?"
                        ),
                        (
                            "We are laying a thoughtful foundation for your story. "
                            "Who was one person from your childhood or school days whose voice or kindness you still remember vividly?"
                        ),
                    ]
            elif (
                session is not None
                and session.session_number > 1
                and safe_unexplored
                and not active_thread
            ):
                next_era = safe_unexplored[0]
                era_topic = _ENGLISH_ERA_TOPICS.get(next_era, next_era)
                b_keys, b_exact, b_tokens = self._build_blocked_memory_filter(
                    all_memories
                )
                if self._text_mentions_blocked(era_topic, b_keys, b_exact, b_tokens):
                    era_topic = f"another chapter around your {next_era} years"
                if affect_tag == "nostalgia_warm":
                    candidates = [
                        (
                            f"Your memory of {focus} carries such warmth and tenderness. "
                            f"Whenever you feel ready to open a fresh chapter, what memories come to mind around {era_topic}?"
                        ),
                        (
                            f"Hearing about {focus} brings that moment vividly to life. "
                            f"As your story grows across chapters, would you like to tell me a little about {era_topic}?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            f"Thank you for sharing those clear details about {focus} in your life story. "
                            f"Whenever you feel ready to explore another chapter, what stands out most to you from {era_topic}?"
                        ),
                        (
                            f"That memory of {focus} adds rich texture to this chapter. "
                            f"As we broaden your book together, would you like to share a story connected to {era_topic}?"
                        ),
                    ]
            elif affect_tag == "nostalgia_warm":
                person_poss = f"{anchors['person']}'s" if anchors["person"] else "their"
                candidates = [
                    (
                        f"Your memory of {focus} carries such warmth and tenderness. "
                        "What sights, sounds, or familiar scents from that home still come back to you today?"
                    ),
                    (
                        f"Hearing about {focus} brings that whole scene to life. "
                        f"What habit, story, or piece of {person_poss} wisdom do you still cherish in your family?"
                    ),
                    (
                        f"Those days around {focus} clearly hold a precious place in your heart. "
                        "Who else was usually around you then, and what made ordinary evenings feel special?"
                    ),
                    (
                        f"There is so much quiet joy in remembering {focus}. "
                        "Is there one small story from that time that always brings a smile when you think of it?"
                    ),
                ]
            else:
                candidates = [
                    (
                        f"Thank you for sharing those clear details about {focus} in your life story. "
                        "What was your daily routine like during that chapter, and what moment stands out most?"
                    ),
                    (
                        f"That memory of {focus} adds an important thread to your family story. "
                        "Who were the people around you most during those years?"
                    ),
                    (
                        f"Hearing about {focus} helps paint a vivid picture of that time. "
                        "What was the atmosphere like around your home, and what mattered most to you then?"
                    ),
                ]
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=turn_count,
        )

    def _prepare_local_turn_reply_sync(
        self,
        *,
        session_id: str,
        profile_id: str,
        user_text: str,
        audio_id: str | None,
        requested_lang: LanguageMode,
    ) -> dict[str, Any]:
        """Prepare LocalBiographerEngine reply synchronously inside worker thread (DP-4)."""
        detail = self.biographer.get_session_detail(session_id)
        session = detail.session
        if session.profile_id != profile_id:
            raise BiographerAppError(
                404,
                "SESSION_NOT_FOUND",
                f"Session '{session_id}' was not found.",
            )
        if session.status != "active":
            if session.status == "paused":
                raise BiographerAppError(
                    409,
                    "SESSION_PAUSED",
                    "This conversation is currently paused — please tap Resume before continuing (SESSION_PAUSED).",
                )
            raise BiographerAppError(
                409,
                "SESSION_COMPLETED",
                "This conversation is already completed — please start a new session to continue (SESSION_COMPLETED).",
            )

        prior_turns = detail.turns
        clean_user = self.language.normalize_nfc(user_text).strip() if user_text else ""

        if not clean_user and audio_id is not None:
            # INV-8: Never fabricate transcripts for local audio-only turns
            prior_assistant_texts = [
                t.text for t in prior_turns if t.role == "assistant"
            ]
            assistant_text = self._local_engine.compose_audio_only_reply(
                requested_lang=requested_lang,
                prior_assistant_texts=prior_assistant_texts,
                session_turn_count=len(prior_turns),
            )
            if (
                requested_lang == "english"
                and self.language.resolve_adaptive_language(assistant_text, "english")
                != "english"
            ):
                assistant_text = self._compose_english_audio_only_reply(
                    prior_assistant_texts=prior_assistant_texts,
                    session_turn_count=len(prior_turns),
                )
            assistant_affect: AffectTag = "neutral_detail"
            tts_lang_hint: LanguageMode = requested_lang
        else:
            adaptive_lang = self.language.resolve_adaptive_language(
                clean_user, requested_lang
            )
            user_affect = self.language.classify_affect(clean_user)
            all_memories = self.memory.list_memories(profile_id)
            preview_memories = self.memory.preview_turn_memories(
                profile_id, session_id, clean_user, user_affect
            )
            unexplored_eras = self._resolve_unexplored_eras_sync(
                profile_id, all_memories
            )
            if adaptive_lang == "english":
                assistant_text = self._compose_english_live_reply(
                    user_text=clean_user,
                    affect_tag=user_affect,
                    extracted_memories=preview_memories,
                    all_memories=all_memories,
                    prior_turns=prior_turns,
                    session=session,
                    unexplored_eras=unexplored_eras,
                )
            else:
                assistant_text = self._local_engine.compose_reply(
                    user_text=clean_user,
                    user_script_mode=adaptive_lang,
                    requested_lang=requested_lang,
                    affect_tag=user_affect,
                    extracted_memories=preview_memories,
                    all_memories=all_memories,
                    prior_turns=prior_turns,
                    session=session,
                    unexplored_eras=unexplored_eras,
                )
            assistant_affect = user_affect
            tts_lang_hint = (
                adaptive_lang
                if adaptive_lang in ("hindi", "hinglish", "english")
                else requested_lang
            )

        assistant_script = self.language.resolve_adaptive_language(
            assistant_text, tts_lang_hint
        )
        tts_hints = self.language.build_tts_hints(
            assistant_text, assistant_script, assistant_affect
        )
        return {
            "user_text": clean_user,
            "assistant_text": assistant_text,
            "assistant_affect": assistant_affect,
            "tts_hints": tts_hints,
        }

    def _refresh_system_instructions_sync(
        self,
        *,
        session_id: str,
        profile_id: str,
        language_mode: LanguageMode,
    ) -> str:
        detail = self.biographer.get_session_detail(session_id)
        memories = self.memory.list_memories(profile_id)
        unexplored_eras = self._resolve_unexplored_eras_sync(profile_id, memories)
        return self._build_live_system_instructions(
            session=detail.session,
            requested_lang=language_mode,
            memories=memories,
            turns=detail.turns,
            unexplored_eras=unexplored_eras,
        )

    def _update_session_language_sync(
        self,
        *,
        session_id: str,
        profile_id: str,
        language_mode: LanguageMode,
    ) -> str:
        """Persist sessions.language_mode in SQLite and rebuild system instructions."""
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        lock_registry = getattr(self.biographer, "lock_registry", None)
        lock_ctx = (
            lock_registry.acquire(session_id)
            if lock_registry is not None
            else suppress()
        )
        with lock_ctx:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    row = conn.execute(
                        "SELECT status FROM sessions WHERE id = ? AND profile_id = ?",
                        (session_id, profile_id),
                    ).fetchone()
                    if row is None:
                        raise BiographerAppError(
                            404,
                            "SESSION_NOT_FOUND",
                            f"Session '{session_id}' was not found.",
                        )
                    if row["status"] == "completed":
                        raise BiographerAppError(
                            409,
                            "SESSION_COMPLETED",
                            f"Session '{session_id}' is already completed.",
                        )
                    conn.execute(
                        """
                        UPDATE sessions
                        SET language_mode = ?, updated_at = ?
                        WHERE id = ? AND profile_id = ?
                        """,
                        (language_mode, now, session_id, profile_id),
                    )
        return self._refresh_system_instructions_sync(
            session_id=session_id,
            profile_id=profile_id,
            language_mode=language_mode,
        )

    async def _commit_turn_safe(
        self,
        runtime: _LiveSessionRuntime,
        *,
        user_text: str,
        audio_id: str | None,
        transcript_status: TranscriptStatus,
        assistant_text: str,
        assistant_interrupted: bool,
        language_mode: LanguageMode | None = None,
    ) -> bool:
        clean_assistant = self.language.normalize_nfc(assistant_text).strip()
        if not clean_assistant:
            return False

        effective_lang = language_mode or runtime.language_mode or "hinglish"
        async with runtime.commit_lock:
            await runtime.flush_logs(timeout=2.0)
            try:
                turn_pair = await asyncio.to_thread(
                    self.biographer.commit_live_turn,
                    runtime.session_id,
                    profile_id=runtime.profile_id,
                    user_text=user_text,
                    audio_id=audio_id,
                    transcript_status=transcript_status,
                    assistant_text=clean_assistant,
                    assistant_interrupted=assistant_interrupted,
                    language_mode=effective_lang,
                    provider=runtime.provider,
                    model=runtime.model,
                )
            except BiographerAppError as exc:
                safe_msg = redact_secrets(exc.message, runtime.extra_secrets)
                if exc.code == "SESSION_PAUSED":
                    runtime.session_status = "paused"
                elif exc.code == "SESSION_COMPLETED":
                    runtime.session_status = "completed"
                await self._send_json(
                    runtime.websocket,
                    build_error_event(code=exc.code, message=safe_msg),
                    runtime=runtime,
                )
                return False
            except Exception as exc:  # pragma: no cover - defensive secret scrub
                safe_msg = redact_secrets(
                    f"Could not save this conversation turn just now ({exc}). Please try again (TURN_COMMIT_FAILED).",
                    runtime.extra_secrets,
                )
                logger.warning("Live turn commit failed: %s", safe_msg)
                await self._send_json(
                    runtime.websocket,
                    build_error_event(code="TURN_COMMIT_FAILED", message=safe_msg),
                    runtime=runtime,
                )
                return False

            await runtime.flush_logs(timeout=2.0)
            await self._send_json(
                runtime.websocket,
                build_turn_committed_event(turn_pair.model_dump(mode="json")),
                runtime=runtime,
            )
            return True

    async def _run_local_playback(
        self,
        runtime: _LiveSessionRuntime,
        spec: _ActivePlaybackSpec,
        *,
        text: str,
        tts_hints: dict[str, Any],
        affect_tag: AffectTag,
        turn_id: str | None,
    ) -> None:
        rid = spec.response_id
        emit_fallback_pcm = not runtime.has_tts_voices
        try:
            if (
                runtime.disconnected
                or rid in runtime.cancelled_response_ids
                or runtime.session_status != "active"
            ):
                return

            await self._send_json(
                runtime.websocket,
                build_live_state_event("assistant_speaking", response_id=rid),
                runtime=runtime,
            )
            if (
                runtime.disconnected
                or rid in runtime.cancelled_response_ids
                or runtime.session_status != "active"
            ):
                return
            spec.delivered_output = True
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="ws.assistant_speak",
                is_final=True,
                language=runtime.language_mode,
                raw_text=text,
                turn_id=turn_id,
                response_id=rid,
                metadata={
                    "channel": "live_ws",
                    "provider": runtime.provider,
                    "affect_tag": affect_tag,
                    "commit_on_finish": bool(spec.commit_on_finish),
                },
            )

            await self._send_json(
                runtime.websocket,
                build_assistant_speak_event(
                    response_id=rid,
                    text=text,
                    tts_hints=tts_hints,
                    turn_id=turn_id,
                ),
                runtime=runtime,
            )
            if (
                runtime.disconnected
                or rid in runtime.cancelled_response_ids
                or runtime.session_status != "active"
            ):
                return
            await self._send_json(
                runtime.websocket,
                build_assistant_transcript_event(
                    response_id=rid,
                    text=text,
                    is_final=True,
                ),
                runtime=runtime,
            )

            if emit_fallback_pcm:
                chunks = _synthesize_warm_pcm24k_chunks(text, affect_tag=affect_tag)
                for idx, chunk in enumerate(chunks):
                    if (
                        runtime.disconnected
                        or rid in runtime.cancelled_response_ids
                        or runtime.session_status != "active"
                    ):
                        return
                    b64 = base64.b64encode(chunk).decode("ascii")
                    await self._send_json(
                        runtime.websocket,
                        build_audio_output_delta_event(
                            response_id=rid,
                            data=b64,
                            sample_rate=_LOCAL_OUTPUT_SAMPLE_RATE,
                        ),
                        runtime=runtime,
                    )
                    if idx < len(chunks) - 1:
                        await asyncio.sleep(_LOCAL_CHUNK_INTERVAL_SEC)

            if (
                runtime.disconnected
                or rid in runtime.cancelled_response_ids
                or runtime.session_status != "active"
            ):
                return

            if spec.commit_on_finish and not spec.committed:
                spec.committed = True
                await self._commit_turn_safe(
                    runtime,
                    user_text=spec.user_text,
                    audio_id=spec.audio_id,
                    transcript_status=spec.transcript_status,
                    assistant_text=spec.assistant_text,
                    assistant_interrupted=False,
                    language_mode=spec.language_mode,
                )

            if emit_fallback_pcm:
                await self._send_json(
                    runtime.websocket,
                    build_audio_output_done_event(response_id=rid),
                    runtime=runtime,
                )

            if runtime.session_status == "active" and not runtime.disconnected:
                await self._send_json(
                    runtime.websocket,
                    build_live_state_event("listening"),
                    runtime=runtime,
                )
        except asyncio.CancelledError:
            raise
        finally:
            if runtime.active_playback is spec:
                runtime.active_playback = None

    def _start_local_playback(
        self,
        runtime: _LiveSessionRuntime,
        *,
        text: str,
        tts_hints: dict[str, Any],
        affect_tag: AffectTag,
        turn_id: str | None = None,
        commit_on_finish: bool = False,
        user_text: str = "",
        audio_id: str | None = None,
        transcript_status: TranscriptStatus = "none",
    ) -> str:
        rid = runtime.next_response_id()
        spec = _ActivePlaybackSpec(
            response_id=rid,
            commit_on_finish=commit_on_finish,
            user_text=user_text,
            audio_id=audio_id,
            transcript_status=transcript_status,
            assistant_text=text,
            language_mode=runtime.language_mode,
            provider=runtime.provider,
            model=runtime.model,
        )
        runtime.active_playback = spec
        spec.task = asyncio.create_task(
            self._run_local_playback(
                runtime,
                spec,
                text=text,
                tts_hints=tts_hints,
                affect_tag=affect_tag,
                turn_id=turn_id,
            )
        )
        return rid

    async def _flush_cloud_user_transcript(
        self, runtime: _LiveSessionRuntime, *, emit_done: bool = True
    ) -> None:
        raw = runtime.cloud_user_transcript_buf
        runtime.cloud_user_transcript_buf = ""
        clean = self.language.normalize_nfc(raw).strip()
        if not clean:
            return
        runtime.pending_user.append_text(clean, "transcribed")
        if emit_done:
            self._enqueue_ws_log(
                runtime,
                speaker="user",
                source=runtime.provider,
                event_type="user.transcript.done",
                is_final=True,
                language=runtime.language_mode,
                raw_text=clean,
                metadata={"channel": "live_ws", "provider": runtime.provider},
            )
        if emit_done and not runtime.disconnected:
            await self._send_json(
                runtime.websocket,
                build_user_transcript_event(text=clean, is_final=True),
                runtime=runtime,
            )

    async def _cancel_active_playback(
        self,
        runtime: _LiveSessionRuntime,
        *,
        emit_interrupted: bool,
        reason: str = "barge_in",
        commit_interrupted: bool = True,
        emit_listening: bool = True,
        requested_response_id: str | None = None,
    ) -> None:
        req_rid = (
            requested_response_id.strip()
            if isinstance(requested_response_id, str) and requested_response_id.strip()
            else None
        )
        spec = runtime.active_playback
        cloud_rid = runtime.active_cloud_response_id

        if req_rid is not None:
            # INV-7: Ignore stale/superseded/already-cancelled response_id barge_in frames
            if req_rid in runtime.cancelled_response_ids:
                return
            if spec is not None or cloud_rid is not None:
                spec_matches = spec is not None and spec.response_id == req_rid
                cloud_matches = cloud_rid is not None and cloud_rid == req_rid
                if not spec_matches and not cloud_matches:
                    return
                if not spec_matches:
                    spec = None
                if not cloud_matches:
                    cloud_rid = None
            elif req_rid != runtime.latest_response_id:
                return

        interrupted_rid: str | None = None
        logged_interrupt = False

        if spec is not None:
            interrupted_rid = spec.response_id
            runtime.record_cancelled_response(interrupted_rid)
            task = spec.task
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if runtime.active_playback is spec:
                runtime.active_playback = None

            unsaved_local_text = (
                self.language.normalize_nfc(spec.assistant_text).strip()
                if spec.delivered_output
                else ""
            )
            will_commit_local = bool(
                commit_interrupted
                and spec.commit_on_finish
                and not spec.committed
                and spec.delivered_output
                and runtime.session_status == "active"
                and not runtime.disconnected
            )
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="ws.assistant_interrupted",
                is_final=True,
                language=runtime.language_mode,
                raw_text=unsaved_local_text,
                response_id=interrupted_rid,
                metadata={
                    "channel": "live_ws",
                    "reason": reason,
                    "response_id": interrupted_rid,
                    "unsaved_assistant_text": unsaved_local_text,
                    "commit_interrupted": bool(commit_interrupted),
                    "will_commit": will_commit_local,
                    "delivered_output": bool(spec.delivered_output),
                    "commit_on_finish": bool(spec.commit_on_finish),
                },
            )
            logged_interrupt = True

            if emit_interrupted and not runtime.disconnected:
                await runtime.flush_logs(timeout=2.0)
                await self._send_json(
                    runtime.websocket,
                    build_assistant_interrupted_event(
                        response_id=interrupted_rid,
                        reason=reason,
                    ),
                    runtime=runtime,
                )

            if will_commit_local:
                spec.committed = True
                await self._commit_turn_safe(
                    runtime,
                    user_text=spec.user_text,
                    audio_id=spec.audio_id,
                    transcript_status=spec.transcript_status,
                    assistant_text=spec.assistant_text,
                    assistant_interrupted=True,
                    language_mode=spec.language_mode,
                )

        # Also handle active or client-referenced cloud response cancellation
        target_rid = interrupted_rid or cloud_rid or req_rid
        if cloud_rid is not None:
            runtime.record_cancelled_response(cloud_rid)
            runtime.cancelling_cloud_response_id = cloud_rid
            runtime.active_cloud_response_id = None

            if isinstance(runtime.adapter, OpenAIRealtimeAdapter) and runtime.upstream_conn is not None:
                try:
                    await runtime.adapter.cancel_response(runtime.upstream_conn)
                except Exception as exc:
                    safe_msg = redact_secrets(
                        f"Upstream cancel error: {exc}", runtime.extra_secrets
                    )
                    logger.warning("OpenAI cancel_response failed: %s", safe_msg)

            partial_text = self.language.normalize_nfc(
                runtime.cloud_assistant_transcript_buf
            ).strip()
            will_commit_cloud = bool(
                partial_text
                and commit_interrupted
                and runtime.session_status == "active"
                and not runtime.disconnected
            )
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="ws.assistant_interrupted",
                is_final=True,
                language=runtime.language_mode,
                raw_text=partial_text,
                response_id=cloud_rid,
                metadata={
                    "channel": "live_ws",
                    "reason": reason,
                    "response_id": cloud_rid,
                    "unsaved_assistant_text": partial_text,
                    "commit_interrupted": bool(commit_interrupted),
                    "will_commit": will_commit_cloud,
                },
            )
            logged_interrupt = True

            if emit_interrupted and not runtime.disconnected:
                await runtime.flush_logs(timeout=2.0)
                await self._send_json(
                    runtime.websocket,
                    build_assistant_interrupted_event(
                        response_id=cloud_rid,
                        reason=reason,
                    ),
                    runtime=runtime,
                )

            await self._flush_cloud_user_transcript(runtime)
            if partial_text:
                runtime.committed_cloud_response_ids.add(cloud_rid)
                runtime.cloud_assistant_transcript_buf = ""
                if will_commit_cloud:
                    u_text = runtime.pending_user.text
                    u_audio = runtime.pending_user.audio_id
                    u_status = runtime.pending_user.transcript_status
                    runtime.pending_user.clear()
                    await self._commit_turn_safe(
                        runtime,
                        user_text=u_text,
                        audio_id=u_audio,
                        transcript_status=u_status,
                        assistant_text=partial_text,
                        assistant_interrupted=True,
                    )
            else:
                # INV-5: 0 assistant words spoken -> skip empty commit and carry pending user input forward
                runtime.cloud_assistant_transcript_buf = ""
            runtime.cloud_sent_audio_delta = False

        elif target_rid and interrupted_rid is None:
            runtime.record_cancelled_response(target_rid)
            if (
                isinstance(runtime.adapter, OpenAIRealtimeAdapter)
                and runtime.upstream_conn is not None
                and runtime.adapter.response_active
            ):
                try:
                    await runtime.adapter.cancel_response(runtime.upstream_conn)
                except Exception as exc:
                    safe_msg = redact_secrets(
                        f"Upstream cancel error: {exc}", runtime.extra_secrets
                    )
                    logger.warning("OpenAI cancel_response failed: %s", safe_msg)
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="ws.assistant_interrupted",
                is_final=True,
                language=runtime.language_mode,
                raw_text="",
                response_id=target_rid,
                metadata={
                    "channel": "live_ws",
                    "reason": reason,
                    "response_id": target_rid,
                    "unsaved_assistant_text": "",
                    "commit_interrupted": bool(commit_interrupted),
                    "active_response": False,
                },
            )
            logged_interrupt = True
            if emit_interrupted and not runtime.disconnected:
                await runtime.flush_logs(timeout=2.0)
                await self._send_json(
                    runtime.websocket,
                    build_assistant_interrupted_event(
                        response_id=target_rid,
                        reason=reason,
                    ),
                    runtime=runtime,
                )

        if not logged_interrupt and emit_interrupted:
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="ws.assistant_interrupted",
                is_final=True,
                language=runtime.language_mode,
                raw_text="",
                response_id=runtime.latest_response_id,
                metadata={
                    "channel": "live_ws",
                    "reason": reason,
                    "response_id": runtime.latest_response_id,
                    "unsaved_assistant_text": "",
                    "commit_interrupted": bool(commit_interrupted),
                    "active_response": False,
                },
            )
            await runtime.flush_logs(timeout=2.0)

        if emit_listening and runtime.session_status == "active" and not runtime.disconnected:
            await self._send_json(
                runtime.websocket,
                build_live_state_event("listening"),
                runtime=runtime,
            )

    async def _open_cloud_upstream(self, runtime: _LiveSessionRuntime) -> None:
        if runtime.provider not in ("gemini", "openai"):
            return
        if runtime.upstream_conn is not None:
            return

        transport = self.transport or DefaultLiveUpstreamTransport()
        adapter = create_live_provider_adapter(runtime.provider, transport, self.config)
        runtime.adapter = adapter

        try:
            if isinstance(adapter, GeminiLiveAdapter):
                conn = await adapter.open_session(
                    api_key=runtime.resolved_api_key or "",
                    model=runtime.model,
                    system_instruction=runtime.system_instructions,
                    voice=runtime.voice,
                    base_url=runtime.resolved_base_url,
                )
            else:
                assert isinstance(adapter, OpenAIRealtimeAdapter)
                conn = await adapter.open_session(
                    api_key=runtime.resolved_api_key or "",
                    model=runtime.model,
                    instructions=runtime.system_instructions,
                    voice=runtime.voice,
                    base_url=runtime.resolved_base_url,
                )
        except Exception:
            runtime.adapter = None
            runtime.upstream_conn = None
            raise

        runtime.upstream_conn = conn
        runtime.cloud_reader_task = asyncio.create_task(
            self._cloud_reader_loop(runtime)
        )

    async def _prime_cloud_context(
        self, runtime: _LiveSessionRuntime, text: str
    ) -> None:
        if runtime.adapter is None or runtime.upstream_conn is None or not text.strip():
            return
        if isinstance(runtime.adapter, GeminiLiveAdapter):
            await runtime.adapter.send_text(
                runtime.upstream_conn, text, turn_complete=False
            )
        elif isinstance(runtime.adapter, OpenAIRealtimeAdapter):
            await runtime.adapter.send_text(
                runtime.upstream_conn, text, create_response=False
            )

    async def _deliver_existing_turn(
        self,
        runtime: _LiveSessionRuntime,
        *,
        text: str,
        tts_hints: dict[str, Any],
        affect_tag: AffectTag,
        turn_id: str | None,
        priming_prefix: str,
    ) -> None:
        clean_text = text.strip()
        if not clean_text:
            await self._send_json(
                runtime.websocket,
                build_live_state_event("listening"),
                runtime=runtime,
            )
            return

        if runtime.provider in ("gemini", "openai"):
            await self._prime_cloud_context(
                runtime, f"{priming_prefix}: {clean_text}"
            )

        self._start_local_playback(
            runtime,
            text=clean_text,
            tts_hints=tts_hints,
            affect_tag=affect_tag,
            turn_id=turn_id,
            commit_on_finish=False,  # INV-5: existing Turn 0 / resume_turn must never duplicate
        )

    async def _cloud_reader_loop(self, runtime: _LiveSessionRuntime) -> None:
        conn = runtime.upstream_conn
        adapter = runtime.adapter
        if conn is None or adapter is None:
            return

        try:
            while not runtime.disconnected:
                raw = await conn.recv_json()
                if raw is None:
                    break
                events = adapter.normalize_event(raw)
                for ev in events:
                    await self._handle_normalized_cloud_event(runtime, ev)
        except asyncio.CancelledError:
            raise
        except BiographerAppError as exc:
            if not runtime.disconnected:
                safe_msg = redact_secrets(exc.message, runtime.extra_secrets)
                await self._send_json(
                    runtime.websocket,
                    build_error_event(code=exc.code, message=safe_msg),
                    runtime=runtime,
                )
                await self._close_ws(
                    runtime.websocket,
                    code=4401 if exc.code == "LLM_AUTH_ERROR" else 1011,
                    reason=exc.code,
                    runtime=runtime,
                )
        except Exception as exc:
            if not runtime.disconnected:
                safe_msg = redact_secrets(
                    f"The live voice provider connection was interrupted ({exc}). You can continue in Local mode or try again (LLM_UPSTREAM_ERROR).",
                    runtime.extra_secrets,
                )
                logger.warning("Cloud upstream loop error: %s", safe_msg)
                await self._send_json(
                    runtime.websocket,
                    build_error_event(code="LLM_UPSTREAM_ERROR", message=safe_msg),
                    runtime=runtime,
                )
                await self._close_ws(
                    runtime.websocket,
                    code=1011,
                    reason="LLM_UPSTREAM_ERROR",
                    runtime=runtime,
                )

    def _ensure_active_cloud_response_id(
        self, runtime: _LiveSessionRuntime, preferred: str | None = None
    ) -> str:
        if runtime.active_cloud_response_id is None:
            runtime.cancelling_cloud_response_id = None
            runtime.active_cloud_response_id = runtime.next_response_id(preferred)
            runtime.cloud_assistant_transcript_buf = ""
            runtime.cloud_sent_audio_delta = False
        return runtime.active_cloud_response_id

    async def _handle_normalized_cloud_event(
        self, runtime: _LiveSessionRuntime, ev: dict[str, Any]
    ) -> None:
        ev_type = ev.get("type")

        if ev_type in ("setup.complete", "session.created", "session.updated", "generation.complete"):
            return

        if ev_type == "error":
            code = str(ev.get("code") or "LLM_UPSTREAM_ERROR")
            msg = redact_secrets(
                str(ev.get("message") or "Live provider error."),
                runtime.extra_secrets,
            )
            await self._send_json(
                runtime.websocket,
                build_error_event(code=code, message=msg),
                runtime=runtime,
            )
            if code == "LLM_AUTH_ERROR":
                await self._close_ws(
                    runtime.websocket, code=4401, reason=code, runtime=runtime
                )
            return

        if ev_type == "speech.started":
            if runtime.active_playback is not None or runtime.active_cloud_response_id is not None:
                await self._cancel_active_playback(
                    runtime,
                    emit_interrupted=True,
                    reason="speech_started",
                    commit_interrupted=True,
                )
            else:
                self._enqueue_ws_log(
                    runtime,
                    speaker="assistant",
                    source=runtime.provider,
                    event_type="ws.assistant_interrupted",
                    is_final=True,
                    language=runtime.language_mode,
                    raw_text="",
                    response_id=runtime.latest_response_id,
                    metadata={
                        "channel": "live_ws",
                        "reason": "speech_started",
                        "response_id": runtime.latest_response_id,
                        "unsaved_assistant_text": "",
                        "active_response": False,
                    },
                )
            return

        if ev_type == "response.created":
            # A brand new response starts cleanly (ending any previous cancellation fence)
            runtime.cancelling_cloud_response_id = None
            rid = runtime.next_response_id(ev.get("response_id"))
            runtime.active_cloud_response_id = rid
            runtime.cloud_assistant_transcript_buf = ""
            runtime.cloud_sent_audio_delta = False
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="ws.assistant_speak",
                is_final=True,
                language=runtime.language_mode,
                raw_text="",
                response_id=rid,
                metadata={"channel": "live_ws", "provider": runtime.provider},
            )
            await self._send_json(
                runtime.websocket,
                build_live_state_event("assistant_speaking", response_id=rid),
                runtime=runtime,
            )
            return

        if ev_type == "user.transcript.delta":
            if runtime.session_status != "active":
                return
            delta = str(ev.get("text") or "")
            if delta:
                runtime.cloud_user_transcript_buf += delta
                self._enqueue_ws_log(
                    runtime,
                    speaker="user",
                    source=runtime.provider,
                    event_type="user.transcript.delta",
                    is_final=False,
                    language=runtime.language_mode,
                    raw_text=delta,
                    metadata={"channel": "live_ws", "provider": runtime.provider},
                )
                await self._send_json(
                    runtime.websocket,
                    build_user_transcript_event(text=delta, is_final=False),
                    runtime=runtime,
                )
            return

        if ev_type == "user.transcript.done":
            if runtime.session_status != "active":
                return
            final_text = self.language.normalize_nfc(str(ev.get("text") or "")).strip()
            runtime.cloud_user_transcript_buf = ""
            if final_text:
                runtime.pending_user.append_text(final_text, "transcribed")
            self._enqueue_ws_log(
                runtime,
                speaker="user",
                source=runtime.provider,
                event_type="user.transcript.done",
                is_final=True,
                language=runtime.language_mode,
                raw_text=final_text,
                metadata={"channel": "live_ws", "provider": runtime.provider},
            )
            await self._send_json(
                runtime.websocket,
                build_user_transcript_event(text=final_text, is_final=True),
                runtime=runtime,
            )
            return

        if ev_type == "audio.delta":
            if runtime.cancelling_cloud_response_id is not None:
                # INV-7: Drop stale audio chunks belonging to a cancelled generation
                return
            if runtime.session_status != "active":
                return
            was_new = runtime.active_cloud_response_id is None
            rid = self._ensure_active_cloud_response_id(runtime)
            if was_new:
                self._enqueue_ws_log(
                    runtime,
                    speaker="assistant",
                    source=runtime.provider,
                    event_type="ws.assistant_speak",
                    is_final=True,
                    language=runtime.language_mode,
                    raw_text="",
                    response_id=rid,
                    metadata={"channel": "live_ws", "provider": runtime.provider},
                )
                await self._send_json(
                    runtime.websocket,
                    build_live_state_event("assistant_speaking", response_id=rid),
                    runtime=runtime,
                )
            runtime.cloud_sent_audio_delta = True
            # INV-7: NEVER log raw PCM or audio.delta frames to transcript_logs
            await self._send_json(
                runtime.websocket,
                build_audio_output_delta_event(
                    response_id=rid,
                    data=str(ev.get("data") or ""),
                    sample_rate=int(ev.get("sample_rate") or _LOCAL_OUTPUT_SAMPLE_RATE),
                ),
                runtime=runtime,
            )
            return

        if ev_type == "assistant.transcript.delta":
            if runtime.cancelling_cloud_response_id is not None:
                return
            if runtime.session_status != "active":
                return
            delta = str(ev.get("text") or "")
            if not delta:
                return
            was_new = runtime.active_cloud_response_id is None
            rid = self._ensure_active_cloud_response_id(runtime)
            if was_new:
                self._enqueue_ws_log(
                    runtime,
                    speaker="assistant",
                    source=runtime.provider,
                    event_type="ws.assistant_speak",
                    is_final=True,
                    language=runtime.language_mode,
                    raw_text="",
                    response_id=rid,
                    metadata={"channel": "live_ws", "provider": runtime.provider},
                )
                await self._send_json(
                    runtime.websocket,
                    build_live_state_event("assistant_speaking", response_id=rid),
                    runtime=runtime,
                )
            runtime.cloud_assistant_transcript_buf += delta
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="assistant.transcript.delta",
                is_final=False,
                language=runtime.language_mode,
                raw_text=delta,
                response_id=rid,
                metadata={"channel": "live_ws", "provider": runtime.provider},
            )
            await self._send_json(
                runtime.websocket,
                build_assistant_transcript_event(
                    response_id=rid,
                    text=delta,
                    is_final=False,
                ),
                runtime=runtime,
            )
            return

        if ev_type == "assistant.transcript.done":
            if runtime.cancelling_cloud_response_id is not None:
                return
            if runtime.session_status != "active":
                return
            full_text = self.language.normalize_nfc(str(ev.get("text") or "")).strip()
            if not full_text:
                return
            was_new = runtime.active_cloud_response_id is None
            rid = self._ensure_active_cloud_response_id(runtime)
            if was_new:
                self._enqueue_ws_log(
                    runtime,
                    speaker="assistant",
                    source=runtime.provider,
                    event_type="ws.assistant_speak",
                    is_final=True,
                    language=runtime.language_mode,
                    raw_text=full_text,
                    response_id=rid,
                    metadata={"channel": "live_ws", "provider": runtime.provider},
                )
                await self._send_json(
                    runtime.websocket,
                    build_live_state_event("assistant_speaking", response_id=rid),
                    runtime=runtime,
                )
            runtime.cloud_assistant_transcript_buf = full_text
            self._enqueue_ws_log(
                runtime,
                speaker="assistant",
                source=runtime.provider,
                event_type="assistant.transcript.done",
                is_final=True,
                language=runtime.language_mode,
                raw_text=full_text,
                response_id=rid,
                metadata={"channel": "live_ws", "provider": runtime.provider},
            )
            await self._send_json(
                runtime.websocket,
                build_assistant_transcript_event(
                    response_id=rid,
                    text=full_text,
                    is_final=True,
                ),
                runtime=runtime,
            )
            return

        if ev_type == "interrupted":
            cancelled_id = runtime.cancelling_cloud_response_id or runtime.active_cloud_response_id
            runtime.cancelling_cloud_response_id = None
            runtime.active_cloud_response_id = None
            already_cancelled = (
                cancelled_id is not None and cancelled_id in runtime.cancelled_response_ids
            )
            partial_text = self.language.normalize_nfc(
                runtime.cloud_assistant_transcript_buf
            ).strip()
            if not already_cancelled:
                self._enqueue_ws_log(
                    runtime,
                    speaker="assistant",
                    source=runtime.provider,
                    event_type="ws.assistant_interrupted",
                    is_final=True,
                    language=runtime.language_mode,
                    raw_text=partial_text,
                    response_id=cancelled_id,
                    metadata={
                        "channel": "live_ws",
                        "reason": "upstream_interrupted",
                        "response_id": cancelled_id,
                        "unsaved_assistant_text": partial_text,
                    },
                )
            if cancelled_id is not None:
                runtime.record_cancelled_response(cancelled_id)
                if not already_cancelled and not runtime.disconnected:
                    await runtime.flush_logs(timeout=2.0)
                    await self._send_json(
                        runtime.websocket,
                        build_assistant_interrupted_event(
                            response_id=cancelled_id,
                            reason="upstream_interrupted",
                        ),
                        runtime=runtime,
                    )

            await self._flush_cloud_user_transcript(runtime)
            runtime.cloud_assistant_transcript_buf = ""
            runtime.cloud_sent_audio_delta = False

            if (
                partial_text
                and cancelled_id is not None
                and cancelled_id not in runtime.committed_cloud_response_ids
                and runtime.session_status == "active"
            ):
                runtime.committed_cloud_response_ids.add(cancelled_id)
                u_text = runtime.pending_user.text
                u_audio = runtime.pending_user.audio_id
                u_status = runtime.pending_user.transcript_status
                runtime.pending_user.clear()
                await self._commit_turn_safe(
                    runtime,
                    user_text=u_text,
                    audio_id=u_audio,
                    transcript_status=u_status,
                    assistant_text=partial_text,
                    assistant_interrupted=True,
                )
            if runtime.session_status == "active":
                await self._send_json(
                    runtime.websocket,
                    build_live_state_event("listening"),
                    runtime=runtime,
                )
            return

        if ev_type == "turn.complete":
            was_cancelling = runtime.cancelling_cloud_response_id is not None
            rid = runtime.cancelling_cloud_response_id or runtime.active_cloud_response_id
            runtime.cancelling_cloud_response_id = None
            runtime.active_cloud_response_id = None

            # Finalize any accumulated Gemini-style user transcription deltas
            await self._flush_cloud_user_transcript(runtime)

            assistant_text = self.language.normalize_nfc(
                runtime.cloud_assistant_transcript_buf
            ).strip()
            runtime.cloud_assistant_transcript_buf = ""
            had_audio = runtime.cloud_sent_audio_delta
            runtime.cloud_sent_audio_delta = False

            is_cancelled = was_cancelling or (
                rid is not None and rid in runtime.cancelled_response_ids
            ) or str(ev.get("status") or "").lower() in ("cancelled", "canceled")

            if (
                not is_cancelled
                and rid is not None
                and isinstance(runtime.adapter, GeminiLiveAdapter)
                and assistant_text
            ):
                self._enqueue_ws_log(
                    runtime,
                    speaker="assistant",
                    source=runtime.provider,
                    event_type="assistant.transcript.done",
                    is_final=True,
                    language=runtime.language_mode,
                    raw_text=assistant_text,
                    response_id=rid,
                    metadata={"channel": "live_ws", "provider": runtime.provider},
                )
                await self._send_json(
                    runtime.websocket,
                    build_assistant_transcript_event(
                        response_id=rid,
                        text=assistant_text,
                        is_final=True,
                    ),
                    runtime=runtime,
                )

            if (
                assistant_text
                and runtime.session_status == "active"
                and (rid is None or rid not in runtime.committed_cloud_response_ids)
            ):
                if rid is not None:
                    runtime.committed_cloud_response_ids.add(rid)
                u_text = runtime.pending_user.text
                u_audio = runtime.pending_user.audio_id
                u_status = runtime.pending_user.transcript_status
                runtime.pending_user.clear()
                await self._commit_turn_safe(
                    runtime,
                    user_text=u_text,
                    audio_id=u_audio,
                    transcript_status=u_status,
                    assistant_text=assistant_text,
                    assistant_interrupted=is_cancelled,
                )

            if had_audio and rid is not None and not is_cancelled:
                await self._send_json(
                    runtime.websocket,
                    build_audio_output_done_event(response_id=rid),
                    runtime=runtime,
                )

            if runtime.session_status == "active":
                await self._send_json(
                    runtime.websocket,
                    build_live_state_event("listening"),
                    runtime=runtime,
                )

    async def _handle_cloud_send_failure(
        self,
        runtime: _LiveSessionRuntime,
        *,
        code: str,
        message: str,
    ) -> None:
        conn = runtime.upstream_conn
        reader_task = runtime.cloud_reader_task
        runtime.upstream_conn = None
        runtime.adapter = None
        runtime.cloud_reader_task = None
        runtime.active_cloud_response_id = None
        runtime.cancelling_cloud_response_id = None
        runtime.cloud_user_transcript_buf = ""
        runtime.cloud_assistant_transcript_buf = ""
        runtime.cloud_sent_audio_delta = False

        if reader_task is not None:
            if not reader_task.done():
                reader_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await reader_task

        if conn is not None:
            with suppress(Exception):
                await conn.close()

        safe_msg = redact_secrets(message, runtime.extra_secrets)
        if code and code not in safe_msg:
            safe_msg = f"{safe_msg} ({code})"
        logger.warning("Cloud live send error (%s): %s", code, safe_msg)
        if not runtime.disconnected:
            await self._send_json(
                runtime.websocket,
                build_error_event(code=code, message=safe_msg),
                runtime=runtime,
            )

    async def _sync_runtime_language_mode(
        self,
        runtime: _LiveSessionRuntime,
        language_mode: LanguageMode,
        *,
        emit_configured: bool,
        log_event: bool,
        include_has_tts_voices: bool = False,
    ) -> bool:
        """Update runtime.language_mode, SQLite sessions.language_mode, system instructions, and cloud adapters."""
        if runtime.disconnected:
            return False
        if runtime.session_status == "completed":
            await self._send_json(
                runtime.websocket,
                build_error_event(
                    code="SESSION_COMPLETED",
                    message="This conversation is already completed — please start a new session to continue (SESSION_COMPLETED).",
                ),
                runtime=runtime,
            )
            return False

        runtime.language_mode = language_mode
        try:
            refreshed_instructions = await asyncio.to_thread(
                self._update_session_language_sync,
                session_id=runtime.session_id,
                profile_id=runtime.profile_id,
                language_mode=language_mode,
            )
        except BiographerAppError as exc:
            if exc.code == "SESSION_COMPLETED":
                runtime.session_status = "completed"
            await self._send_json(
                runtime.websocket,
                build_error_event(
                    code=exc.code,
                    message=redact_secrets(exc.message, runtime.extra_secrets),
                ),
                runtime=runtime,
            )
            return False

        runtime.system_instructions = refreshed_instructions

        if log_event:
            self._enqueue_ws_log(
                runtime,
                speaker="system",
                source="live_ws",
                event_type="ws.session_config",
                is_final=True,
                language=language_mode,
                raw_text=f"language_mode={language_mode}",
                metadata={
                    "channel": "live_ws",
                    "provider": runtime.provider,
                    "language_mode": language_mode,
                },
            )

        if (
            runtime.session_status != "completed"
            and runtime.adapter is not None
            and runtime.upstream_conn is not None
        ):
            try:
                if isinstance(runtime.adapter, OpenAIRealtimeAdapter):
                    await runtime.adapter.update_instructions(
                        runtime.upstream_conn, refreshed_instructions
                    )
                elif isinstance(runtime.adapter, GeminiLiveAdapter):
                    priming_note = redact_secrets(
                        (
                            f"[Language preference updated to '{language_mode}'. "
                            f"Follow these updated instructions immediately:\n{refreshed_instructions}]"
                        ),
                        runtime.extra_secrets,
                    )
                    await runtime.adapter.send_text(
                        runtime.upstream_conn,
                        priming_note,
                        turn_complete=False,
                    )
            except Exception as exc:
                safe_msg = redact_secrets(
                    f"Could not sync updated language to live provider ({exc}). Local session settings remain updated.",
                    runtime.extra_secrets,
                )
                logger.warning("Upstream language sync warning: %s", safe_msg)

        if emit_configured and not runtime.disconnected:
            configured_payload: dict[str, Any] = {
                "type": "session.configured",
                "session_id": runtime.session_id,
                "language_mode": runtime.language_mode,
                "provider": runtime.provider,
            }
            if include_has_tts_voices:
                configured_payload["has_tts_voices"] = runtime.has_tts_voices
            await self._send_json(
                runtime.websocket,
                configured_payload,
                runtime=runtime,
            )
        return True

    async def _handle_client_session_config(
        self, runtime: _LiveSessionRuntime, payload: LiveSessionConfigPayload
    ) -> None:
        has_tts_update = payload.has_tts_voices is not None
        if payload.has_tts_voices is not None:
            runtime.has_tts_voices = payload.has_tts_voices

        if payload.language_mode is not None:
            await self._sync_runtime_language_mode(
                runtime,
                payload.language_mode,
                emit_configured=True,
                log_event=True,
                include_has_tts_voices=has_tts_update,
            )
            return

        if runtime.disconnected:
            return
        self._enqueue_ws_log(
            runtime,
            speaker="system",
            source="live_ws",
            event_type="ws.session_config",
            is_final=True,
            language=runtime.language_mode,
            raw_text=f"has_tts_voices={runtime.has_tts_voices}",
            metadata={
                "channel": "live_ws",
                "provider": runtime.provider,
                "has_tts_voices": runtime.has_tts_voices,
            },
        )
        await self._send_json(
            runtime.websocket,
            {
                "type": "session.configured",
                "session_id": runtime.session_id,
                "language_mode": runtime.language_mode,
                "provider": runtime.provider,
                "has_tts_voices": runtime.has_tts_voices,
            },
            runtime=runtime,
        )

    async def _handle_client_text_input(
        self, runtime: _LiveSessionRuntime, payload: LiveTextInputPayload
    ) -> None:
        if runtime.session_status != "active":
            code = "SESSION_COMPLETED" if runtime.session_status == "completed" else "SESSION_PAUSED"
            msg = (
                "This conversation is already completed — please start a new session to continue (SESSION_COMPLETED)."
                if runtime.session_status == "completed"
                else "This conversation is paused — tap Resume whenever you are ready to continue (SESSION_PAUSED)."
            )
            await self._send_json(
                runtime.websocket,
                build_error_event(code=code, message=msg),
                runtime=runtime,
            )
            return

        clean_text = self.language.normalize_nfc(payload.text).strip()
        if not clean_text:
            return

        effective_mode: LanguageMode = payload.language_mode or runtime.language_mode or "hinglish"
        if payload.language_mode is not None and payload.language_mode != runtime.language_mode:
            synced = await self._sync_runtime_language_mode(
                runtime,
                effective_mode,
                emit_configured=False,
                log_event=True,
            )
            if not synced:
                return
        else:
            runtime.language_mode = effective_mode

        self._enqueue_ws_log(
            runtime,
            speaker="user",
            source="live_ws",
            event_type="ws.text_input",
            is_final=True,
            language=effective_mode,
            raw_text=clean_text,
            metadata={"channel": "live_ws", "provider": runtime.provider},
        )

        # Interrupt any active output before handling new text turn
        if runtime.active_playback is not None or runtime.active_cloud_response_id is not None:
            await self._cancel_active_playback(
                runtime,
                emit_interrupted=True,
                reason="text_input",
                commit_interrupted=True,
                emit_listening=False,
            )
            if runtime.session_status != "active" or runtime.disconnected:
                return

        if runtime.provider == "local":
            try:
                prepared = await asyncio.to_thread(
                    self._prepare_local_turn_reply_sync,
                    session_id=runtime.session_id,
                    profile_id=runtime.profile_id,
                    user_text=clean_text,
                    audio_id=None,
                    requested_lang=effective_mode,
                )
            except BiographerAppError as exc:
                if exc.code == "SESSION_PAUSED":
                    runtime.session_status = "paused"
                await self._send_json(
                    runtime.websocket,
                    build_error_event(
                        code=exc.code,
                        message=redact_secrets(exc.message, runtime.extra_secrets),
                    ),
                    runtime=runtime,
                )
                return

            if runtime.session_status != "active" or runtime.disconnected:
                return

            self._start_local_playback(
                runtime,
                text=prepared["assistant_text"],
                tts_hints=prepared["tts_hints"],
                affect_tag=prepared["assistant_affect"],
                commit_on_finish=True,
                user_text=prepared["user_text"],
                audio_id=None,
                transcript_status="none",
            )
            return

        # Cloud provider
        prev_text = runtime.pending_user.text
        prev_audio_id = runtime.pending_user.audio_id
        prev_status = runtime.pending_user.transcript_status
        try:
            if runtime.adapter is None or runtime.upstream_conn is None:
                await self._open_cloud_upstream(runtime)
            if runtime.session_status != "active" or runtime.disconnected:
                return
            runtime.pending_user.append_text(clean_text, "none")
            if isinstance(runtime.adapter, GeminiLiveAdapter):
                await runtime.adapter.send_text(
                    runtime.upstream_conn, clean_text, turn_complete=True
                )
            elif isinstance(runtime.adapter, OpenAIRealtimeAdapter):
                await runtime.adapter.send_text(
                    runtime.upstream_conn, clean_text, create_response=True
                )
        except BiographerAppError as exc:
            runtime.pending_user.text = prev_text
            runtime.pending_user.audio_id = prev_audio_id
            runtime.pending_user.transcript_status = prev_status
            await self._handle_cloud_send_failure(
                runtime,
                code=exc.code,
                message=exc.message,
            )
        except Exception as exc:
            runtime.pending_user.text = prev_text
            runtime.pending_user.audio_id = prev_audio_id
            runtime.pending_user.transcript_status = prev_status
            await self._handle_cloud_send_failure(
                runtime,
                code="LLM_UPSTREAM_ERROR",
                message=f"Could not send your message to the cloud voice service ({exc}). You can continue in Local mode or try again.",
            )

    async def _handle_client_input_commit(
        self, runtime: _LiveSessionRuntime, payload: LiveInputCommitPayload
    ) -> None:
        if runtime.session_status != "active":
            runtime.pcm_buffer.clear()
            runtime.final_captions.clear()
            runtime.interim_caption = ""
            code = "SESSION_COMPLETED" if runtime.session_status == "completed" else "SESSION_PAUSED"
            msg = (
                "This conversation is already completed — please start a new session to continue (SESSION_COMPLETED)."
                if runtime.session_status == "completed"
                else "This conversation is paused — tap Resume whenever you are ready to continue (SESSION_PAUSED)."
            )
            await self._send_json(
                runtime.websocket,
                build_error_event(code=code, message=msg),
                runtime=runtime,
            )
            return

        effective_mode: LanguageMode = payload.language_mode or runtime.language_mode or "hinglish"
        if payload.language_mode is not None and payload.language_mode != runtime.language_mode:
            synced = await self._sync_runtime_language_mode(
                runtime,
                effective_mode,
                emit_configured=False,
                log_event=True,
            )
            if not synced:
                return
        else:
            runtime.language_mode = effective_mode

        pcm_bytes = bytes(runtime.pcm_buffer)
        runtime.pcm_buffer.clear()

        caption_parts = [c.strip() for c in runtime.final_captions if c.strip()]
        if not caption_parts and runtime.interim_caption.strip():
            caption_parts.append(runtime.interim_caption.strip())
        runtime.final_captions.clear()
        runtime.interim_caption = ""

        hint_text = (
            self.language.normalize_nfc(payload.transcript_hint).strip()
            if payload.transcript_hint
            else ""
        )
        caption_text = self.language.normalize_nfc(" ".join(caption_parts)).strip()
        user_text = hint_text or caption_text

        even_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
        sample_count = even_len // 2
        duration_ms = int((sample_count * 1000) / _LOCAL_INPUT_SAMPLE_RATE)

        if runtime.provider == "local":
            if duration_ms < _LOCAL_MIN_UTTERANCE_MS:
                if not user_text:
                    # Ignore transient < 320ms clicks/beeps (AC-2 / INV-5)
                    return
                audio_id = None
                transcript_status: TranscriptStatus = (
                    "user_edited" if hint_text else "browser_caption"
                )
                self._enqueue_ws_log(
                    runtime,
                    speaker="user",
                    source="live_ws",
                    event_type="ws.input_commit",
                    is_final=True,
                    language=effective_mode,
                    raw_text=user_text,
                    audio_id=None,
                    metadata={
                        "channel": "live_ws",
                        "duration_ms": duration_ms,
                        "transcript_status": transcript_status,
                    },
                )
                await self._send_json(
                    runtime.websocket,
                    build_user_transcript_event(text=user_text, is_final=True),
                    runtime=runtime,
                )
            else:
                wav_bytes = _build_wav_bytes(
                    pcm_bytes[:even_len],
                    sample_rate=_LOCAL_INPUT_SAMPLE_RATE,
                    channels=1,
                )
                try:
                    asset = await asyncio.to_thread(
                        self.audio.save_upload,
                        runtime.profile_id,
                        "live_utterance.wav",
                        "audio/wav",
                        wav_bytes,
                        duration_ms,
                    )
                except BiographerAppError as exc:
                    await self._send_json(
                        runtime.websocket,
                        build_error_event(
                            code=exc.code,
                            message=redact_secrets(exc.message, runtime.extra_secrets),
                        ),
                        runtime=runtime,
                    )
                    return
                if runtime.session_status != "active" or runtime.disconnected:
                    return
                audio_id = asset.id
                if user_text:
                    transcript_status = (
                        "user_edited" if hint_text else "browser_caption"
                    )
                    self._enqueue_ws_log(
                        runtime,
                        speaker="user",
                        source="live_ws",
                        event_type="ws.input_commit",
                        is_final=True,
                        language=effective_mode,
                        raw_text=user_text,
                        audio_id=audio_id,
                        metadata={
                            "channel": "live_ws",
                            "duration_ms": duration_ms,
                            "transcript_status": transcript_status,
                        },
                    )
                    await self._send_json(
                        runtime.websocket,
                        build_user_transcript_event(text=user_text, is_final=True),
                        runtime=runtime,
                    )
                else:
                    # INV-8: Honest transcript_status='none' when no caption exists
                    transcript_status = "none"
                    self._enqueue_ws_log(
                        runtime,
                        speaker="user",
                        source="live_ws",
                        event_type="ws.input_commit",
                        is_final=True,
                        language=effective_mode,
                        raw_text="",
                        audio_id=audio_id,
                        metadata={
                            "channel": "live_ws",
                            "duration_ms": duration_ms,
                            "transcript_status": "none",
                        },
                    )

            if runtime.active_playback is not None:
                await self._cancel_active_playback(
                    runtime,
                    emit_interrupted=True,
                    reason="new_utterance",
                    commit_interrupted=True,
                    emit_listening=False,
                )
                if runtime.session_status != "active" or runtime.disconnected:
                    return

            try:
                prepared = await asyncio.to_thread(
                    self._prepare_local_turn_reply_sync,
                    session_id=runtime.session_id,
                    profile_id=runtime.profile_id,
                    user_text=user_text,
                    audio_id=audio_id,
                    requested_lang=effective_mode,
                )
            except BiographerAppError as exc:
                if exc.code == "SESSION_PAUSED":
                    runtime.session_status = "paused"
                await self._send_json(
                    runtime.websocket,
                    build_error_event(
                        code=exc.code,
                        message=redact_secrets(exc.message, runtime.extra_secrets),
                    ),
                    runtime=runtime,
                )
                return

            if runtime.session_status != "active" or runtime.disconnected:
                return

            self._start_local_playback(
                runtime,
                text=prepared["assistant_text"],
                tts_hints=prepared["tts_hints"],
                affect_tag=prepared["assistant_affect"],
                commit_on_finish=True,
                user_text=prepared["user_text"],
                audio_id=audio_id,
                transcript_status=transcript_status,
            )
            return

        # Cloud mode input.commit: record optional browser/hint caption only if no cloud STT overwrote it
        cloud_status: TranscriptStatus = (
            "browser_caption"
            if (user_text and not runtime.pending_user.text)
            else runtime.pending_user.transcript_status
        )
        self._enqueue_ws_log(
            runtime,
            speaker="user",
            source=runtime.provider,
            event_type="ws.input_commit",
            is_final=True,
            language=effective_mode,
            raw_text=user_text,
            audio_id=None,
            metadata={
                "channel": "live_ws",
                "duration_ms": duration_ms,
                "transcript_status": cloud_status,
            },
        )
        if user_text and not runtime.pending_user.text:
            runtime.pending_user.append_text(user_text, "browser_caption")

    async def _handle_client_pause(
        self, runtime: _LiveSessionRuntime, payload: LivePausePayload
    ) -> None:
        if payload.profile_id and payload.profile_id != runtime.profile_id:
            await self._send_json(
                runtime.websocket,
                build_error_event(
                    code="SESSION_NOT_FOUND",
                    message=f"Session '{runtime.session_id}' was not found.",
                ),
                runtime=runtime,
            )
            return

        partial_assistant = (
            payload.interrupted_assistant_text
            or runtime.cloud_assistant_transcript_buf.strip()
            or (
                runtime.active_playback.assistant_text
                if runtime.active_playback is not None and runtime.active_playback.delivered_output
                else None
            )
        )

        runtime.session_status = "paused"
        runtime.pcm_buffer.clear()
        runtime.final_captions.clear()
        runtime.interim_caption = ""

        await self._cancel_active_playback(
            runtime,
            emit_interrupted=False,
            reason=payload.reason or "session_paused",
            commit_interrupted=False,
            emit_listening=False,
        )

        req_kwargs: dict[str, Any] = {"profile_id": runtime.profile_id}
        if "draft_user_text" in payload.model_fields_set:
            req_kwargs["draft_user_text"] = payload.draft_user_text
        if "interrupted_assistant_text" in payload.model_fields_set or partial_assistant:
            req_kwargs["interrupted_assistant_text"] = partial_assistant
        if "reason" in payload.model_fields_set:
            req_kwargs["reason"] = payload.reason

        await runtime.flush_logs(timeout=2.0)
        try:
            pause_out = await asyncio.to_thread(
                self.biographer.pause_session,
                runtime.session_id,
                SessionPauseRequest(**req_kwargs),
            )
        except BiographerAppError as exc:
            await self._send_json(
                runtime.websocket,
                build_error_event(
                    code=exc.code,
                    message=redact_secrets(exc.message, runtime.extra_secrets),
                ),
                runtime=runtime,
            )
            return

        await runtime.flush_logs(timeout=2.0)
        await self._send_json(
            runtime.websocket,
            build_session_paused_event(pause_out.model_dump(mode="json")),
            runtime=runtime,
        )
        await self._send_json(
            runtime.websocket,
            build_live_state_event("paused"),
            runtime=runtime,
        )

    async def _handle_client_resume(
        self, runtime: _LiveSessionRuntime, payload: LiveResumePayload
    ) -> None:
        if payload.profile_id and payload.profile_id != runtime.profile_id:
            await self._send_json(
                runtime.websocket,
                build_error_event(
                    code="SESSION_NOT_FOUND",
                    message=f"Session '{runtime.session_id}' was not found.",
                ),
                runtime=runtime,
            )
            return

        try:
            resume_out = await asyncio.to_thread(
                self.biographer.resume_session,
                runtime.session_id,
                SessionResumeRequest(
                    profile_id=runtime.profile_id,
                    selected_thread=payload.selected_thread,
                ),
            )
        except BiographerAppError as exc:
            await self._send_json(
                runtime.websocket,
                build_error_event(
                    code=exc.code,
                    message=redact_secrets(exc.message, runtime.extra_secrets),
                ),
                runtime=runtime,
            )
            return

        runtime.session_status = resume_out.session.status
        runtime.pcm_buffer.clear()
        runtime.final_captions.clear()
        runtime.interim_caption = ""

        if runtime.provider in ("gemini", "openai") and runtime.upstream_conn is None:
            runtime.system_instructions = await asyncio.to_thread(
                self._refresh_system_instructions_sync,
                session_id=runtime.session_id,
                profile_id=runtime.profile_id,
                language_mode=runtime.language_mode,
            )
            try:
                await self._open_cloud_upstream(runtime)
            except BiographerAppError as exc:
                await self._send_json(
                    runtime.websocket,
                    build_error_event(
                        code=exc.code,
                        message=redact_secrets(exc.message, runtime.extra_secrets),
                    ),
                    runtime=runtime,
                )
                return
            if runtime.session_status != "active" or runtime.disconnected:
                return

        await self._send_json(
            runtime.websocket,
            build_session_resumed_event(resume_out.model_dump(mode="json")),
            runtime=runtime,
        )

        recap_turn = resume_out.resume_turn
        recap_text = recap_turn.text if recap_turn is not None else resume_out.resume_prompt
        recap_hints = (
            recap_turn.tts_hints
            if recap_turn is not None
            else self.language.build_tts_hints(
                recap_text,
                self.language.resolve_adaptive_language(recap_text, runtime.language_mode),
                resume_out.thread_snapshot.get("paused_affect", "neutral_detail"),
            )
        )
        recap_affect: AffectTag = (
            recap_turn.affect_tag
            if recap_turn is not None
            else resume_out.thread_snapshot.get("paused_affect", "neutral_detail")
        )
        await self._deliver_existing_turn(
            runtime,
            text=recap_text,
            tts_hints=recap_hints,
            affect_tag=recap_affect,
            turn_id=recap_turn.id if recap_turn is not None else None,
            priming_prefix="Session resumed. Recap already delivered to the user",
        )

    async def _handle_external_pause_async(
        self, runtime: _LiveSessionRuntime, pause_out: SessionPauseOut
    ) -> None:
        if runtime.disconnected:
            return
        runtime.session_status = "paused"
        runtime.pcm_buffer.clear()
        runtime.final_captions.clear()
        runtime.interim_caption = ""

        await self._cancel_active_playback(
            runtime,
            emit_interrupted=False,
            reason="external_pause",
            commit_interrupted=False,
            emit_listening=False,
        )
        await runtime.flush_logs(timeout=2.0)
        await self._send_json(
            runtime.websocket,
            build_session_paused_event(pause_out.model_dump(mode="json")),
            runtime=runtime,
        )
        await self._send_json(
            runtime.websocket,
            build_live_state_event("paused"),
            runtime=runtime,
        )

    async def handle_websocket(self, websocket: WebSocket, session_id: str) -> None:
        """Serve full-duplex /api/v1/sessions/{session_id}/live WebSocket connections."""
        if self._has_forbidden_query_secret(websocket):
            # INV-3: Accept first so close code 4401 propagates cleanly instead of 403/1006,
            # and never log query parameters.
            try:
                await websocket.accept()
            except (WebSocketDisconnect, RuntimeError, OSError):
                return
            await self._send_json(
                websocket,
                build_error_event(
                    code="WS_QUERY_SECRET_FORBIDDEN",
                    message="For your security, API keys cannot be passed in the connection address (WS_QUERY_SECRET_FORBIDDEN).",
                ),
            )
            await self._close_ws(websocket, code=4401, reason="Query secret forbidden")
            return

        try:
            await websocket.accept()
        except (WebSocketDisconnect, RuntimeError, OSError):
            return

        # Require first client frame to be a valid JSON session.start frame (INV-2)
        try:
            first_msg = await websocket.receive()
        except WebSocketDisconnect:
            return
        except Exception:
            await self._close_ws(websocket, code=4401, reason="Receive failed")
            return

        if first_msg.get("type") == "websocket.disconnect":
            return

        raw_first_text = first_msg.get("text")
        if raw_first_text is None:
            await self._send_json(
                websocket,
                build_error_event(
                    code="SESSION_START_REQUIRED",
                    message="First WebSocket frame must be a JSON 'session.start' event.",
                ),
            )
            await self._close_ws(websocket, code=4401, reason="session.start required")
            return

        try:
            raw_obj = json.loads(raw_first_text)
        except json.JSONDecodeError:
            await self._send_json(
                websocket,
                build_error_event(
                    code="SESSION_START_REQUIRED",
                    message="Malformed JSON in initial 'session.start' frame.",
                ),
            )
            await self._close_ws(websocket, code=4401, reason="session.start required")
            return

        if not isinstance(raw_obj, dict):
            await self._send_json(
                websocket,
                build_error_event(
                    code="SESSION_START_REQUIRED",
                    message="Initial frame must be a JSON 'session.start' object.",
                ),
            )
            await self._close_ws(websocket, code=4401, reason="session.start required")
            return

        # Pre-extract raw ephemeral key for redaction even if validation fails
        raw_ephemeral = (
            raw_obj.get("ephemeral_api_key")
            if isinstance(raw_obj.get("ephemeral_api_key"), str)
            else None
        )
        pre_secrets = self._collect_extra_secrets(ephemeral_api_key=raw_ephemeral)

        try:
            parsed_start = parse_live_client_event(raw_obj)
        except ValidationError as exc:
            safe_msg = redact_secrets(
                f"Could not start the voice session cleanly ({exc.errors()[0].get('msg', 'validation failed')}). Please reconnect and try again (SESSION_START_REQUIRED).",
                pre_secrets,
            )
            await self._send_json(
                websocket,
                build_error_event(code="SESSION_START_REQUIRED", message=safe_msg),
            )
            await self._close_ws(websocket, code=4401, reason="session.start required")
            return

        if not isinstance(parsed_start, LiveSessionStartPayload):
            await self._send_json(
                websocket,
                build_error_event(
                    code="SESSION_START_REQUIRED",
                    message="First WebSocket frame must have type 'session.start'.",
                ),
            )
            await self._close_ws(websocket, code=4401, reason="session.start required")
            return

        start: LiveSessionStartPayload = parsed_start

        try:
            bootstrap = await asyncio.to_thread(
                self._load_session_bootstrap_sync, session_id, start
            )
        except BiographerAppError as exc:
            safe_msg = redact_secrets(exc.message, pre_secrets)
            await self._send_json(
                websocket,
                build_error_event(code=exc.code, message=safe_msg),
            )
            close_code = 4404 if exc.status_code == 404 else 4401
            await self._close_ws(websocket, code=close_code, reason=exc.code)
            return

        session: SessionOut = bootstrap["session"]
        turns: list[TurnOut] = bootstrap["turns"]
        profile = bootstrap["profile"]
        stored: StoredSettingsSecret = bootstrap["stored"]
        memories: list[MemoryItemOut] = bootstrap["memories"]

        extra_secrets = self._collect_extra_secrets(
            ephemeral_api_key=start.ephemeral_api_key,
            stored_api_key=stored.api_key,
        )

        if session.status == "completed":
            await self._send_json(
                websocket,
                build_error_event(
                    code="SESSION_COMPLETED",
                    message=f"Session '{session_id}' is already completed.",
                ),
            )
            await self._close_ws(websocket, code=4409, reason="SESSION_COMPLETED")
            return

        resolved_provider: ProviderName = start.provider or stored.provider or "local"
        resolved_mode: InteractionMode = (
            start.interaction_mode or stored.interaction_mode or "live_audio"
        )
        resolved_lang: LanguageMode = (
            start.language_mode
            or session.language_mode
            or profile.preferred_language
            or "hinglish"
        )

        clean_start_model = (
            start.model.strip() if start.model and start.model.strip() else None
        )
        stored_live_model = (
            stored.live_model
            if stored.provider == resolved_provider and stored.live_model
            else None
        )
        resolved_model = (
            clean_start_model
            or stored_live_model
            or DEFAULT_LIVE_MODELS.get(resolved_provider)
            or DEFAULT_PROVIDER_MODELS.get(resolved_provider)
        )

        clean_start_voice = (
            start.voice.strip() if start.voice and start.voice.strip() else None
        )
        stored_live_voice = (
            stored.live_voice
            if stored.provider == resolved_provider and stored.live_voice
            else None
        )
        resolved_voice = (
            clean_start_voice
            or stored_live_voice
            or DEFAULT_LIVE_VOICES.get(resolved_provider)
        )

        if resolved_provider == "anthropic":
            await self._send_json(
                websocket,
                build_error_event(
                    code="UNSUPPORTED_LIVE_PROVIDER",
                    message=redact_secrets(
                        "Anthropic does not support live realtime voice streaming — please use Text & Voice Clip or switch provider in Settings (UNSUPPORTED_LIVE_PROVIDER).",
                        extra_secrets,
                    ),
                ),
            )
            await self._close_ws(
                websocket, code=4422, reason="UNSUPPORTED_LIVE_PROVIDER"
            )
            return

        resolved_api_key: str | None = None
        resolved_base_url: str | None = None
        if resolved_provider in ("gemini", "openai"):
            clean_ephemeral = (
                start.ephemeral_api_key.strip()
                if isinstance(start.ephemeral_api_key, str)
                and start.ephemeral_api_key.strip()
                and not is_masked_hint(start.ephemeral_api_key)
                else None
            )
            stored_key = stored.api_key if stored.provider == resolved_provider else None
            env_key = resolve_env_key(resolved_provider)
            resolved_api_key = clean_ephemeral or stored_key or env_key
            extra_secrets = self._collect_extra_secrets(
                ephemeral_api_key=start.ephemeral_api_key,
                stored_api_key=stored.api_key,
                resolved_api_key=resolved_api_key,
            )
            if not resolved_api_key:
                await self._send_json(
                    websocket,
                    build_error_event(
                        code="LLM_AUTH_ERROR",
                        message=f"An API key is needed for '{resolved_provider}' — please check Settings or switch to Local mode (LLM_AUTH_ERROR).",
                    ),
                )
                await self._close_ws(websocket, code=4401, reason="LLM_AUTH_ERROR")
                return
            resolved_base_url = (
                stored.base_url if stored.provider == resolved_provider else None
            )

        # Handle paused session with action == "resume" before building instructions/opening upstream
        resumed_on_start = None
        if session.status == "paused" and start.action == "resume":
            try:
                resumed_on_start = await asyncio.to_thread(
                    self.biographer.resume_session,
                    session_id,
                    SessionResumeRequest(profile_id=start.profile_id),
                )
                session = resumed_on_start.session
                detail_after = await asyncio.to_thread(
                    self.biographer.get_session_detail, session_id
                )
                turns = detail_after.turns
            except BiographerAppError as exc:
                await self._send_json(
                    websocket,
                    build_error_event(
                        code=exc.code,
                        message=redact_secrets(exc.message, extra_secrets),
                    ),
                )
                await self._close_ws(websocket, code=4409, reason=exc.code)
                return

        system_instructions = self._build_live_system_instructions(
            session=session,
            requested_lang=resolved_lang,
            memories=memories,
            turns=turns,
            unexplored_eras=bootstrap.get("unexplored_eras"),
        )

        loop = asyncio.get_running_loop()
        runtime = _LiveSessionRuntime(
            session_id=session_id,
            profile_id=start.profile_id,
            websocket=websocket,
            loop=loop,
            interaction_mode=resolved_mode,
            language_mode=resolved_lang,
            provider=resolved_provider,
            model=resolved_model,
            voice=resolved_voice,
            has_tts_voices=bool(start.client_capabilities.has_tts_voices),
            session_status=session.status,
            extra_secrets=extra_secrets,
            resolved_api_key=resolved_api_key,
            resolved_base_url=resolved_base_url,
            system_instructions=system_instructions,
        )

        runtime.log_worker_task = asyncio.create_task(self._log_writer_loop(runtime))

        def _on_external_pause(pause_out: SessionPauseOut) -> None:
            runtime.session_status = "paused"
            runtime.pcm_buffer.clear()
            runtime.final_captions.clear()
            runtime.interim_caption = ""
            task = asyncio.create_task(
                self._handle_external_pause_async(runtime, pause_out)
            )
            runtime.background_tasks.add(task)
            task.add_done_callback(runtime.background_tasks.discard)

        handle = _ActiveConnectionHandle(
            loop=loop,
            pause_callback=_on_external_pause,
        )
        self._register_handle(session_id, handle)

        try:
            # Open cloud upstream when session is active (if paused, wait until session.resume)
            if runtime.session_status == "active" and resolved_provider in ("gemini", "openai"):
                try:
                    await self._open_cloud_upstream(runtime)
                except BiographerAppError as exc:
                    safe_msg = redact_secrets(exc.message, extra_secrets)
                    await self._send_json(
                        websocket,
                        build_error_event(code=exc.code, message=safe_msg),
                        runtime=runtime,
                    )
                    close_code = (
                        4401
                        if exc.code == "LLM_AUTH_ERROR"
                        else 4422
                        if exc.status_code == 422
                        else 1011
                    )
                    await self._close_ws(
                        websocket, code=close_code, reason=exc.code, runtime=runtime
                    )
                    return
                except Exception as exc:  # pragma: no cover - defensive secret scrub
                    safe_msg = redact_secrets(
                        f"Failed to connect live upstream: {exc}", extra_secrets
                    )
                    logger.warning("Live upstream connect failed: %s", safe_msg)
                    await self._send_json(
                        websocket,
                        build_error_event(code="LLM_UPSTREAM_ERROR", message=safe_msg),
                        runtime=runtime,
                    )
                    await self._close_ws(
                        websocket, code=1011, reason="LLM_UPSTREAM_ERROR", runtime=runtime
                    )
                    return

            await self._send_json(
                websocket,
                build_session_ready_event(
                    session_id=session.id,
                    profile_id=session.profile_id,
                    provider=resolved_provider,
                    model=resolved_model,
                    interaction_mode=resolved_mode,
                    language_mode=resolved_lang,
                    status=runtime.session_status,
                    capabilities={
                        "audio_in": True,
                        "audio_out": True,
                        "barge_in": True,
                        "pause_resume": True,
                        "voice": resolved_voice,
                    },
                ),
                runtime=runtime,
            )

            if runtime.session_status == "paused":
                await self._send_json(
                    websocket,
                    build_live_state_event("paused"),
                    runtime=runtime,
                )
            elif resumed_on_start is not None:
                await self._send_json(
                    websocket,
                    build_session_resumed_event(resumed_on_start.model_dump(mode="json")),
                    runtime=runtime,
                )
                recap_turn = resumed_on_start.resume_turn
                recap_text = (
                    recap_turn.text
                    if recap_turn is not None
                    else resumed_on_start.resume_prompt
                )
                recap_hints = (
                    recap_turn.tts_hints
                    if recap_turn is not None
                    else self.language.build_tts_hints(
                        recap_text,
                        self.language.resolve_adaptive_language(recap_text, resolved_lang),
                        resumed_on_start.thread_snapshot.get(
                            "paused_affect", "neutral_detail"
                        ),
                    )
                )
                recap_affect: AffectTag = (
                    recap_turn.affect_tag
                    if recap_turn is not None
                    else resumed_on_start.thread_snapshot.get(
                        "paused_affect", "neutral_detail"
                    )
                )
                await self._deliver_existing_turn(
                    runtime,
                    text=recap_text,
                    tts_hints=recap_hints,
                    affect_tag=recap_affect,
                    turn_id=recap_turn.id if recap_turn is not None else None,
                    priming_prefix="Session resumed. Recap already delivered to the user",
                )
            elif start.speak_recap_turn_id:
                recap_turn = next(
                    (
                        t
                        for t in turns
                        if t.id == start.speak_recap_turn_id
                        and t.role == "assistant"
                        and t.profile_id == start.profile_id
                    ),
                    None,
                )
                if recap_turn is not None:
                    await self._deliver_existing_turn(
                        runtime,
                        text=recap_turn.text,
                        tts_hints=recap_turn.tts_hints,
                        affect_tag=recap_turn.affect_tag,
                        turn_id=recap_turn.id,
                        priming_prefix="Session resumed. Recap already delivered to the user",
                    )
                else:
                    await self._send_json(
                        websocket,
                        build_live_state_event("listening"),
                        runtime=runtime,
                    )
            elif start.action == "resume":
                # Session was already active (e.g. REST /resume without speak_recap_turn_id):
                # deliver recap prompt or latest assistant turn without inserting a duplicate turn
                resume_out = await asyncio.to_thread(
                    self.biographer.resume_session,
                    session_id,
                    SessionResumeRequest(profile_id=start.profile_id),
                )
                await self._send_json(
                    websocket,
                    build_session_resumed_event(resume_out.model_dump(mode="json")),
                    runtime=runtime,
                )
                recap_affect = resume_out.thread_snapshot.get(
                    "paused_affect", "neutral_detail"
                )
                await self._deliver_existing_turn(
                    runtime,
                    text=resume_out.resume_prompt,
                    tts_hints=self.language.build_tts_hints(
                        resume_out.resume_prompt,
                        self.language.resolve_adaptive_language(
                            resume_out.resume_prompt, resolved_lang
                        ),
                        recap_affect,
                    ),
                    affect_tag=recap_affect,
                    turn_id=None,
                    priming_prefix="Session resumed. Recap already delivered to the user",
                )
            elif start.action == "greeting":
                turn0 = next(
                    (t for t in turns if t.turn_index == 0 and t.role == "assistant"),
                    None,
                )
                if turn0 is not None:
                    await self._deliver_existing_turn(
                        runtime,
                        text=turn0.text,
                        tts_hints=turn0.tts_hints,
                        affect_tag=turn0.affect_tag,
                        turn_id=turn0.id,
                        priming_prefix="Session started. Opening greeting already delivered to the user",
                    )
                else:
                    await self._send_json(
                        websocket,
                        build_live_state_event("listening"),
                        runtime=runtime,
                    )
            else:
                await self._send_json(
                    websocket,
                    build_live_state_event("listening"),
                    runtime=runtime,
                )

            async def _client_receive_loop() -> None:
                while not runtime.disconnected:
                    try:
                        msg = await websocket.receive()
                    except WebSocketDisconnect:
                        runtime.disconnected = True
                        break
                    except RuntimeError:
                        runtime.disconnected = True
                        break

                    if msg.get("type") == "websocket.disconnect":
                        runtime.disconnected = True
                        break

                    raw_bytes = msg.get("bytes")
                    if raw_bytes is not None:
                        if runtime.session_status != "active" or not raw_bytes:
                            continue
                        if runtime.provider == "local":
                            max_pcm_cap = max(65536, self.config.max_audio_bytes - 44)
                            if len(runtime.pcm_buffer) + len(raw_bytes) <= max_pcm_cap:
                                runtime.pcm_buffer.extend(raw_bytes)
                        elif runtime.adapter is not None and runtime.upstream_conn is not None:
                            try:
                                await runtime.adapter.send_audio(runtime.upstream_conn, raw_bytes)
                            except BiographerAppError as exc:
                                await self._handle_cloud_send_failure(
                                    runtime,
                                    code=exc.code,
                                    message=exc.message,
                                )
                            except Exception as exc:
                                await self._handle_cloud_send_failure(
                                    runtime,
                                    code="LLM_UPSTREAM_ERROR",
                                    message=f"Could not send live audio to the cloud voice service ({exc}). You can continue in Local mode or try again.",
                                )
                        continue

                    raw_text = msg.get("text")
                    if raw_text is None:
                        continue

                    try:
                        frame_dict = json.loads(raw_text)
                        if not isinstance(frame_dict, dict):
                            raise ValueError("WebSocket JSON frame must be an object.")
                        ev = parse_live_client_event(frame_dict)
                    except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                        safe_err = redact_secrets(
                            f"Invalid live client event: {exc}", extra_secrets
                        )
                        await self._send_json(
                            websocket,
                            build_error_event(code="VALIDATION_ERROR", message=safe_err),
                            runtime=runtime,
                        )
                        continue

                    if isinstance(ev, LivePingPayload):
                        await self._send_json(
                            websocket,
                            build_pong_event(ts=ev.ts),
                            runtime=runtime,
                        )
                    elif isinstance(ev, LiveBargeInPayload):
                        await self._cancel_active_playback(
                            runtime,
                            emit_interrupted=True,
                            reason=ev.reason or "barge_in",
                            commit_interrupted=True,
                            emit_listening=True,
                            requested_response_id=ev.response_id,
                        )
                    elif isinstance(ev, LiveUserTranscriptPayload):
                        if runtime.session_status != "active":
                            continue
                        clean_cap = self.language.normalize_nfc(ev.text).strip()
                        if clean_cap:
                            if ev.is_final:
                                runtime.final_captions.append(clean_cap)
                                runtime.interim_caption = ""
                            else:
                                runtime.interim_caption = clean_cap
                            self._enqueue_ws_log(
                                runtime,
                                speaker="user",
                                source="browser_stt",
                                event_type=(
                                    "ws.user_caption_final"
                                    if ev.is_final
                                    else "ws.user_caption_interim"
                                ),
                                is_final=bool(ev.is_final),
                                language=runtime.language_mode,
                                raw_text=clean_cap,
                                metadata={"channel": "live_ws"},
                            )
                    elif isinstance(ev, LiveSessionConfigPayload):
                        await self._handle_client_session_config(runtime, ev)
                    elif isinstance(ev, LiveTextInputPayload):
                        await self._handle_client_text_input(runtime, ev)
                    elif isinstance(ev, LiveInputCommitPayload):
                        await self._handle_client_input_commit(runtime, ev)
                    elif isinstance(ev, LivePausePayload):
                        await self._handle_client_pause(runtime, ev)
                    elif isinstance(ev, LiveResumePayload):
                        await self._handle_client_resume(runtime, ev)

            client_task = asyncio.create_task(_client_receive_loop())
            shutdown_task = asyncio.create_task(runtime.shutdown_event.wait())
            try:
                done, _pending = await asyncio.wait(
                    {client_task, shutdown_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if client_task in done:
                    client_task.result()
            finally:
                for waiter in (client_task, shutdown_task):
                    if not waiter.done():
                        waiter.cancel()
                        with suppress(asyncio.CancelledError):
                            await waiter
        except asyncio.CancelledError:
            raise
        except BiographerAppError as exc:
            safe_msg = redact_secrets(exc.message, runtime.extra_secrets)
            await self._send_json(
                websocket,
                build_error_event(code=exc.code, message=safe_msg),
                runtime=runtime,
            )
            await self._close_ws(
                websocket,
                code=4401 if exc.code == "LLM_AUTH_ERROR" else 1011,
                reason=exc.code,
                runtime=runtime,
            )
        except Exception as exc:  # pragma: no cover - defensive secret scrub
            safe_msg = redact_secrets(
                f"Live session error: {exc}", runtime.extra_secrets
            )
            logger.warning("Unexpected live WS session error: %s", safe_msg)
            await self._send_json(
                websocket,
                build_error_event(code="INTERNAL_LIVE_ERROR", message=safe_msg),
                runtime=runtime,
            )
            await self._close_ws(
                websocket, code=1011, reason="INTERNAL_LIVE_ERROR", runtime=runtime
            )
        finally:
            self._unregister_handle(session_id, handle)
            runtime.disconnected = True
            with suppress(asyncio.CancelledError):
                await runtime.flush_logs(timeout=2.0)
            if runtime.active_playback is not None and runtime.active_playback.task is not None:
                if not runtime.active_playback.task.done():
                    runtime.active_playback.task.cancel()
                    with suppress(asyncio.CancelledError):
                        await runtime.active_playback.task
                runtime.active_playback = None
            if runtime.cloud_reader_task is not None:
                if not runtime.cloud_reader_task.done():
                    runtime.cloud_reader_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await runtime.cloud_reader_task
                runtime.cloud_reader_task = None
            for bg_task in list(runtime.background_tasks):
                if not bg_task.done():
                    bg_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await bg_task
            runtime.background_tasks.clear()
            if runtime.upstream_conn is not None:
                try:
                    await runtime.upstream_conn.close()
                except Exception:
                    pass
                runtime.upstream_conn = None
            with suppress(asyncio.CancelledError):
                await self._stop_log_worker(runtime, timeout=2.0)
