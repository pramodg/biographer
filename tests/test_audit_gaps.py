"""Regression suite covering AC-2 (a)-(i) audit gaps against real SQLite, Uvicorn & boundary spies."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import wsproto
from wsproto.events import AcceptConnection, Request, TextMessage

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.db.store import SqliteStore
from app.schemas.api import (
    AnnotationCreate,
    BiographerAppError,
    BookCompileRequest,
    ChapterExpandRequest,
    MemoryItemOut,
    ProfileCreate,
    SessionCreate,
    SessionPauseRequest,
    SessionResumeRequest,
    SessionOut,
    SettingsUpdate,
    TurnCreate,
    TurnOut,
)
from app.services.audio import AudioService
from app.services.biographer import BiographerEngine, LocalBiographerEngine
from app.services.book import BookService
from app.services.language import LanguageService
from app.services.live_providers import (
    DefaultLiveUpstreamTransport,
    GeminiLiveAdapter,
    OpenAIRealtimeAdapter,
    WsprotoUpstreamConnection,
)
from app.services.live_session import LiveSessionService
from app.services.llm_providers import LLMProviderClient
from app.services.memory import MemoryService
from tests.test_live_m3_session import (
    _RealWsTestClient,
    _http_json,
    _make_pcm16_samples,
    _running_server,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class _FakeHttpResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._bytes = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _LegacySpyConnection:
    def __init__(self, incoming: list[dict[str, Any]] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: list[dict[str, Any]] = list(incoming or [])
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)

    async def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        _ = timeout
        if self.incoming:
            return self.incoming.pop(0)
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True


class _LegacySpyTransportNoProvider:
    """Legacy transport spy whose connect() signature lacks 'provider' (DP-4 compatibility)."""

    def __init__(self, conn: _LegacySpyConnection) -> None:
        self.conn = conn
        self.calls: list[dict[str, Any]] = []

    async def connect(
        self,
        url: str,
        *,
        headers: dict[str, str],
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
        extra_secrets: tuple[str, ...] = (),
    ) -> _LegacySpyConnection:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "connect_timeout": connect_timeout,
                "idle_timeout": idle_timeout,
                "extra_secrets": tuple(extra_secrets),
            }
        )
        return self.conn


class _FailingSendAdapter:
    """Boundary adapter spy raising on send_audio / send_text to test 50fps error isolation."""

    def __init__(self, error_on_audio: Exception | None = None, error_on_text: Exception | None = None) -> None:
        self.error_on_audio = error_on_audio
        self.error_on_text = error_on_text
        self.audio_calls = 0
        self.text_calls = 0

    async def connect(self, **_kwargs: Any) -> _LegacySpyConnection:
        return _LegacySpyConnection()

    async def send_audio(self, conn: Any, pcm16_16k: bytes) -> None:
        _ = (conn, pcm16_16k)
        self.audio_calls += 1
        if self.error_on_audio is not None:
            raise self.error_on_audio

    async def send_text(self, conn: Any, text: str, **_kwargs: Any) -> None:
        _ = (conn, text)
        self.text_calls += 1
        if self.error_on_text is not None:
            raise self.error_on_text

    async def receive_events(self, conn: Any):
        _ = conn
        if False:
            yield {}
        await asyncio.sleep(30.0)

    async def close(self, conn: Any) -> None:
        if conn is not None:
            await conn.close()


class _StallingStreamWriter:
    """Fake asyncio.StreamWriter whose drain() and/or wait_closed() stall indefinitely."""

    def __init__(self, *, stall_drain: bool = True, stall_wait_closed: bool = True) -> None:
        self.stall_drain = stall_drain
        self.stall_wait_closed = stall_wait_closed
        self.written: list[bytes] = []
        self._closing = False
        self.close_called = False

    def write(self, data: bytes) -> None:
        self.written.append(bytes(data))

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True
        self.close_called = True

    async def drain(self) -> None:
        if self.stall_drain:
            await asyncio.sleep(30.0)

    async def wait_closed(self) -> None:
        if self.stall_wait_closed:
            await asyncio.sleep(30.0)


def _memory_out(
    *,
    mem_id: str | None = None,
    profile_id: str = "prof-1",
    item_type: str = "person",
    label: str = "Nani",
    canonical_key: str = "nani",
    status: str = "active",
    emotional_valence: str = "warm",
    aliases: list[str] | None = None,
    era: str | None = "bachpan",
    mention_count: int = 1,
    last_prompted_session_id: str | None = None,
) -> MemoryItemOut:
    now = _utc_now()
    return MemoryItemOut(
        id=mem_id or str(uuid.uuid4()),
        profile_id=profile_id,
        item_type=item_type,  # type: ignore[arg-type]
        label=label,
        canonical_key=canonical_key,
        aliases=aliases or [],
        era=era,  # type: ignore[arg-type]
        emotional_valence=emotional_valence,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        mention_count=mention_count,
        last_prompted_session_id=last_prompted_session_id,
        attributes={},
        created_at=now,
        updated_at=now,
    )


class TestAuditGapsAC2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = AppConfig(
            db_path=self.root / "audit_gaps.db",
            media_dir=self.root / "media",
            live_connect_timeout_seconds=0.15,
        )
        init_db(self.cfg.db_path)
        self.store = SqliteStore(self.cfg)
        self.language = LanguageService()
        self.audio = AudioService(self.cfg)
        self.llm_client = LLMProviderClient(self.cfg)
        self.memory = MemoryService(self.cfg, self.language)
        self.biographer = BiographerEngine(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
        )
        self.book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _upload_webm(self, profile_id: str, payload: bytes = b"dummy-audio-payload") -> str:
        # Valid EBML WebM signature bytes + payload
        asset = self.audio.save_upload(
            profile_id,
            "clip.webm",
            "audio/webm",
            b"\x1a\x45\xdf\xa3" + payload,
            900,
        )
        return asset.id

    def test_ac2_a_live_ws_entity_anchoring_dp1_zero_write_compound_block_and_unnamed_skip(self) -> None:
        """AC-2(a) + DP-1: Live WS anchors on नानी/लखनऊ and unseen 1992/जयपुर/दादा without mutating SQLite before commit, blocks compound 'Nani — Lucknow', and pivots on unnamed hesitant_skip."""
        prof = self.store.create_profile(ProfileCreate(display_name="Meera", preferred_language="auto"))
        sess = self.biographer.create_session(prof.id, SessionCreate(language_mode="auto"))

        # 1. Verify MemoryService.preview_turn_memories performs ZERO SQLite writes
        with closing(get_connection(self.cfg.db_path)) as conn:
            before_count = conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0]
        preview = self.memory.preview_turn_memories(
            prof.id,
            sess.id,
            "1992 में जयपुर में दादा जी के साथ पतंग उड़ाते थे",
            "nostalgia_warm",
        )
        self.assertTrue(any(m.label in ("दादा", "जयपुर") or "1992" in str(m.attributes) for m in preview))
        with closing(get_connection(self.cfg.db_path)) as conn:
            after_count = conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0]
        self.assertEqual(before_count, 0)
        self.assertEqual(after_count, 0)

        # 2. Compound deferred "Nani — Lucknow" blocks "Nani" in LocalBiographerEngine._collect_anchors
        local_engine = LocalBiographerEngine(self.language)
        compound_deferred = _memory_out(
            profile_id=prof.id,
            item_type="open_thread",
            label="Nani — Lucknow",
            canonical_key="nani_lucknow",
            status="deferred",
        )
        active_nani = _memory_out(
            profile_id=prof.id,
            item_type="person",
            label="Nani",
            canonical_key="nani",
            status="active",
        )
        anchors = local_engine._collect_anchors(
            user_text="Bachpan mein Nani ke ghar jaate the",
            extracted_memories=[active_nani],
            all_memories=[compound_deferred, active_nani],
        )
        self.assertNotIn("Nani", anchors["people"])
        self.assertNotEqual(anchors["keyword"], "Nani")

        # 3. Real Uvicorn + WS test for both prompts + DP-1 streaming check + unnamed hesitant_skip pivot
        async def _run() -> None:
            with _running_server(self.cfg) as (port, base_url, _app):
                st, prof2 = _http_json(
                    f"{base_url}/profiles",
                    method="POST",
                    payload={"display_name": "Kiran", "preferred_language": "auto"},
                )
                self.assertEqual(st, 201)
                pid2 = prof2["id"]
                st_s, sess2 = _http_json(
                    f"{base_url}/profiles/{pid2}/sessions",
                    method="POST",
                    payload={"language_mode": "auto"},
                )
                self.assertEqual(st_s, 201)
                sid2 = sess2["id"]

                ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid2}/live")
                try:
                    await ws.send_json(
                        {
                            "type": "session.start",
                            "profile_id": pid2,
                            "action": "listen",
                            "interaction_mode": "live_audio",
                            "language_mode": "auto",
                            "provider": "local",
                            "client_capabilities": {"has_tts_voices": False},
                        }
                    )
                    await ws.recv_until(
                        lambda m, _a: m.get("type") == "live.state" and m.get("state") == "listening"
                    )

                    # Prompt A: Nani / Lucknow (must NOT fall back to verb "खेलते")
                    await ws.send_json(
                        {
                            "type": "text.input",
                            "text": "बचपन में लखनऊ में नानी के घर आम खाते थे और आँगन में खेलते थे।",
                            "language_mode": "auto",
                        }
                    )
                    ev_delta = await ws.recv_until(
                        lambda m, _a: m.get("type") == "assistant.transcript.done"
                    )
                    reply_a = "".join(
                        m.get("text", "")
                        for m in ev_delta
                        if m.get("type") in ("assistant.transcript.done", "assistant.speak")
                    )
                    self.assertTrue(
                        ("नानी" in reply_a or "लखनऊ" in reply_a),
                        f"Expected नानी or लखनऊ anchor, got: {reply_a!r}",
                    )
                    self.assertNotIn("खेलते", reply_a)

                    # DP-1: While PCM playback is still streaming (before audio.output.done),
                    # SQLite memory_items MUST still be empty for pid2!
                    with closing(get_connection(self.cfg.db_path)) as conn:
                        mid_stream_rows = conn.execute(
                            "SELECT label FROM memory_items WHERE profile_id = ?",
                            (pid2,),
                        ).fetchall()
                    self.assertEqual(
                        len(mid_stream_rows),
                        0,
                        f"DP-1 violated: memories mutated before commit_live_turn: {[r['label'] for r in mid_stream_rows]}",
                    )

                    await ws.recv_until(
                        lambda m, _a: m.get("type") == "live.state" and m.get("state") == "listening",
                        timeout=10.0,
                    )
                    with closing(get_connection(self.cfg.db_path)) as conn:
                        post_a_labels = {
                            r["label"]
                            for r in conn.execute(
                                "SELECT label FROM memory_items WHERE profile_id = ?",
                                (pid2,),
                            ).fetchall()
                        }
                    self.assertTrue({"नानी", "लखनऊ"} & post_a_labels, f"Expected committed memories, got {post_a_labels}")

                    # Prompt B: Unseen entity/year prompt (1992 / जयपुर / दादा)
                    await ws.send_json(
                        {
                            "type": "text.input",
                            "text": "1992 में जयपुर में दादा जी के साथ पतंग उड़ाते थे",
                            "language_mode": "auto",
                        }
                    )
                    ev_delta_b = await ws.recv_until(
                        lambda m, _a: m.get("type") == "assistant.transcript.done"
                    )
                    reply_b = "".join(
                        m.get("text", "")
                        for m in ev_delta_b
                        if m.get("type") in ("assistant.transcript.done", "assistant.speak")
                    )
                    self.assertTrue(
                        ("1992" in reply_b or "जयपुर" in reply_b or "दादा" in reply_b),
                        f"Expected 1992/जयपुर/दादा anchor, got: {reply_b!r}",
                    )
                    self.assertNotIn("उड़ाते", reply_b)

                    # DP-1: जयपुर/दादा must NOT exist in SQLite until playback finishes & commits
                    with closing(get_connection(self.cfg.db_path)) as conn:
                        mid_b_labels = {
                            r["label"]
                            for r in conn.execute(
                                "SELECT label FROM memory_items WHERE profile_id = ?",
                                (pid2,),
                            ).fetchall()
                        }
                    self.assertNotIn("जयपुर", mid_b_labels)
                    self.assertNotIn("दादा", mid_b_labels)

                    await ws.recv_until(
                        lambda m, _a: m.get("type") == "live.state" and m.get("state") == "listening",
                        timeout=10.0,
                    )
                    with closing(get_connection(self.cfg.db_path)) as conn:
                        post_b_labels = {
                            r["label"]
                            for r in conn.execute(
                                "SELECT label FROM memory_items WHERE profile_id = ?",
                                (pid2,),
                            ).fetchall()
                        }
                    self.assertTrue({"जयपुर", "दादा"} & post_b_labels)

                    # Mark जयपुर/दादा thread as last_prompted_session_id and add an unrelated active thread
                    with closing(get_connection(self.cfg.db_path)) as conn:
                        with begin_immediate(conn):
                            conn.execute(
                                """
                                UPDATE memory_items
                                SET last_prompted_session_id = ?
                                WHERE profile_id = ? AND item_type = 'open_thread'
                                """,
                                (sid2, pid2),
                            )
                            now = _utc_now()
                            conn.execute(
                                """
                                INSERT INTO memory_items (
                                    id, profile_id, item_type, label, canonical_key,
                                    aliases_json, era, emotional_valence, status,
                                    mention_count, last_prompted_session_id, attributes_json,
                                    created_at, updated_at
                                ) VALUES (?, ?, 'open_thread', 'College Hostel', 'college_hostel', '[]', 'youth', 'warm', 'active', 1, NULL, '{}', ?, ?)
                                """,
                                (str(uuid.uuid4()), pid2, now, now),
                            )

                    # Unnamed hesitant_skip must preview-defer the prompted thread & pivot away from it
                    await ws.send_json(
                        {
                            "type": "text.input",
                            "text": "Rehne do, iske baare mein baat nahi karni",
                            "language_mode": "auto",
                        }
                    )
                    ev_skip = await ws.recv_until(
                        lambda m, _a: m.get("type") == "live.state" and m.get("state") == "listening",
                        timeout=10.0,
                    )
                    skip_reply = "".join(
                        m.get("text", "")
                        for m in ev_skip
                        if m.get("type") in ("assistant.transcript.done", "assistant.speak")
                    )
                    self.assertIn("College Hostel", skip_reply)
                    self.assertNotIn("दादा", skip_reply)
                    self.assertNotIn("जयपुर", skip_reply)
                finally:
                    await ws.close()

        asyncio.run(_run())

    def test_ac2_b_live_instructions_hesitant_skip_not_overwritten_by_grief_while_turn0_primes(self) -> None:
        """AC-2(b): hesitant_skip is preserved over unrelated tender_grief memory, while empty-turn Turn-0 grief priming triggers."""
        live_svc = LiveSessionService(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            memory=self.memory,
            biographer=self.biographer,
        )
        now = _utc_now()
        sess = SessionOut(
            id="s1",
            profile_id="p1",
            session_number=1,
            title="Session 1",
            language_mode="auto",
            session_goal="Explore childhood",
            opening_hook="Tell me about childhood",
            target_thread_ids=[],
            status="active",
            paused_at=None,
            thread_snapshot={},
            created_at=now,
            updated_at=now,
        )
        grief_mem = _memory_out(
            profile_id="p1",
            item_type="theme",
            label="Hospital Loss",
            canonical_key="hospital_loss",
            emotional_valence="tender_grief",
            status="active",
        )

        # Case 1: Empty user turns (only Turn 0 assistant nostalgia_warm) -> grief priming triggers
        turn0 = TurnOut(
            id="t0",
            session_id="s1",
            profile_id="p1",
            turn_index=0,
            role="assistant",
            text="Namaste, aap kaise hain?",
            script_mode="hinglish",
            affect_tag="nostalgia_warm",
            audio_id=None,
            transcript_status="none",
            engine_used="local",
            provider="local",
            model=None,
            tts_hints={},
            created_at=now,
        )
        instr_turn0 = live_svc._build_live_system_instructions(
            session=sess,
            requested_lang="auto",
            memories=[grief_mem],
            turns=[turn0],
        )
        self.assertIn("grief or loss", instr_turn0)

        # Case 2: Explicit user hesitant_skip turn -> NOT overwritten by tender_grief memory
        user_skip = TurnOut(
            id="t1",
            session_id="s1",
            profile_id="p1",
            turn_index=1,
            role="user",
            text="Is baare mein baat nahi karni",
            script_mode="hinglish",
            affect_tag="hesitant_skip",
            audio_id=None,
            transcript_status="none",
            engine_used="local",
            provider="local",
            model=None,
            tts_hints={},
            created_at=now,
        )
        instr_skip = live_svc._build_live_system_instructions(
            session=sess,
            requested_lang="auto",
            memories=[grief_mem],
            turns=[turn0, user_skip],
        )
        self.assertIn("skip or defer a sensitive topic", instr_skip)
        self.assertNotIn("The user is sharing grief or loss", instr_skip)

    def test_ac2_c_prompt_excludes_archived_and_anthropic_audio_text_returns_422(self) -> None:
        """AC-2(c): _build_live_system_prompt excludes 'archived' & blocked aliases, and submit_turn rejects anthropic + text + audio_id with 422."""
        archived_mem = _memory_out(
            item_type="theme",
            label="Purani Naukri",
            canonical_key="purani_naukri",
            aliases=["पुरानी नौकरी"],
            status="archived",
        )
        active_shadow = _memory_out(
            item_type="open_thread",
            label="पुरानी नौकरी",
            canonical_key="purani_naukri_thread",
            status="active",
        )
        active_safe = _memory_out(
            item_type="place",
            label="Lucknow",
            canonical_key="lucknow",
            status="active",
        )
        now = _utc_now()
        sess_prompt = SessionOut(
            id="s-prompt",
            profile_id="p-prompt",
            session_number=1,
            title="S1",
            language_mode="auto",
            session_goal="Explore memories",
            opening_hook="",
            target_thread_ids=[],
            status="active",
            paused_at=None,
            thread_snapshot={},
            created_at=now,
            updated_at=now,
        )
        prompt = self.biographer._build_live_system_prompt(
            session=sess_prompt,
            requested_lang="auto",
            user_affect="neutral_detail",
            memories=[archived_mem, active_shadow, active_safe],
        )
        known_line = next(
            (ln for ln in prompt.splitlines() if ln.startswith("Known profile memories:")),
            "",
        )
        self.assertIn("place: Lucknow", known_line)
        self.assertNotIn("Purani Naukri", known_line)
        self.assertNotIn("पुरानी नौकरी", known_line)
        self.assertIn("deferred, resolved, or archived", prompt)
        self.assertIn("Purani Naukri", prompt)

        # submit_turn with anthropic + non-empty text + audio_id -> 422 UNSUPPORTED_AUDIO_PROVIDER
        prof = self.store.create_profile(ProfileCreate(display_name="AnthropicTest"))
        self.store.update_settings(
            prof.id,
            SettingsUpdate(provider="anthropic", api_key="sk-ant-test-key-12345"),
        )
        sess = self.biographer.create_session(prof.id, SessionCreate(language_mode="auto"))
        audio_id = self._upload_webm(prof.id)

        with self.assertRaises(BiographerAppError) as ctx:
            self.biographer.submit_turn(
                sess.id,
                TurnCreate(
                    user_text="Bachpan mein Lucknow mein aam khaate the",
                    audio_id=audio_id,
                    transcript_status="user_edited",
                    language_mode="auto",
                    provider="anthropic",
                ),
            )
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_AUDIO_PROVIDER")

    def test_ac2_d_paused_affect_preserves_grief_across_trailing_hesitant_skip(self) -> None:
        """AC-2(d): paused_affect skips trailing hesitant_skip to preserve grief_loss (zero '!' on resume), and falls back to hesitant_skip if no non-skip user turn exists."""
        prof = self.store.create_profile(ProfileCreate(display_name="Shanti"))
        sess = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))

        # Turn 1: grief_loss
        self.biographer.submit_turn(
            sess.id,
            TurnCreate(
                user_text="Nani guzar gayi aur ghar mein bahut dukh tha",
                language_mode="hinglish",
            ),
        )
        # Turn 2: trailing hesitant_skip
        self.biographer.submit_turn(
            sess.id,
            TurnCreate(
                user_text="Rehne do, is par abhi aur baat nahi karni",
                language_mode="hinglish",
            ),
        )
        paused = self.biographer.pause_session(
            sess.id, SessionPauseRequest(profile_id=prof.id, reason="user_pause")
        )
        self.assertEqual(paused.thread_snapshot.get("paused_affect"), "grief_loss")
        resumed = self.biographer.resume_session(
            sess.id, SessionResumeRequest(profile_id=prof.id)
        )
        self.assertNotIn("!", resumed.resume_prompt)

        # Fallback: ONLY hesitant_skip user turn -> paused_affect == "hesitant_skip"
        sess2 = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        self.biographer.submit_turn(
            sess2.id,
            TurnCreate(
                user_text="Rehne do, abhi nahi bolna",
                language_mode="hinglish",
            ),
        )
        paused2 = self.biographer.pause_session(
            sess2.id, SessionPauseRequest(profile_id=prof.id, reason="user_pause")
        )
        self.assertEqual(paused2.thread_snapshot.get("paused_affect"), "hesitant_skip")

    def test_ac2_e_resolve_use_hindi_devanagari_dominant_mixed_turn(self) -> None:
        """AC-2(e): _resolve_use_hindi returns True when auto-mode latest mixed turn has more Devanagari tokens than Latin tokens."""
        now = _utc_now()
        sess_auto = SessionOut(
            id="s-mix",
            profile_id="p-mix",
            session_number=1,
            title="S1",
            language_mode="auto",
            session_goal="",
            opening_hook="",
            target_thread_ids=[],
            status="active",
            paused_at=None,
            thread_snapshot={},
            created_at=now,
            updated_at=now,
        )
        deva_heavy_turn = TurnOut(
            id="t-deva",
            session_id="s-mix",
            profile_id="p-mix",
            turn_index=1,
            role="user",
            text="मेरी नानी लखनऊ के पुराने घर में रहती थीं aur aangan",
            script_mode="mixed",
            affect_tag="nostalgia_warm",
            audio_id=None,
            transcript_status="none",
            engine_used="local",
            provider="local",
            model=None,
            tts_hints={},
            created_at=now,
        )
        self.assertTrue(self.biographer._resolve_use_hindi(sess_auto, [deva_heavy_turn]))

        latin_heavy_turn = TurnOut(
            id="t-lat",
            session_id="s-mix",
            profile_id="p-mix",
            turn_index=2,
            role="user",
            text="Meri Nani Lucknow ke purane ghar mein rehti थीं",
            script_mode="mixed",
            affect_tag="nostalgia_warm",
            audio_id=None,
            transcript_status="none",
            engine_used="local",
            provider="local",
            model=None,
            tts_hints={},
            created_at=now,
        )
        self.assertFalse(self.biographer._resolve_use_hindi(sess_auto, [latin_heavy_turn]))

    def test_ac2_f_wsproto_drain_and_wait_closed_timeouts_never_deadlock_write_lock(self) -> None:
        """AC-2(f): WsprotoUpstreamConnection times out cleanly on stalled drain() and wait_closed() without deadlocking _write_lock."""

        async def _run() -> None:
            ws_conn = wsproto.WSConnection(wsproto.ConnectionType.CLIENT)
            # Perform client handshake transition so ws_conn.state == OPEN
            req_bytes = ws_conn.send(Request(host="api.openai.com", target="/v1/realtime"))
            self.assertTrue(req_bytes)
            srv = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
            srv.receive_data(req_bytes)
            acc = b""
            for ev in srv.events():
                if isinstance(ev, Request):
                    acc = srv.send(AcceptConnection())
            ws_conn.receive_data(acc)
            list(ws_conn.events())

            writer = _StallingStreamWriter(stall_drain=True, stall_wait_closed=True)
            reader = asyncio.StreamReader()
            conn = WsprotoUpstreamConnection(
                reader=reader,
                writer=writer,  # type: ignore[arg-type]
                ws_conn=ws_conn,
                drain_timeout=0.05,
                idle_timeout=0.05,
            )

            t0 = time.monotonic()
            with self.assertRaises(BiographerAppError) as send_err:
                await conn.send_json({"hello": "world"})
            elapsed = time.monotonic() - t0
            self.assertEqual(send_err.exception.status_code, 502)
            # 0.05s drain timeout + 2.0s _safe_close_writer wait_closed timeout (never hangs 30s)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(writer.close_called)
            # _write_lock must NOT be deadlocked after send_json timeout
            self.assertFalse(conn._write_lock.locked())
            await asyncio.wait_for(conn.close(), timeout=2.5)

            # Also verify _safe_close_writer bounds stalled wait_closed()
            stalled_w2 = _StallingStreamWriter(stall_drain=False, stall_wait_closed=True)
            t1 = time.monotonic()
            await WsprotoUpstreamConnection._safe_close_writer(stalled_w2, timeout=0.05)  # type: ignore[arg-type]
            self.assertLess(time.monotonic() - t1, 0.5)
            self.assertTrue(stalled_w2.close_called)

        asyncio.run(_run())

    def test_ac2_g_provider_url_binding_and_legacy_spy_compat(self) -> None:
        """AC-2(g): DefaultLiveUpstreamTransport.connect(..., provider=...) enforces host/path binding while adapters remain compatible with legacy _SpyTransport."""

        async def _run() -> None:
            async def dummy_opener(_h: str, _p: int, ssl: Any = None):
                _ = ssl
                raise AssertionError("Should reject mismatched provider URL before dialing")

            transport = DefaultLiveUpstreamTransport(stream_opener=dummy_opener)

            with self.assertRaises(BiographerAppError) as gem_err:
                await transport.connect(
                    "wss://api.openai.com/v1/realtime?model=gpt-realtime",
                    headers={"Authorization": "Bearer sk-test"},
                    provider="gemini",
                )
            self.assertEqual(gem_err.exception.status_code, 422)
            self.assertEqual(gem_err.exception.code, "INVALID_PROVIDER_URL")

            with self.assertRaises(BiographerAppError) as oai_err:
                await transport.connect(
                    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
                    headers={"x-goog-api-key": "AIzaTest"},
                    provider="openai",
                )
            self.assertEqual(oai_err.exception.status_code, 422)
            self.assertEqual(oai_err.exception.code, "INVALID_PROVIDER_URL")

            # Legacy _SpyTransport without 'provider' kwarg works seamlessly
            legacy_conn = _LegacySpyConnection(incoming=[{"setupComplete": {}}])
            legacy_spy = _LegacySpyTransportNoProvider(legacy_conn)
            g_adapter = GeminiLiveAdapter(legacy_spy, self.cfg)  # type: ignore[arg-type]
            await g_adapter.open_session(
                api_key="AIzaLegacySpy1234",
                model=None,
                voice=None,
                system_instruction="Use aap",
            )
            self.assertEqual(len(legacy_spy.calls), 1)
            o_adapter = OpenAIRealtimeAdapter(legacy_spy, self.cfg)  # type: ignore[arg-type]
            await o_adapter.open_session(
                api_key="sk-LegacySpy1234",
                model=None,
                voice=None,
                instructions="Use aap",
            )
            self.assertEqual(len(legacy_spy.calls), 2)

        asyncio.run(_run())

    def test_ac2_h_book_masked_hint_whitespace_model_chronological_dp5_and_multi_audio(self) -> None:
        """AC-2(h): BookService ignores ****1234 hint, strips model whitespace, reconciles year_start, avoids duplicate years on chronological compile, and handles 3 audios simultaneously."""
        prof = self.store.create_profile(ProfileCreate(display_name="Radha"))
        self.store.update_settings(
            prof.id,
            SettingsUpdate(
                provider="gemini",
                model="gemini-2.5-flash",
                api_key="AIzaStoredRealBookSecret9999",
            ),
        )

        # Seed session turns in reverse order of years so chronological sort on incremental compile is tested
        sess = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                now = _utc_now()
                for idx, txt in enumerate(
                    [
                        "Bachpan mein 1988 mein school ke maidan mein cricket khelte the.",
                        "1982 mein school ke pehle din ki yaad.",
                    ],
                    start=1,
                ):
                    conn.execute(
                        """
                        INSERT INTO turns (
                            id, session_id, profile_id, turn_index, role, text,
                            script_mode, affect_tag, audio_id, transcript_status,
                            engine_used, provider, model, tts_hints_json, created_at
                        ) VALUES (?, ?, ?, ?, 'user', ?, 'hinglish', 'nostalgia_warm', NULL, 'none', 'local', 'local', NULL, '{}', ?)
                        """,
                        (str(uuid.uuid4()), sess.id, prof.id, idx, txt, now),
                    )

        comp1 = self.book.compile_book(prof.id, BookCompileRequest())
        ch_id = comp1.chapters[0].id
        ch1 = self.book.get_chapter_detail(ch_id)
        # Body already contains '1988'/'1982': must NOT duplicate '1988 ke daur mein, 1988...'
        self.assertNotIn("1988 ke daur mein, 1988", ch1.revision.content)
        self.assertNotIn("1982 ke daur mein, 1982", ch1.revision.content)

        # Incremental compile with 2 new entries (later year 1985 vs earlier year 1978, plus existing year in body)
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                now = _utc_now()
                for idx, txt in enumerate(
                    [
                        "Bachpan mein 1985 mein Nani ke ghar train se gaye the.",
                        "1978 mein Nanaji ke saath cycle chalayi thi.",
                    ],
                    start=3,
                ):
                    conn.execute(
                        """
                        INSERT INTO turns (
                            id, session_id, profile_id, turn_index, role, text,
                            script_mode, affect_tag, audio_id, transcript_status,
                            engine_used, provider, model, tts_hints_json, created_at
                        ) VALUES (?, ?, ?, ?, 'user', ?, 'hinglish', 'nostalgia_warm', NULL, 'none', 'local', 'local', NULL, '{}', ?)
                        """,
                        (str(uuid.uuid4()), sess.id, prof.id, idx, txt, now),
                    )
        self.book.compile_book(prof.id, BookCompileRequest())
        ch_inc = self.book.get_chapter_detail(ch_id)
        self.assertLess(
            ch_inc.revision.content.index("1978"),
            ch_inc.revision.content.index("1985"),
        )
        self.assertNotIn("1978 ke daur mein, 1978", ch_inc.revision.content)
        self.assertNotIn("1985 ke daur mein, 1985", ch_inc.revision.content)

        # DP-5: correct_fact updates year_start even when quote_years=[] and prior year_start is None
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                now = _utc_now()
                no_year_entry_id = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO story_entries (
                        id, profile_id, chapter_id, source_turn_id, source_audio_id,
                        era, year_start, year_end, title, narrative_text,
                        search_aliases, topic_tags_json, people_tags_json, place_tags_json,
                        reconciled_revision_id, created_at, updated_at
                    ) VALUES (?, ?, ?, NULL, NULL, 'bachpan', NULL, NULL, 'Park', 'Shaam ko park mein khelte the', 'park', '[]', '[]', '[]', NULL, ?, ?)
                    """,
                    (no_year_entry_id, prof.id, ch_id, now, now),
                )
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                now_dp5 = _utc_now()
                self.book._reconcile_story_entries_dp5(
                    conn,
                    chapter_id=ch_id,
                    profile_id=prof.id,
                    new_revision_id=ch_inc.revision.id,
                    correct_fact_annotations=[
                        {
                            "intent": "correct_fact",
                            "selected_quote": "Shaam ko park",
                            "note_text": "1984 mein shaam ko park",
                            "audio_id": None,
                        }
                    ],  # type: ignore[list-item]
                    now=now_dp5,
                )
        with closing(get_connection(self.cfg.db_path)) as conn:
            rec_row = conn.execute(
                "SELECT year_start, year_end, narrative_text FROM story_entries WHERE id = ?",
                (no_year_entry_id,),
            ).fetchone()
        self.assertEqual(rec_row["year_start"], 1984)
        self.assertEqual(rec_row["year_end"], 1984)
        self.assertIn("1984", rec_row["narrative_text"])

        # Multi-audio + masked hint + whitespace model via HttpTransport spy
        req_audio = self._upload_webm(prof.id, b"req-audio")
        ann_audio_1 = self._upload_webm(prof.id, b"ann-audio-1")
        ann_audio_2 = self._upload_webm(prof.id, b"ann-audio-2")

        cur_detail = self.book.get_chapter_detail(ch_id)
        q1 = "1982 mein school"
        q2 = "1988 mein school"
        idx1 = cur_detail.revision.content.index(q1)
        idx2 = cur_detail.revision.content.index(q2)
        ann1 = self.book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=cur_detail.revision.id,
                start_offset=idx1,
                end_offset=idx1 + len(q1),
                selected_quote=q1,
                intent="expand",
                note_text="",
                audio_id=ann_audio_1,
            ),
        )
        ann2 = self.book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=cur_detail.revision.id,
                start_offset=idx2,
                end_offset=idx2 + len(q2),
                selected_quote=q2,
                intent="expand",
                note_text="Add campus detail",
                audio_id=ann_audio_2,
            ),
        )

        seen_calls: list[tuple[str, dict[str, str], bytes]] = []

        def _spy_http(req: urllib.request.Request, timeout: float = 25.0):
            _ = timeout
            body = bytes(req.data or b"")
            seen_calls.append((req.full_url, {k.lower(): v for k, v in req.headers.items()}, body))
            if "/v1/audio/transcriptions" in req.full_url:
                n = len(seen_calls)
                return _FakeHttpResponse(200, {"text": f"OpenAI transcript #{n}"})
            if "/v1/chat/completions" in req.full_url:
                return _FakeHttpResponse(
                    200,
                    {"choices": [{"message": {"content": "OpenAI expanded chapter prose."}}]},
                )
            # Gemini generateContent (used for both transcribe_audio and generate_reply)
            parsed = json.loads(body.decode("utf-8"))
            txt = json.dumps(parsed)
            if "Transcribe the spoken audio" in txt:
                n = len(seen_calls)
                return _FakeHttpResponse(
                    200,
                    {"candidates": [{"content": {"parts": [{"text": f"Gemini transcript #{n}"}]}}]},
                )
            return _FakeHttpResponse(
                200,
                {"candidates": [{"content": {"parts": [{"text": "Gemini expanded chapter prose."}]}}]},
            )

        spy_client = LLMProviderClient(self.cfg, transport=_spy_http)
        spy_book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=spy_client,
            memory=self.memory,
        )

        # 1. Anthropic with 3 audios must fail upfront with 422 and ZERO HTTP calls
        with self.assertRaises(BiographerAppError) as ant_err:
            spy_book.expand_chapter(
                ch_id,
                ChapterExpandRequest(
                    expected_version=cur_detail.chapter.current_version,
                    annotation_ids=[ann1.id, ann2.id],
                    audio_id=req_audio,
                    provider="anthropic",
                ),
                ephemeral_provider="anthropic",
                ephemeral_api_key="sk-ant-test-key-9999",
            )
        self.assertEqual(ant_err.exception.status_code, 422)
        self.assertEqual(ant_err.exception.code, "UNSUPPORTED_AUDIO_PROVIDER")
        self.assertEqual(len(seen_calls), 0)

        # 2. Gemini: ignores ****1234 masked hint (uses stored key), strips "  gemini-2.5-flash  ",
        #    transcribes BOTH annotation audios (ann1 & ann2) AND attaches req_audio in generate_reply!
        exp_gem = spy_book.expand_chapter(
            ch_id,
            ChapterExpandRequest(
                expected_version=cur_detail.chapter.current_version,
                annotation_ids=[ann1.id, ann2.id],
                audio_id=req_audio,
                custom_instruction="Include all three voice notes",
            ),
            ephemeral_provider="gemini",
            ephemeral_api_key="****1234",
            ephemeral_model="  gemini-2.5-flash  ",
        )
        self.assertEqual(exp_gem.revision.engine_used, "gemini:gemini-2.5-flash")
        self.assertEqual(len(seen_calls), 3)  # 2 transcriptions + 1 generateContent
        for url, hdrs, _body in seen_calls:
            self.assertEqual(hdrs.get("x-goog-api-key"), "AIzaStoredRealBookSecret9999")
            self.assertIn("models/gemini-2.5-flash:generateContent", url)
        gen_body = json.loads(seen_calls[-1][2].decode("utf-8"))
        gen_prompt_text = json.dumps(gen_body)
        self.assertIn("Gemini transcript #1", gen_prompt_text)
        self.assertIn("Gemini transcript #2", gen_prompt_text)
        self.assertTrue(any("inlineData" in p for p in gen_body["contents"][-1]["parts"]))

        # 3. OpenAI: strips "  gpt-4o-mini  " and transcribes extra annotation audio
        seen_calls.clear()
        ann_oai = spy_book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=exp_gem.revision.id,
                start_offset=0,
                end_offset=6,
                selected_quote=exp_gem.revision.content[:6],
                intent="expand",
                note_text="",
                audio_id=ann_audio_1,
            ),
        )
        exp_oai = spy_book.expand_chapter(
            ch_id,
            ChapterExpandRequest(
                expected_version=exp_gem.chapter.current_version,
                annotation_ids=[ann_oai.id],
                audio_id=req_audio,
                provider="openai",
                model="  gpt-4o-mini  ",
            ),
            ephemeral_provider="openai",
            ephemeral_api_key="sk-OpenAIRealKey5555",
        )
        self.assertEqual(exp_oai.revision.engine_used, "openai:gpt-4o-mini")
        self.assertEqual(len(seen_calls), 3)  # ann transcription + req transcription + chat/completions
        self.assertIn("/v1/audio/transcriptions", seen_calls[0][0])
        self.assertIn("/v1/audio/transcriptions", seen_calls[1][0])
        self.assertIn("/v1/chat/completions", seen_calls[2][0])
        self.assertIn("OpenAI transcript #1", seen_calls[2][2].decode("utf-8"))

    def test_ac2_i_sqlite_store_local_provider_configured_false_with_saved_cloud_key(self) -> None:
        """AC-2(i): SqliteStore reports configured=False when provider=='local' even if an old cloud key remains stored."""
        prof = self.store.create_profile(ProfileCreate(display_name="SettingsTester"))
        saved_cloud = self.store.update_settings(
            prof.id,
            SettingsUpdate(provider="gemini", api_key="AIzaStoredCloudKey7777"),
        )
        self.assertTrue(saved_cloud.configured)
        self.assertEqual(saved_cloud.key_hint, "****7777")

        switched_local = self.store.update_settings(
            prof.id,
            SettingsUpdate(provider="local"),
        )
        self.assertEqual(switched_local.provider, "local")
        self.assertFalse(switched_local.configured)
        self.assertEqual(switched_local.key_hint, "****7777")

        fetched_local = self.store.get_settings(prof.id)
        self.assertFalse(fetched_local.configured)
        self.assertEqual(fetched_local.key_hint, "****7777")

        # Switching back to gemini restores configured=True because key was preserved
        restored_cloud = self.store.update_settings(
            prof.id,
            SettingsUpdate(provider="gemini"),
        )
        self.assertTrue(restored_cloud.configured)
        self.assertEqual(restored_cloud.key_hint, "****7777")

    def test_ac2_extra_50fps_cloud_send_isolation_and_sub_320ms_caption_status(self) -> None:
        """REQ-1 extra: cloud send_audio/send_text error clears runtime upstream handles before single error emit, and <320ms commit preserves caption/hint transcript_status."""
        prof = self.store.create_profile(ProfileCreate(display_name="LiveIsolation"))
        self.store.update_settings(
            prof.id,
            SettingsUpdate(provider="gemini", api_key="AIzaLiveKey123456"),
        )
        sess = self.biographer.create_session(prof.id, SessionCreate(language_mode="auto"))

        # Test <320ms input.commit caption preservation via real WS
        async def _run_sub_320ms() -> None:
            with _running_server(self.cfg) as (port, base_url, _app):
                st, p_http = _http_json(
                    f"{base_url}/profiles",
                    method="POST",
                    payload={"display_name": "CaptionUser", "preferred_language": "auto"},
                )
                self.assertEqual(st, 201)
                pid_c = p_http["id"]
                st_s, s_http = _http_json(
                    f"{base_url}/profiles/{pid_c}/sessions",
                    method="POST",
                    payload={"language_mode": "auto"},
                )
                self.assertEqual(st_s, 201)
                sid_c = s_http["id"]

                ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_c}/live")
                try:
                    await ws.send_json(
                        {
                            "type": "session.start",
                            "profile_id": pid_c,
                            "action": "listen",
                            "provider": "local",
                            "client_capabilities": {"has_tts_voices": False},
                        }
                    )
                    await ws.recv_until(
                        lambda m, _a: m.get("type") == "live.state" and m.get("state") == "listening"
                    )
                    # Send 100ms PCM (<320ms) WITH a final speech caption
                    await ws.send_bytes(_make_pcm16_samples(duration_ms=100))
                    await ws.send_json(
                        {
                            "type": "user.transcript",
                            "text": "Haanji Lucknow ki baat",
                            "is_final": True,
                        }
                    )
                    await ws.send_json({"type": "input.commit"})
                    await ws.recv_until(
                        lambda m, _a: m.get("type") == "turn.committed",
                        timeout=10.0,
                    )
                    # Also test <320ms with transcript_hint -> user_edited
                    await ws.send_bytes(_make_pcm16_samples(duration_ms=100))
                    await ws.send_json(
                        {
                            "type": "input.commit",
                            "transcript_hint": "Edited short hint",
                        }
                    )
                    await ws.recv_until(
                        lambda m, _a: m.get("type") == "turn.committed",
                        timeout=10.0,
                    )
                    # Empty <320ms click should be ignored (user turn count stays 2)
                    await ws.send_bytes(_make_pcm16_samples(duration_ms=80))
                    await ws.send_json({"type": "input.commit"})
                    await asyncio.sleep(0.25)

                    _st_d, detail = _http_json(f"{base_url}/sessions/{sid_c}")
                    user_turns = [t for t in detail["turns"] if t["role"] == "user"]
                    self.assertEqual(len(user_turns), 2)
                    self.assertEqual(user_turns[0]["transcript_status"], "browser_caption")
                    self.assertIsNone(user_turns[0]["audio_id"])
                    self.assertEqual(user_turns[1]["transcript_status"], "user_edited")
                    self.assertIsNone(user_turns[1]["audio_id"])
                finally:
                    await ws.close()

        asyncio.run(_run_sub_320ms())

        # Test _handle_cloud_send_failure isolates single error and clears adapter/upstream_conn
        live_svc = LiveSessionService(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            memory=self.memory,
            biographer=self.biographer,
        )

        class _FakeWs:
            def __init__(self) -> None:
                self.sent: list[dict[str, Any]] = []

            async def send_json(self, payload: dict[str, Any]) -> None:
                self.sent.append(payload)

        async def _run_send_failure() -> None:
            from app.services.live_session import _LiveSessionRuntime

            fake_ws = _FakeWs()
            rt = _LiveSessionRuntime(
                websocket=fake_ws,  # type: ignore[arg-type]
                loop=asyncio.get_running_loop(),
                session_id=sess.id,
                profile_id=prof.id,
                interaction_mode="live_audio",
                language_mode="auto",
                provider="gemini",
                model="gemini-2.5-flash",
                voice="Aoede",
                has_tts_voices=False,
                session_status="active",
                extra_secrets=("AIzaLiveKey123456",),
                resolved_api_key="AIzaLiveKey123456",
            )
            spy_conn = _LegacySpyConnection()
            failing_adapter = _FailingSendAdapter(error_on_audio=RuntimeError("socket broken"))
            rt.upstream_conn = spy_conn  # type: ignore[assignment]
            rt.adapter = failing_adapter  # type: ignore[assignment]
            rt.cloud_reader_task = asyncio.create_task(asyncio.sleep(10.0))

            # Simulate error on send_audio
            try:
                await rt.adapter.send_audio(rt.upstream_conn, b"\x00\x01" * 160)
            except Exception as exc:
                await live_svc._handle_cloud_send_failure(
                    rt, code="LLM_UPSTREAM_ERROR", message=str(exc)
                )

            self.assertIsNone(rt.upstream_conn)
            self.assertIsNone(rt.adapter)
            self.assertIsNone(rt.cloud_reader_task)
            self.assertTrue(spy_conn.closed)
            errors = [m for m in fake_ws.sent if m.get("type") == "error"]
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]["code"], "LLM_UPSTREAM_ERROR")

        asyncio.run(_run_send_failure())

    def test_m2_resolve_reply_language_3way_and_use_hindi_delegate(self) -> None:
        """Verify 3-way _resolve_reply_language ('hindi'|'hinglish'|'english') and _resolve_use_hindi delegation."""
        now = _utc_now()

        def _make_sess(mode: str) -> SessionOut:
            return SessionOut(
                id=f"s-{mode}",
                profile_id="p-3way",
                session_number=1,
                title="S1",
                language_mode=mode,  # type: ignore[arg-type]
                session_goal="",
                opening_hook="",
                target_thread_ids=[],
                status="active",
                paused_at=None,
                thread_snapshot={},
                created_at=now,
                updated_at=now,
            )

        def _make_turn(text: str, script_mode: str) -> TurnOut:
            return TurnOut(
                id=f"t-{uuid.uuid4().hex[:6]}",
                session_id="s-3way",
                profile_id="p-3way",
                turn_index=1,
                role="user",
                text=text,
                script_mode=script_mode,
                affect_tag="nostalgia_warm",
                audio_id=None,
                transcript_status="none",
                engine_used="local",
                provider="local",
                model=None,
                tts_hints={},
                created_at=now,
            )

        sess_en = _make_sess("english")
        sess_hi = _make_sess("hindi")
        sess_hg = _make_sess("hinglish")
        sess_auto = _make_sess("auto")

        en_turn = _make_turn(
            "The main gate of our Lucknow home where my grandmother lived", "english"
        )
        hi_turn = _make_turn("मेरी नानी लखनऊ में रहती थीं", "hindi")
        hg_turn = _make_turn("Bachpan mein Lucknow mein Nani ke ghar aam khate the", "hinglish")

        self.assertEqual(self.biographer._resolve_reply_language(sess_en, [hg_turn]), "english")
        self.assertFalse(self.biographer._resolve_use_hindi(sess_en, [hg_turn]))

        self.assertEqual(self.biographer._resolve_reply_language(sess_hi, [en_turn]), "hindi")
        self.assertTrue(self.biographer._resolve_use_hindi(sess_hi, [en_turn]))

        self.assertEqual(self.biographer._resolve_reply_language(sess_hg, [en_turn]), "english")
        self.assertEqual(self.biographer._resolve_reply_language(sess_hg, [hi_turn]), "hindi")
        self.assertTrue(self.biographer._resolve_use_hindi(sess_hg, [hi_turn]))
        self.assertEqual(self.biographer._resolve_reply_language(sess_hg, [hg_turn]), "hinglish")

        self.assertEqual(self.biographer._resolve_reply_language(sess_auto, [en_turn]), "english")
        self.assertEqual(self.biographer._resolve_reply_language(sess_auto, [hi_turn]), "hindi")


if __name__ == "__main__":
    unittest.main()
