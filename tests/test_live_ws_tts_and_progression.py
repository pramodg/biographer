"""Real Uvicorn WS, silent PCM timing, session.config, snapshot race & Session 1/2+ progression tests for M2-live-ws-pcm."""

from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.db.store import SqliteStore
from app.schemas.api import (
    MemoryItemCreate,
    MemoryItemOut,
    ProfileCreate,
    SessionOut,
    TurnOut,
)
from app.services.audio import AudioService
from app.services.biographer import BiographerEngine
from app.services.language import LanguageService
from app.services.live_session import LiveSessionService, _synthesize_warm_pcm24k_chunks
from app.services.llm_providers import LLMProviderClient
from app.services.memory import MemoryService
from tests.test_live_m3_session import (
    _QueueUpstreamConnection,
    _RealWsTestClient,
    _SpyUpstreamTransport,
    _http_json,
    _running_server,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _mem(
    *,
    label: str,
    item_type: str = "theme",
    status: str = "active",
    era: str | None = None,
    canonical_key: str | None = None,
    emotional_valence: str = "neutral",
) -> MemoryItemOut:
    now = _utc_now()
    return MemoryItemOut(
        id=str(uuid.uuid4()),
        profile_id="p-unit",
        item_type=item_type,  # type: ignore[arg-type]
        canonical_key=canonical_key or label.lower().replace(" ", "_"),
        label=label,
        aliases=[],
        era=era,  # type: ignore[arg-type]
        emotional_valence=emotional_valence,
        mention_count=1,
        status=status,  # type: ignore[arg-type]
        last_prompted_session_id=None,
        attributes={},
        created_at=now,
        updated_at=now,
    )


def _turn(
    *,
    role: str,
    text: str,
    turn_index: int,
    affect_tag: str = "neutral_detail",
) -> TurnOut:
    return TurnOut(
        id=str(uuid.uuid4()),
        session_id="s-unit",
        profile_id="p-unit",
        turn_index=turn_index,
        role=role,  # type: ignore[arg-type]
        text=text,
        script_mode="english",
        affect_tag=affect_tag,  # type: ignore[arg-type]
        audio_id=None,
        transcript_status="none",
        engine_used="local",
        provider="local",
        model=None,
        tts_hints={},
        created_at=_utc_now(),
    )


def _sess(*, session_number: int = 1, session_goal: str = "Begin life story") -> SessionOut:
    now = _utc_now()
    return SessionOut(
        id="s-unit",
        profile_id="p-unit",
        session_number=session_number,
        title=f"Session {session_number}",
        language_mode="english",
        session_goal=session_goal,
        opening_hook="Welcome",
        status="active",
        paused_at=None,
        pause_summary="",
        active_thread_snapshot={},
        created_at=now,
        updated_at=now,
    )


class TestM2LiveWsPcmAndProgression(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = AppConfig(
            db_path=root / "m2_test.db",
            media_dir=root / "media",
            live_connect_timeout_seconds=3.0,
            live_setup_timeout_seconds=3.0,
            live_idle_timeout_seconds=10.0,
        )
        init_db(self.cfg.db_path)
        self.store = SqliteStore(self.cfg)
        self.language = LanguageService()
        self.audio = AudioService(self.cfg)
        self.llm = LLMProviderClient(self.cfg)
        self.memory = MemoryService(self.cfg, self.language)
        self.biographer = BiographerEngine(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            llm_client=self.llm,
            memory=self.memory,
        )
        self.live = LiveSessionService(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            memory=self.memory,
            biographer=self.biographer,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_synthesize_warm_pcm24k_chunks_all_zero_silent_frames(self) -> None:
        for text, affect in (
            ("Hi", "neutral_detail"),
            ("A very long life story memory " * 15, "grief_loss"),
        ):
            chunks = _synthesize_warm_pcm24k_chunks(text, affect_tag=affect)  # type: ignore[arg-type]
            self.assertGreaterEqual(len(chunks), 8)
            self.assertLessEqual(len(chunks), 12)
            for chunk in chunks:
                self.assertEqual(len(chunk), 5760)  # 120ms @ 24kHz mono PCM16
            joined = b"".join(chunks)
            self.assertGreaterEqual(len(joined), 38400)
            self.assertLessEqual(set(joined), {0})

    def test_minimal_memory_double_fallback_and_blocked_era_exclusion(self) -> None:
        class _MinimalMemoryDouble:
            def list_memories(self, _profile_id: str) -> list[MemoryItemOut]:
                return []

        minimal_live = LiveSessionService(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            memory=_MinimalMemoryDouble(),  # type: ignore[arg-type]
            biographer=self.biographer,
        )
        prof = self.store.create_profile(
            ProfileCreate(display_name="FallbackUser", preferred_language="english")
        )
        # Seed a chapter in 'bachpan' directly to verify chapters exclusion even with minimal memory double
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                now = _utc_now()
                conn.execute(
                    """
                    INSERT INTO chapters (
                        id, profile_id, slug, title, era, current_version, current_revision_id, created_at, updated_at
                    ) VALUES (?, ?, 'bachpan-ch', 'Bachpan', 'bachpan', 1, 'rev-1', ?, ?)
                    """,
                    (str(uuid.uuid4()), prof.id, now, now),
                )

        memories = [
            _mem(label="Old Career", era="career", status="deferred"),
            _mem(label="School Prize", era="milestones", status="resolved"),
            _mem(label="Old Diary", era="reflections", status="archived"),
        ]
        unexplored = minimal_live._resolve_unexplored_eras_sync(prof.id, memories)
        self.assertEqual(unexplored, ["youth", "family"])
        self.assertNotIn("bachpan", unexplored)
        self.assertNotIn("career", unexplored)
        self.assertNotIn("milestones", unexplored)
        self.assertNotIn("reflections", unexplored)

    def test_compose_english_live_reply_precedence_session1_arc_and_session2_progression(self) -> None:
        turn0 = _turn(role="assistant", text="Welcome to Biographer.", turn_index=0)

        # 1. Session 1 Turn 1 without concrete anchors -> intro/roots -> family/household
        r_s1_t1_plain = self.live._compose_english_live_reply(
            user_text="Hello, I am ready to begin.",
            affect_tag="neutral_detail",
            extracted_memories=[],
            all_memories=[],
            prior_turns=[turn0],
            session=_sess(session_number=1),
        )
        self.assertTrue(
            any(w in r_s1_t1_plain.lower() for w in ("roots", "family", "household")),
            r_s1_t1_plain,
        )

        # 2. Session 1 Turn 1 WITH concrete anchors -> MUST preserve {focus} (NI-004) + steer to family/household
        lucknow = _mem(label="Lucknow", item_type="place", era="bachpan")
        r_s1_t1_anchored = self.live._compose_english_live_reply(
            user_text="In 1988 I grew up in Lucknow.",
            affect_tag="nostalgia_warm",
            extracted_memories=[lucknow],
            all_memories=[lucknow],
            prior_turns=[turn0],
            session=_sess(session_number=1),
        )
        self.assertIn("1988", r_s1_t1_anchored)
        self.assertIn("Lucknow", r_s1_t1_anchored)
        self.assertTrue(
            any(w in r_s1_t1_anchored.lower() for w in ("family", "household", "home")),
            r_s1_t1_anchored,
        )

        # 3. Session 1 Turn 2 WITH concrete anchors -> preserves {focus} + steers to formative people
        turn1_u = _turn(role="user", text="In 1988 I grew up in Lucknow.", turn_index=1)
        turn1_a = _turn(role="assistant", text=r_s1_t1_anchored, turn_index=2)
        nani = _mem(label="Nani", item_type="person", era="bachpan")
        r_s1_t2_anchored = self.live._compose_english_live_reply(
            user_text="Nani taught me gardening in the morning.",
            affect_tag="nostalgia_warm",
            extracted_memories=[nani],
            all_memories=[lucknow, nani],
            prior_turns=[turn0, turn1_u, turn1_a],
            session=_sess(session_number=1),
        )
        self.assertIn("Nani", r_s1_t2_anchored)
        self.assertTrue(
            any(w in r_s1_t2_anchored.lower() for w in ("formative", "person", "friend", "mentor", "elder")),
            r_s1_t2_anchored,
        )

        # 4. Strict precedence: grief_loss on Session 1 Turn 1 MUST NOT be overridden by intro/family arc & has zero '!'
        dada = _mem(label="Dada Ji", item_type="person", emotional_valence="tender_grief")
        r_grief = self.live._compose_english_live_reply(
            user_text="I lost Dada Ji last winter and still feel deep grief.",
            affect_tag="grief_loss",
            extracted_memories=[dada],
            all_memories=[dada],
            prior_turns=[turn0],
            session=_sess(session_number=1),
        )
        self.assertIn("Dada Ji", r_grief)
        self.assertNotIn("!", r_grief)
        self.assertTrue(
            any(w in r_grief.lower() for w in ("sorry", "sorrow", "heart goes out")),
            r_grief,
        )

        # 5. Strict precedence: hesitant_skip never leaks deferred topics
        deferred_work = _mem(label="Office Dispute", item_type="theme", status="deferred", era="career")
        safe_place = _mem(label="Shimla", item_type="place", status="active", era="youth")
        r_skip = self.live._compose_english_live_reply(
            user_text="Skip Office Dispute please.",
            affect_tag="hesitant_skip",
            extracted_memories=[deferred_work],
            all_memories=[deferred_work, safe_place],
            prior_turns=[turn0],
            session=_sess(session_number=1),
        )
        self.assertNotIn("Office Dispute", r_skip)
        self.assertIn("Shimla", r_skip)

        # 6. Session 2+ bridges to unexplored_eras while preserving {focus} and excluding blocked eras
        r_s2 = self.live._compose_english_live_reply(
            user_text="In 1988 Lucknow felt peaceful.",
            affect_tag="nostalgia_warm",
            extracted_memories=[lucknow],
            all_memories=[lucknow, deferred_work],
            prior_turns=[turn0],
            session=_sess(session_number=2),
            unexplored_eras=["career", "family"],
        )
        self.assertIn("1988", r_s2)
        self.assertIn("Lucknow", r_s2)
        self.assertNotIn("career", r_s2.lower())
        self.assertNotIn("Office Dispute", r_s2)
        self.assertIn("family", r_s2.lower())

    def test_build_live_system_instructions_preserves_prefixes_and_progression(self) -> None:
        active_mem = _mem(label="Lucknow", item_type="place", status="active", era="bachpan")
        deferred_mem = _mem(label="Hospital Stay", item_type="theme", status="deferred", era="career")

        instr_s1 = self.live._build_live_system_instructions(
            session=_sess(session_number=1),
            requested_lang="english",
            memories=[active_mem, deferred_mem],
            turns=[],
        )
        self.assertIn("Session 1 introductory arc:", instr_s1)
        self.assertTrue(
            any(ln.startswith("Known profile memories: ") for ln in instr_s1.splitlines())
        )
        self.assertTrue(
            any(
                ln.startswith(
                    "DO NOT bring up, mention, or ask about these deferred, resolved, or archived topics: "
                )
                for ln in instr_s1.splitlines()
            )
        )

        instr_s2 = self.live._build_live_system_instructions(
            session=_sess(session_number=2),
            requested_lang="english",
            memories=[active_mem, deferred_mem],
            turns=[],
            unexplored_eras=["career", "youth", "family"],
        )
        self.assertIn("Session 2 progression:", instr_s2)
        prog_line = next(
            ln for ln in instr_s2.splitlines() if ln.startswith("Session 2 progression:")
        )
        self.assertIn("youth", prog_line)
        self.assertNotIn("career", prog_line)
        known_line = next(
            ln for ln in instr_s2.splitlines() if ln.startswith("Known profile memories: ")
        )
        self.assertIn("Lucknow", known_line)
        self.assertNotIn("Hospital Stay", known_line)


class TestM2LiveWsProtocolAsync(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = AppConfig(
            db_path=root / "m2_ws.db",
            media_dir=root / "media",
            live_connect_timeout_seconds=3.0,
            live_setup_timeout_seconds=3.0,
            live_idle_timeout_seconds=10.0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _create_profile_and_session(
        base: str,
        *,
        preferred_language: str = "hinglish",
    ) -> tuple[str, str]:
        st, prof = _http_json(
            f"{base}/profiles",
            method="POST",
            payload={"display_name": "Meera", "preferred_language": preferred_language},
        )
        assert st == 201 and prof is not None
        pid = prof["id"]
        st2, sess = _http_json(
            f"{base}/profiles/{pid}/sessions",
            method="POST",
            payload={},
        )
        assert st2 == 201 and sess is not None
        return pid, sess["id"]

    async def test_all_zero_pcm_greeting_mid_playback_config_snapshot_and_partial_session_config(self) -> None:
        with _running_server(self.cfg) as (port, base, _app):
            pid, sid = await asyncio.to_thread(self._create_profile_and_session, base)
            ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "greeting",
                        "client_capabilities": {"has_tts_voices": False},
                    }
                )
                ready = await ws.recv_event()
                self.assertEqual(ready["type"], "session.ready")

                # 1. Greeting emits >= 8 all-zero 24kHz PCM16 chunks (>= 38400 bytes) + audio.output.done
                greet_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                deltas = [m for m in greet_msgs if m.get("type") == "audio.output.delta"]
                self.assertGreaterEqual(len(deltas), 8)
                decoded = [base64.b64decode(d["data"]) for d in deltas]
                total_bytes = sum(len(b) for b in decoded)
                self.assertGreaterEqual(total_bytes, 38400)
                self.assertLessEqual(set(b"".join(decoded)), {0})
                self.assertIn("audio.output.done", [m.get("type") for m in greet_msgs])

                # INV-7: Zero PCM frames logged to transcript_logs
                st_logs, logs_out = await asyncio.to_thread(
                    _http_json, f"{base}/sessions/{sid}/transcript-logs"
                )
                self.assertEqual(st_logs, 200)
                self.assertGreaterEqual(len(logs_out["logs"]), 1)
                self.assertFalse(
                    any(
                        "audio.output" in (log.get("event_type") or "")
                        for log in logs_out["logs"]
                    )
                )

                # 2. Validation: empty session.config ({}) rejected with VALIDATION_ERROR
                await ws.send_json({"type": "session.config"})
                err_ev = await ws.recv_event(timeout=3.0)
                self.assertEqual(err_ev["type"], "error")
                self.assertEqual(err_ev["code"], "VALIDATION_ERROR")

                # 3. language_mode-only session.config preserves exact 4-key response shape
                await ws.send_json({"type": "session.config", "language_mode": "english"})
                cfg_lang = await ws.recv_event(timeout=3.0)
                self.assertEqual(
                    cfg_lang,
                    {
                        "type": "session.configured",
                        "session_id": sid,
                        "language_mode": "english",
                        "provider": "local",
                    },
                )

                # 4. Mid-playback session.config(has_tts_voices=True) MUST NOT drop audio.output.done
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "In 1988 our family lived in Lucknow near the river.",
                    }
                )
                pre_cfg = await ws.recv_until(
                    lambda _m, acc: sum(
                        1 for x in acc if x.get("type") == "audio.output.delta"
                    )
                    >= 2,
                    timeout=5.0,
                )
                active_rid = next(
                    x["response_id"]
                    for x in pre_cfg
                    if x.get("type") == "audio.output.delta"
                )
                await ws.send_json({"type": "session.config", "has_tts_voices": True})
                post_cfg = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                all_mid = pre_cfg + post_cfg
                self.assertTrue(
                    any(
                        m.get("type") == "session.configured"
                        and m.get("language_mode") == "english"
                        and m.get("has_tts_voices") is True
                        for m in all_mid
                    )
                )
                self.assertTrue(
                    any(
                        m.get("type") == "audio.output.done"
                        and m.get("response_id") == active_rid
                        for m in all_mid
                    )
                )
                # Session 1 Turn 1 anchored on 1988 / Lucknow while steering toward family/household
                speak1 = next(m for m in all_mid if m.get("type") == "assistant.speak")
                self.assertIn("1988", speak1["text"])
                self.assertIn("Lucknow", speak1["text"])
                _, det_after_tts_cfg = await asyncio.to_thread(
                    _http_json, f"{base}/sessions/{sid}"
                )
                self.assertEqual(det_after_tts_cfg["session"]["language_mode"], "english")

                # 5. Subsequent turn with has_tts_voices=True emits zero fallback PCM frames
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "My mother always sang in the kitchen.",
                    }
                )
                turn2_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                self.assertFalse(
                    any(
                        m.get("type") in ("audio.output.delta", "audio.output.done")
                        for m in turn2_msgs
                    )
                )
                speak2 = next(m for m in turn2_msgs if m.get("type") == "assistant.speak")
                self.assertTrue(
                    any(
                        w in speak2["text"].lower()
                        for w in ("formative", "person", "friend", "elder", "mentor")
                    ),
                    speak2["text"],
                )
            finally:
                await ws.close()

    async def test_voice_only_session_config_does_not_clobber_cloud_language_or_sqlite(self) -> None:
        with _running_server(self.cfg) as (port, base, app):
            pid, sid = await asyncio.to_thread(
                self._create_profile_and_session, base, preferred_language="hindi"
            )
            app.state.container.memory.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="theme",
                    label="Deferred Career Talk",
                    era="career",
                    status="deferred",
                ),
            )
            conn = _QueueUpstreamConnection(initial_frames=[{"type": "session.created"}])
            spy = _SpyUpstreamTransport(conn)
            app.state.container.live_session.transport = spy

            ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "listen",
                        "provider": "openai",
                        "ephemeral_api_key": "sk-openai-m2-voice-cfg-test",
                        "client_capabilities": {"has_tts_voices": False},
                    }
                )
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=3.0,
                )
                updates_before = sum(
                    1 for f in conn.sent if f.get("type") == "session.update"
                )
                self.assertEqual(updates_before, 1)
                self.assertIn(
                    "Session 1 introductory arc:",
                    conn.sent[0]["session"]["instructions"],
                )

                await ws.send_json({"type": "session.config", "has_tts_voices": True})
                cfg_ev = await ws.recv_event(timeout=3.0)
                self.assertEqual(
                    cfg_ev,
                    {
                        "type": "session.configured",
                        "session_id": sid,
                        "language_mode": "hindi",
                        "provider": "openai",
                        "has_tts_voices": True,
                    },
                )
                # Must NOT send session.update or mutate SQLite language_mode
                updates_after = sum(
                    1 for f in conn.sent if f.get("type") == "session.update"
                )
                self.assertEqual(updates_after, updates_before)
                _, det = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(det["session"]["language_mode"], "hindi")
            finally:
                await ws.close()


if __name__ == "__main__":
    unittest.main()
