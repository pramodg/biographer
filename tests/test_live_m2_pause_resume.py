"""Real SQLite WAL, pre-migration v1 DB, concurrency race, IDOR, and HTTP tests for M2-pause-resume."""

from __future__ import annotations

import json
import re
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn

from app.config import AppConfig
from app.db.schema import DEVANAGARI_TOKENCHARS, begin_immediate, get_connection, init_db
from app.main import create_app
from app.schemas.api import BiographerAppError, SessionPauseRequest, TurnCreate
from app.services.llm_providers import LLMProviderClient

_CELEBRATORY_WORDS_RE = re.compile(
    r"(!|\bwah\b|\bwaah\b|\bbadhai\b|\bmubarak\b|\bkhushi\b|\bshabash\b|\bamazing\b|\bwonderful\b|\bgreat\b|\bexcited\b|\bmaza\b|वाह|बधाई|मुबारक|खुशी|शानदार|प्रसन्न)",
    re.IGNORECASE,
)

_INFORMAL_REGISTER_RE = re.compile(
    r"(\btum\b|\btu\b|\btumhara\b|\btumhari\b|\btumhe\b|\btera\b|\bteri\b|\btere\b|(?<!\S)तुम(?!\S)|(?<!\S)तू(?!\S)|(?<!\S)तुम्हारा(?!\S)|(?<!\S)तुम्हारी(?!\S)|(?<!\S)तुम्हें(?!\S)|(?<!\S)तेरा(?!\S)|(?<!\S)तेरी(?!\S))",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_wav_bytes(duration_ms: int = 350, sample_rate: int = 16000) -> bytes:
    num_samples = int(sample_rate * duration_ms / 1000)
    pcm = b"\x00\x00" * num_samples
    data_size = len(pcm)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        data_size,
    )
    return header + pcm


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    data = None
    req_headers: dict[str, str] = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None), raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, (json.loads(raw) if raw else None), raw


def _upload_wav(base_url: str, profile_id: str, wav_bytes: bytes | None = None) -> dict[str, Any]:
    payload_bytes = wav_bytes or _make_wav_bytes()
    boundary = f"----M2TestBoundary{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="profile_id"\r\n\r\n'
        f"{profile_id}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="utterance.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n"
    ).encode("utf-8") + payload_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/audio",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8.0) as resp:
        assert resp.status == 201
        return json.loads(resp.read().decode("utf-8"))


@contextmanager
def _running_server(cfg: AppConfig):
    app = create_app(cfg)
    uvi_cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    srv = uvicorn.Server(uvi_cfg)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/api/v1", app
    finally:
        srv.should_exit = True
        thread.join(timeout=5.0)


@dataclass
class _FakeHttpResponse:
    status: int
    payload: bytes

    def read(self) -> bytes:
        return self.payload


def _seed_v1_database(db_path: Path) -> dict[str, str]:
    """Create an exact pre-migration v1 SQLite DB (without live/pause columns) and seed rows."""
    v1_statements = (
        """
        CREATE TABLE profiles (
            id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            preferred_language TEXT NOT NULL DEFAULT 'auto',
            bio_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE settings (
            profile_id TEXT PRIMARY KEY REFERENCES profiles(id) ON DELETE CASCADE,
            provider TEXT NOT NULL DEFAULT 'local',
            model TEXT,
            api_key TEXT,
            key_hint TEXT,
            base_url TEXT,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE audio_assets (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            storage_relpath TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            duration_ms INTEGER,
            sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            session_number INTEGER NOT NULL,
            title TEXT NOT NULL,
            language_mode TEXT NOT NULL DEFAULT 'auto',
            session_goal TEXT NOT NULL DEFAULT '',
            opening_hook TEXT NOT NULL DEFAULT '',
            target_thread_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(profile_id, session_number)
        )
        """,
        """
        CREATE TABLE turns (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            turn_index INTEGER NOT NULL,
            role TEXT NOT NULL,
            text TEXT NOT NULL DEFAULT '',
            script_mode TEXT NOT NULL DEFAULT 'hinglish',
            affect_tag TEXT NOT NULL DEFAULT 'neutral_detail',
            audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
            transcript_status TEXT NOT NULL DEFAULT 'none',
            engine_used TEXT NOT NULL DEFAULT 'local',
            provider TEXT NOT NULL DEFAULT 'local',
            model TEXT,
            tts_hints_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            UNIQUE(session_id, turn_index)
        )
        """,
        """
        CREATE TABLE memory_items (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            item_type TEXT NOT NULL,
            canonical_key TEXT NOT NULL,
            label TEXT NOT NULL,
            aliases_json TEXT NOT NULL DEFAULT '[]',
            era TEXT,
            emotional_valence TEXT NOT NULL DEFAULT 'neutral',
            mention_count INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active',
            last_prompted_session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
            attributes_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(profile_id, item_type, canonical_key)
        )
        """,
        """
        CREATE TABLE chapters (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            slug TEXT NOT NULL,
            title TEXT NOT NULL,
            era TEXT NOT NULL DEFAULT 'reflections',
            current_version INTEGER NOT NULL DEFAULT 1,
            current_revision_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(profile_id, slug)
        )
        """,
        """
        CREATE TABLE chapter_revisions (
            id TEXT PRIMARY KEY,
            chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            parent_revision_id TEXT REFERENCES chapter_revisions(id) ON DELETE SET NULL,
            content TEXT NOT NULL,
            change_summary TEXT NOT NULL DEFAULT '',
            engine_used TEXT NOT NULL DEFAULT 'local',
            created_at TEXT NOT NULL,
            UNIQUE(chapter_id, version)
        )
        """,
        """
        CREATE TABLE story_entries (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            chapter_id TEXT REFERENCES chapters(id) ON DELETE SET NULL,
            source_turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
            source_audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
            era TEXT NOT NULL DEFAULT 'reflections',
            year_start INTEGER,
            year_end INTEGER,
            title TEXT NOT NULL,
            narrative_text TEXT NOT NULL,
            search_aliases TEXT NOT NULL DEFAULT '',
            topic_tags_json TEXT NOT NULL DEFAULT '[]',
            people_tags_json TEXT NOT NULL DEFAULT '[]',
            place_tags_json TEXT NOT NULL DEFAULT '[]',
            reconciled_revision_id TEXT REFERENCES chapter_revisions(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE annotations (
            id TEXT PRIMARY KEY,
            chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
            chapter_revision_id TEXT NOT NULL REFERENCES chapter_revisions(id) ON DELETE CASCADE,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            start_offset INTEGER NOT NULL,
            end_offset INTEGER NOT NULL,
            selected_quote TEXT NOT NULL,
            prefix_context TEXT NOT NULL DEFAULT '',
            suffix_context TEXT NOT NULL DEFAULT '',
            intent TEXT NOT NULL DEFAULT 'expand',
            note_text TEXT NOT NULL DEFAULT '',
            audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE VIRTUAL TABLE story_fts USING fts5(
            entry_id UNINDEXED,
            profile_id UNINDEXED,
            title,
            narrative_text,
            search_aliases,
            tokenize="unicode61 tokenchars '{DEVANAGARI_TOKENCHARS}'"
        )
        """,
    )

    now = _utc_now()
    pid = str(uuid.uuid4())
    sid = str(uuid.uuid4())
    t0_id = str(uuid.uuid4())
    t1_id = str(uuid.uuid4())
    t2_id = str(uuid.uuid4())
    mem_id = str(uuid.uuid4())
    chap_id = str(uuid.uuid4())
    rev_id = str(uuid.uuid4())
    entry_id = str(uuid.uuid4())

    conn = get_connection(db_path)
    try:
        with begin_immediate(conn):
            for stmt in v1_statements:
                conn.execute(stmt)
            conn.execute(
                """
                INSERT INTO profiles (id, display_name, preferred_language, bio_note, created_at, updated_at)
                VALUES (?, 'Asha Devi', 'auto', 'लखनऊ की यादें', ?, ?)
                """,
                (pid, now, now),
            )
            conn.execute(
                """
                INSERT INTO settings (profile_id, provider, model, api_key, key_hint, base_url, updated_at)
                VALUES (?, 'openai', 'gpt-4o-mini', 'sk-v1-legacy-secret-4321', '****4321', 'https://api.openai.com/v1', ?)
                """,
                (pid, now),
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    id, profile_id, session_number, title, language_mode,
                    session_goal, opening_hook, target_thread_ids_json, status, created_at, updated_at
                ) VALUES (?, ?, 1, 'Session 1', 'hinglish', 'Bachpan ki yaadein', 'Namaste! Aap apne bachpan ki kaun-si yaad baantna chahenge?', '[]', 'active', ?, ?)
                """,
                (sid, pid, now, now),
            )
            conn.execute(
                """
                INSERT INTO turns (
                    id, session_id, profile_id, turn_index, role, text,
                    script_mode, affect_tag, transcript_status, engine_used, provider, model, tts_hints_json, created_at
                ) VALUES (?, ?, ?, 0, 'assistant', 'Namaste! Aap apne bachpan ki kaun-si yaad baantna chahenge?', 'hinglish', 'nostalgia_warm', 'none', 'local', 'local', 'biographer-local-v1', '{}', ?)
                """,
                (t0_id, sid, pid, now),
            )
            conn.execute(
                """
                INSERT INTO turns (
                    id, session_id, profile_id, turn_index, role, text,
                    script_mode, affect_tag, transcript_status, engine_used, provider, model, tts_hints_json, created_at
                ) VALUES (?, ?, ?, 1, 'user', 'Lucknow mein Nani ke ghar aam khate the', 'hinglish', 'nostalgia_warm', 'none', 'local', 'local', 'biographer-local-v1', '{}', ?)
                """,
                (t1_id, sid, pid, now),
            )
            conn.execute(
                """
                INSERT INTO turns (
                    id, session_id, profile_id, turn_index, role, text,
                    script_mode, affect_tag, transcript_status, engine_used, provider, model, tts_hints_json, created_at
                ) VALUES (?, ?, ?, 2, 'assistant', 'Nani ke ghar ki woh garmiyan bahut pyaari rahi hongi — us aangan ki kaun-si khushbu aapko yaad hai?', 'hinglish', 'nostalgia_warm', 'none', 'local', 'local', 'biographer-local-v1', '{}', ?)
                """,
                (t2_id, sid, pid, now),
            )
            conn.execute(
                """
                INSERT INTO memory_items (
                    id, profile_id, item_type, canonical_key, label, aliases_json,
                    era, emotional_valence, mention_count, status, created_at, updated_at
                ) VALUES (?, ?, 'open_thread', 'lucknow_nani', 'Nani — Lucknow', '["नानी", "लखनऊ"]', 'bachpan', 'warm', 2, 'active', ?, ?)
                """,
                (mem_id, pid, now, now),
            )
            conn.execute(
                """
                INSERT INTO chapters (
                    id, profile_id, slug, title, era, current_version, current_revision_id, created_at, updated_at
                ) VALUES (?, ?, 'bachpan-lucknow', 'लखनऊ का बचपन', 'bachpan', 1, ?, ?, ?)
                """,
                (chap_id, pid, rev_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO chapter_revisions (
                    id, chapter_id, profile_id, version, parent_revision_id, content, change_summary, engine_used, created_at
                ) VALUES (?, ?, ?, 1, NULL, 'बचपन में लखनऊ में नानी के आँगन में आम खाते थे।', 'Initial', 'local', ?)
                """,
                (rev_id, chap_id, pid, now),
            )
            conn.execute(
                """
                INSERT INTO story_entries (
                    id, profile_id, chapter_id, source_turn_id, era, title, narrative_text, search_aliases, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'bachpan', 'नानी का घर', 'बचपन में लखनऊ में नानी के आँगन में आम खाते थे।', 'nani lucknow aam नानी लखनऊ', ?, ?)
                """,
                (entry_id, pid, chap_id, t1_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO story_fts (entry_id, profile_id, title, narrative_text, search_aliases)
                VALUES (?, ?, 'नानी का घर', 'बचपन में लखनऊ में नानी के आँगन में आम खाते थे।', 'nani lucknow aam नानी लखनऊ')
                """,
                (entry_id, pid),
            )
    finally:
        conn.close()

    return {
        "profile_id": pid,
        "session_id": sid,
        "chapter_id": chap_id,
        "entry_id": entry_id,
        "memory_id": mem_id,
    }


class TestLiveM2PauseResume(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.cfg = AppConfig(db_path=self.root / "bio.db", media_dir=self.root / "media")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _assert_respectful_aap(self, text: str) -> None:
        self.assertIsNone(
            _INFORMAL_REGISTER_RE.search(text),
            msg=f"Informal pronoun leaked: {text!r}",
        )
        lowered = text.casefold()
        self.assertTrue(
            ("aap" in lowered) or ("आप" in text),
            msg=f"Expected respectful 'aap'/'आप' register: {text!r}",
        )

    def test_v1_pre_migration_db_upgrade_zero_loss_and_dp5_settings(self) -> None:
        seeded = _seed_v1_database(self.cfg.db_path)
        pid = seeded["profile_id"]
        sid = seeded["session_id"]

        # Run idempotent migration twice explicitly before starting server
        init_db(self.cfg.db_path)
        init_db(self.cfg.db_path)

        with closing(get_connection(self.cfg.db_path)) as conn:
            settings_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(settings)").fetchall()
            }
            sessions_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            self.assertTrue(
                {"interaction_mode", "live_model", "live_voice"}.issubset(settings_cols)
            )
            self.assertTrue(
                {"paused_at", "pause_summary", "active_thread_snapshot_json"}.issubset(
                    sessions_cols
                )
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chapters").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM chapter_revisions").fetchone()[0], 1
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM story_entries").fetchone()[0], 1)

        with _running_server(self.cfg) as (base, _app):
            # Verify existing settings & FTS5 search survived intact
            st, cfg_out, raw_cfg = _http_json(f"{base}/profiles/{pid}/settings")
            self.assertEqual(st, 200)
            self.assertEqual(cfg_out["provider"], "openai")
            self.assertEqual(cfg_out["model"], "gpt-4o-mini")
            self.assertEqual(cfg_out["key_hint"], "****4321")
            self.assertEqual(cfg_out["interaction_mode"], "live_audio")
            self.assertIsNone(cfg_out["live_model"])
            self.assertIsNone(cfg_out["live_voice"])
            self.assertNotIn("sk-v1-legacy-secret-4321", raw_cfg)

            # DP-5: Set live fields, then update REST model ONLY -> live fields & secret preserved
            st, live_saved, _ = _http_json(
                f"{base}/profiles/{pid}/settings",
                method="PUT",
                payload={
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "interaction_mode": "text_fallback",
                    "live_model": "gpt-realtime",
                    "live_voice": "marin",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(live_saved["interaction_mode"], "text_fallback")
            self.assertEqual(live_saved["live_model"], "gpt-realtime")
            self.assertEqual(live_saved["live_voice"], "marin")

            st, rest_only, _ = _http_json(
                f"{base}/profiles/{pid}/settings",
                method="PUT",
                payload={"provider": "openai", "model": "gpt-4o"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(rest_only["model"], "gpt-4o")
            self.assertEqual(rest_only["key_hint"], "****4321")
            self.assertEqual(rest_only["interaction_mode"], "text_fallback")
            self.assertEqual(rest_only["live_model"], "gpt-realtime")
            self.assertEqual(rest_only["live_voice"], "marin")

            # FTS5 Devanagari search intact after migration
            st, search_res, _ = _http_json(
                f"{base}/profiles/{pid}/search?q={urllib.parse.quote('नानी')}"
            )
            self.assertEqual(st, 200)
            self.assertEqual(len(search_res["hits"]), 1)

            # Pause migrated v1 session
            st, pause_out, _ = _http_json(
                f"{base}/sessions/{sid}/pause",
                method="POST",
                payload={"profile_id": pid, "draft_user_text": "Nani ke ped ki chhaon"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(pause_out["session"]["status"], "paused")
            self.assertIn("Nani — Lucknow", pause_out["thread_snapshot"]["active_threads"])

        # Restart Uvicorn on same migrated DB and verify pause state survives + resumes
        with _running_server(self.cfg) as (base2, _app2):
            st, det, _ = _http_json(f"{base2}/sessions/{sid}")
            self.assertEqual(st, 200)
            self.assertEqual(det["session"]["status"], "paused")
            self.assertEqual(len(det["turns"]), 3)

            st, res_out, _ = _http_json(
                f"{base2}/sessions/{sid}/resume",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st, 200)
            self.assertTrue(res_out["was_paused"])
            self.assertEqual(res_out["session"]["status"], "active")
            self.assertIsNotNone(res_out["resume_turn"])
            self.assertEqual(res_out["resume_turn"]["turn_index"], 3)
            self._assert_respectful_aap(res_out["resume_prompt"])

            # Continue conversation on resumed v1 session
            st, next_turn, _ = _http_json(
                f"{base2}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "Haan, aangan mein bada aam ka ped tha", "provider": "local"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(next_turn["user_turn"]["turn_index"], 4)
            self.assertEqual(next_turn["assistant_turn"]["turn_index"], 5)

    def test_pause_resume_hindi_hinglish_persistence_and_idempotency(self) -> None:
        with _running_server(self.cfg) as (base, app):
            _, prof_hg, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Meera", "preferred_language": "hinglish"},
            )
            _, prof_hi, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "सविता", "preferred_language": "hindi"},
            )
            pid_hg = prof_hg["id"]
            pid_hi = prof_hi["id"]

            _, s_hg, _ = _http_json(
                f"{base}/profiles/{pid_hg}/sessions",
                method="POST",
                payload={"language_mode": "hinglish"},
            )
            _, s_hi, _ = _http_json(
                f"{base}/profiles/{pid_hi}/sessions",
                method="POST",
                payload={"language_mode": "hindi"},
            )
            sid_hg = s_hg["id"]
            sid_hi = s_hi["id"]

            # Hinglish session turns
            st, _, _ = _http_json(
                f"{base}/sessions/{sid_hg}/turns",
                method="POST",
                payload={"user_text": "College mein Jaipur hostel ke dost bahut yaad aate hain"},
            )
            self.assertEqual(st, 201)

            # Hindi session turns with NFD Devanagari draft to verify NFC normalization
            st, _, _ = _http_json(
                f"{base}/sessions/{sid_hi}/turns",
                method="POST",
                payload={"user_text": "बचपन में दिल्ली के स्कूल में बहुत मज़ा आता था"},
            )
            self.assertEqual(st, 201)

            decomposed_draft = "मेरी कहानियाँ"
            import unicodedata

            nfd_input = unicodedata.normalize("NFD", decomposed_draft)
            st, pause_hg, _ = _http_json(
                f"{base}/sessions/{sid_hg}/pause",
                method="POST",
                payload={
                    "profile_id": pid_hg,
                    "draft_user_text": nfd_input,
                    "interrupted_assistant_text": "Adhoora jawab jo save nahi hua",
                    "reason": "user_clicked_pause",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(pause_hg["session"]["status"], "paused")
            self.assertTrue(isinstance(pause_hg["paused_at"], str) and pause_hg["paused_at"])
            self._assert_respectful_aap(pause_hg["pause_summary"])
            snap = pause_hg["thread_snapshot"]
            self.assertEqual(snap["draft_user_text"], unicodedata.normalize("NFC", nfd_input))
            self.assertEqual(
                snap["interrupted_assistant_text"], "Adhoora jawab jo save nahi hua"
            )
            self.assertTrue(snap["last_topic_label"])
            self.assertTrue(snap["last_user_snippet"])
            self.assertTrue(snap["last_biographer_question"])
            self.assertLessEqual(len(snap["active_threads"]), 3)

            # Verify interrupted_assistant_text did NOT fabricate a turn in DB (INV-5)
            _, det_hg, _ = _http_json(f"{base}/sessions/{sid_hg}")
            self.assertEqual(len(det_hg["turns"]), 3)

            # Idempotent second pause preserves original paused_at
            time.sleep(0.02)
            st, pause_hg2, _ = _http_json(
                f"{base}/sessions/{sid_hg}/pause",
                method="POST",
                payload={"profile_id": pid_hg},
            )
            self.assertEqual(st, 200)
            self.assertEqual(pause_hg2["paused_at"], pause_hg["paused_at"])
            self.assertEqual(
                pause_hg2["thread_snapshot"]["draft_user_text"],
                snap["draft_user_text"],
            )

            # Paused session rejects both REST submit_turn & commit_live_turn with 409 SESSION_PAUSED
            st, err_turn, _ = _http_json(
                f"{base}/sessions/{sid_hg}/turns",
                method="POST",
                payload={"user_text": "Cannot add while paused"},
            )
            self.assertEqual(st, 409)
            self.assertEqual(err_turn["error"]["code"], "SESSION_PAUSED")

            with self.assertRaises(BiographerAppError) as live_ctx:
                app.state.container.biographer.commit_live_turn(
                    sid_hg,
                    profile_id=pid_hg,
                    user_text="Live blocked",
                    assistant_text="Should fail",
                )
            self.assertEqual(live_ctx.exception.status_code, 409)
            self.assertEqual(live_ctx.exception.code, "SESSION_PAUSED")

            # Hindi pause & resume
            st, pause_hi, _ = _http_json(
                f"{base}/sessions/{sid_hi}/pause",
                method="POST",
                payload={"profile_id": pid_hi},
            )
            self.assertEqual(st, 200)
            self.assertRegex(pause_hi["pause_summary"], r"[\u0900-\u097F]")
            self._assert_respectful_aap(pause_hi["pause_summary"])

        # Restart server -> verify paused state & resume both sessions cleanly
        with _running_server(self.cfg) as (base2, _app2):
            st, det_after_restart, _ = _http_json(f"{base2}/sessions/{sid_hg}")
            self.assertEqual(st, 200)
            self.assertEqual(det_after_restart["session"]["status"], "paused")
            self.assertEqual(
                det_after_restart["session"]["pause_summary"], pause_hg2["pause_summary"]
            )

            st, res_hg, _ = _http_json(
                f"{base2}/sessions/{sid_hg}/resume",
                method="POST",
                payload={"profile_id": pid_hg},
            )
            self.assertEqual(st, 200)
            self.assertTrue(res_hg["was_paused"])
            self.assertEqual(res_hg["session"]["status"], "active")
            self.assertIsNotNone(res_hg["resume_turn"])
            self.assertEqual(res_hg["resume_turn"]["turn_index"], 3)
            self.assertEqual(res_hg["resume_turn"]["text"], res_hg["resume_prompt"])
            self._assert_respectful_aap(res_hg["resume_prompt"])
            self.assertGreaterEqual(len(res_hg["resume_chips"]), 1)
            self.assertLessEqual(len(res_hg["resume_chips"]), 3)

            # Second resume on active session -> was_paused=False, resume_turn=None, zero extra turns
            st, res_hg2, _ = _http_json(
                f"{base2}/sessions/{sid_hg}/resume",
                method="POST",
                payload={"profile_id": pid_hg},
            )
            self.assertEqual(st, 200)
            self.assertFalse(res_hg2["was_paused"])
            self.assertIsNone(res_hg2["resume_turn"])

            _, det_after_res, _ = _http_json(f"{base2}/sessions/{sid_hg}")
            self.assertEqual([t["turn_index"] for t in det_after_res["turns"]], [0, 1, 2, 3])

            # Hindi resume recap is Devanagari & respectful 'आप'
            st, res_hi, _ = _http_json(
                f"{base2}/sessions/{sid_hi}/resume",
                method="POST",
                payload={"profile_id": pid_hi},
            )
            self.assertEqual(st, 200)
            self.assertTrue(res_hi["was_paused"])
            self.assertRegex(res_hi["resume_prompt"], r"[\u0900-\u097F]")
            self._assert_respectful_aap(res_hi["resume_prompt"])

    def test_inv6_deferred_resolved_archived_exclusion_and_grief_loss_safety(self) -> None:
        with _running_server(self.cfg) as (base, _app):
            _, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Kavita", "preferred_language": "hinglish"},
            )
            pid = prof["id"]

            # Create active thread + deferred + resolved + archived memories
            _, s1, _ = _http_json(
                f"{base}/profiles/{pid}/sessions", method="POST", payload={}
            )
            sid = s1["id"]
            st, _, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "Bachpan mein Lucknow mein Nani ke ghar aam khate the"},
            )
            self.assertEqual(st, 201)
            st, _, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "College mein Jaipur hostel ke dost bahut yaad aate hain"},
            )
            self.assertEqual(st, 201)

            # Defer Nani / Lucknow via hesitant_skip
            st, _, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "Nani aur Lucknow ke baare mein baat nahi karni"},
            )
            self.assertEqual(st, 201)

            # Create resolved and archived memories explicitly
            st, _, _ = _http_json(
                f"{base}/profiles/{pid}/memory",
                method="POST",
                payload={
                    "item_type": "open_thread",
                    "label": "Partition 1947",
                    "status": "resolved",
                },
            )
            self.assertEqual(st, 201)
            st, _, _ = _http_json(
                f"{base}/profiles/{pid}/memory",
                method="POST",
                payload={
                    "item_type": "theme",
                    "label": "Shimla Boarding",
                    "status": "archived",
                },
            )
            self.assertEqual(st, 201)

            # Also add a pause-time draft containing a deferred topic -> must NOT leak into snapshot
            st, pause_out, _ = _http_json(
                f"{base}/sessions/{sid}/pause",
                method="POST",
                payload={
                    "profile_id": pid,
                    "draft_user_text": "Nani ke baare mein draft",
                },
            )
            self.assertEqual(st, 200)
            serialized_pause = json.dumps(pause_out, ensure_ascii=False).casefold()
            for forbidden in ("nani", "नानी", "lucknow", "लखनऊ", "partition", "shimla"):
                self.assertNotIn(forbidden, serialized_pause)

            # Attempt to inject deferred/resolved/archived topics via selected_thread -> blocked!
            for attempt in ("Nani", "नानी", "lucknow", "Partition 1947", "Shimla Boarding"):
                st, res_attempt, _ = _http_json(
                    f"{base}/sessions/{sid}/resume",
                    method="POST",
                    payload={"profile_id": pid, "selected_thread": attempt},
                )
                self.assertEqual(st, 200)
                combined = (
                    res_attempt["resume_prompt"]
                    + " "
                    + " ".join(res_attempt["resume_chips"])
                    + " "
                    + json.dumps(res_attempt["thread_snapshot"], ensure_ascii=False)
                ).casefold()
                for forbidden in ("nani", "नानी", "lucknow", "लखनऊ", "partition", "shimla"):
                    self.assertNotIn(forbidden, combined)
                self.assertIn("jaipur", combined)
                # Re-pause for next injection probe
                _http_json(
                    f"{base}/sessions/{sid}/pause",
                    method="POST",
                    payload={"profile_id": pid},
                )

            # Post-pause deferral: pause with Pune active, defer Pune while paused, then resume
            st, _, _ = _http_json(
                f"{base}/sessions/{sid}/resume",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st, 200)
            st, pune_mem, _ = _http_json(
                f"{base}/profiles/{pid}/memory",
                method="POST",
                payload={
                    "item_type": "open_thread",
                    "label": "Pune Factory",
                    "status": "active",
                },
            )
            self.assertEqual(st, 201)
            st, _, _ = _http_json(
                f"{base}/sessions/{sid}/pause",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st, 200)
            st, _, _ = _http_json(
                f"{base}/profiles/{pid}/memory/{pune_mem['id']}",
                method="PATCH",
                payload={"status": "deferred"},
            )
            self.assertEqual(st, 200)

            st, res_after_defer, _ = _http_json(
                f"{base}/sessions/{sid}/resume",
                method="POST",
                payload={"profile_id": pid, "selected_thread": "Pune Factory"},
            )
            self.assertEqual(st, 200)
            self.assertNotIn("pune", res_after_defer["resume_prompt"].casefold())
            self.assertNotIn(
                "pune",
                " ".join(res_after_defer["resume_chips"]).casefold(),
            )

            # Grief session pause + resume: gentle pacing, 'aap', zero celebratory words or '!'
            _, s_grief, _ = _http_json(
                f"{base}/profiles/{pid}/sessions",
                method="POST",
                payload={"language_mode": "hindi"},
            )
            grief_sid = s_grief["id"]
            st, _, _ = _http_json(
                f"{base}/sessions/{grief_sid}/turns",
                method="POST",
                payload={"user_text": "दादा के गुज़र जाने का दुख आज भी बहुत भारी लगता है!"},
            )
            self.assertEqual(st, 201)
            st, g_pause, _ = _http_json(
                f"{base}/sessions/{grief_sid}/pause",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st, 200)
            self.assertEqual(g_pause["thread_snapshot"]["paused_affect"], "grief_loss")
            self._assert_respectful_aap(g_pause["pause_summary"])
            self.assertIsNone(_CELEBRATORY_WORDS_RE.search(g_pause["pause_summary"]))

            st, g_resume, _ = _http_json(
                f"{base}/sessions/{grief_sid}/resume",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st, 200)
            self._assert_respectful_aap(g_resume["resume_prompt"])
            self.assertIsNone(_CELEBRATORY_WORDS_RE.search(g_resume["resume_prompt"]))
            for chip in g_resume["resume_chips"]:
                self.assertIsNone(_CELEBRATORY_WORDS_RE.search(chip))
            self.assertLess(g_resume["resume_turn"]["tts_hints"]["rate"], 0.9)
            self.assertLess(g_resume["resume_turn"]["tts_hints"]["pitch"], 1.0)

    def test_inv2_idor_completed_guard_and_commit_live_turn_invariants(self) -> None:
        with _running_server(self.cfg) as (base, app):
            _, prof_a, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Profile A", "preferred_language": "hinglish"},
            )
            _, prof_b, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Profile B", "preferred_language": "hinglish"},
            )
            pid_a = prof_a["id"]
            pid_b = prof_b["id"]

            audio_a = _upload_wav(base, pid_a)
            audio_b = _upload_wav(base, pid_b)
            _, sess_a, _ = _http_json(
                f"{base}/profiles/{pid_a}/sessions", method="POST", payload={}
            )
            sid_a = sess_a["id"]

            # Cross-profile IDOR on pause & resume -> 404 SESSION_NOT_FOUND
            st, err_p, _ = _http_json(
                f"{base}/sessions/{sid_a}/pause",
                method="POST",
                payload={"profile_id": pid_b},
            )
            self.assertEqual(st, 404)
            self.assertEqual(err_p["error"]["code"], "SESSION_NOT_FOUND")

            st, err_r, _ = _http_json(
                f"{base}/sessions/{sid_a}/resume",
                method="POST",
                payload={"profile_id": pid_b},
            )
            self.assertEqual(st, 404)
            self.assertEqual(err_r["error"]["code"], "SESSION_NOT_FOUND")

            # Missing profile_id fails 422 validation
            st, _, _ = _http_json(
                f"{base}/sessions/{sid_a}/pause",
                method="POST",
                payload={},
            )
            self.assertEqual(st, 422)

            engine = app.state.container.biographer

            # Cross-profile commit_live_turn -> 404 SESSION_NOT_FOUND
            with self.assertRaises(BiographerAppError) as ctx_s:
                engine.commit_live_turn(
                    sid_a,
                    profile_id=pid_b,
                    user_text="Hijack",
                    assistant_text="No",
                )
            self.assertEqual(ctx_s.exception.status_code, 404)
            self.assertEqual(ctx_s.exception.code, "SESSION_NOT_FOUND")

            # Cross-profile audio_id -> 404 AUDIO_NOT_FOUND
            with self.assertRaises(BiographerAppError) as ctx_a:
                engine.commit_live_turn(
                    sid_a,
                    profile_id=pid_a,
                    user_text="",
                    audio_id=audio_b["id"],
                    assistant_text="Should fail",
                )
            self.assertEqual(ctx_a.exception.status_code, 404)
            self.assertEqual(ctx_a.exception.code, "AUDIO_NOT_FOUND")

            # Empty assistant_text -> 422 EMPTY_ASSISTANT_TURN (INV-5)
            with self.assertRaises(BiographerAppError) as ctx_e:
                engine.commit_live_turn(
                    sid_a,
                    profile_id=pid_a,
                    user_text="Bina jawab ke",
                    assistant_text="   ",
                )
            self.assertEqual(ctx_e.exception.status_code, 422)
            self.assertEqual(ctx_e.exception.code, "EMPTY_ASSISTANT_TURN")

            # Audio-only without STT (INV-8) forces text="" & transcript_status="none"
            pair_audio_only = engine.commit_live_turn(
                sid_a,
                profile_id=pid_a,
                user_text="   ",
                audio_id=audio_a["id"],
                transcript_status="transcribed",
                assistant_text="Aapka voice note surakshit save ho gaya hai, aap chahein to caption jod sakte hain.",
                assistant_interrupted=True,
                provider="local",
            )
            self.assertEqual(pair_audio_only.user_turn.text, "")
            self.assertEqual(pair_audio_only.user_turn.transcript_status, "none")
            self.assertEqual(pair_audio_only.user_turn.audio_id, audio_a["id"])
            self.assertEqual(pair_audio_only.user_turn.turn_index, 1)
            self.assertEqual(pair_audio_only.assistant_turn.turn_index, 2)
            self.assertTrue(pair_audio_only.assistant_turn.tts_hints.get("interrupted"))

            # Transcribed live turn extracts memories cleanly
            pair_tx = engine.commit_live_turn(
                sid_a,
                profile_id=pid_a,
                user_text="Jaipur mein college ke doston ke saath chai peete the",
                transcript_status="transcribed",
                assistant_text="Jaipur ke college ke din bahut yaadgar rahe honge — kaun-se dost sabse kareeb the?",
                provider="openai",
                model="gpt-realtime",
            )
            self.assertEqual(pair_tx.user_turn.transcript_status, "transcribed")
            self.assertEqual(pair_tx.assistant_turn.engine_used, "live_llm")
            self.assertEqual(pair_tx.assistant_turn.provider, "openai")
            self.assertEqual(pair_tx.assistant_turn.model, "gpt-realtime")
            self.assertGreaterEqual(len(pair_tx.extracted_memories), 1)

            # Completed session rejects pause, resume, submit_turn, and commit_live_turn with 409 SESSION_COMPLETED
            with closing(get_connection(self.cfg.db_path)) as conn:
                with begin_immediate(conn):
                    conn.execute(
                        "UPDATE sessions SET status = 'completed' WHERE id = ?",
                        (sid_a,),
                    )

            st, comp_p, _ = _http_json(
                f"{base}/sessions/{sid_a}/pause",
                method="POST",
                payload={"profile_id": pid_a},
            )
            self.assertEqual(st, 409)
            self.assertEqual(comp_p["error"]["code"], "SESSION_COMPLETED")

            st, comp_r, _ = _http_json(
                f"{base}/sessions/{sid_a}/resume",
                method="POST",
                payload={"profile_id": pid_a},
            )
            self.assertEqual(st, 409)
            self.assertEqual(comp_r["error"]["code"], "SESSION_COMPLETED")

            st, comp_t, _ = _http_json(
                f"{base}/sessions/{sid_a}/turns",
                method="POST",
                payload={"user_text": "After complete"},
            )
            self.assertEqual(st, 409)
            self.assertEqual(comp_t["error"]["code"], "SESSION_COMPLETED")

            with self.assertRaises(BiographerAppError) as ctx_comp:
                engine.commit_live_turn(
                    sid_a,
                    profile_id=pid_a,
                    user_text="After complete",
                    assistant_text="Should fail",
                )
            self.assertEqual(ctx_comp.exception.status_code, 409)
            self.assertEqual(ctx_comp.exception.code, "SESSION_COMPLETED")

    def test_concurrency_races_resume_pause_turn_and_inflight_http_guard(self) -> None:
        with _running_server(self.cfg) as (base, app):
            _, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "RaceTester", "preferred_language": "hinglish"},
            )
            pid = prof["id"]
            _, sess, _ = _http_json(
                f"{base}/profiles/{pid}/sessions", method="POST", payload={}
            )
            sid = sess["id"]
            st, _, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "1992 mein Pune mein pehli baar hostel gaya tha"},
            )
            self.assertEqual(st, 201)

            # Race 1: 8 concurrent POST /resume calls -> exactly 1 was_paused=True & 1 recap turn
            st, _, _ = _http_json(
                f"{base}/sessions/{sid}/pause",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st, 200)

            def _do_resume(_i: int) -> tuple[int, dict[str, Any] | None]:
                code, body, _ = _http_json(
                    f"{base}/sessions/{sid}/resume",
                    method="POST",
                    payload={"profile_id": pid},
                )
                return code, body

            with ThreadPoolExecutor(max_workers=8) as pool:
                resume_results = list(pool.map(_do_resume, range(8)))

            self.assertTrue(all(code == 200 for code, _ in resume_results))
            was_paused_flags = [body["was_paused"] for _, body in resume_results if body]
            resume_turns = [body["resume_turn"] for _, body in resume_results if body and body["resume_turn"]]
            self.assertEqual(was_paused_flags.count(True), 1)
            self.assertEqual(was_paused_flags.count(False), 7)
            self.assertEqual(len(resume_turns), 1)

            _, det_after_r1, _ = _http_json(f"{base}/sessions/{sid}")
            self.assertEqual(
                [t["turn_index"] for t in det_after_r1["turns"]],
                [0, 1, 2, 3],
            )

            # Race 2: Concurrent POST /pause vs submit_turn & commit_live_turn
            barrier = threading.Barrier(6)
            engine = app.state.container.biographer

            def _pause_worker() -> tuple[str, int]:
                barrier.wait()
                code, _, _ = _http_json(
                    f"{base}/sessions/{sid}/pause",
                    method="POST",
                    payload={"profile_id": pid},
                )
                return "pause", code

            def _http_turn_worker(idx: int) -> tuple[str, int]:
                barrier.wait()
                code, body, _ = _http_json(
                    f"{base}/sessions/{sid}/turns",
                    method="POST",
                    payload={"user_text": f"Pune ki shaam {idx}"},
                )
                if code == 409:
                    assert body is not None
                    assert body["error"]["code"] == "SESSION_PAUSED"
                return "turn", code

            def _live_turn_worker(idx: int) -> tuple[str, int]:
                barrier.wait()
                try:
                    engine.commit_live_turn(
                        sid,
                        profile_id=pid,
                        user_text=f"Live Pune {idx}",
                        assistant_text=f"Aapki Pune ki shaam {idx} yaadgar rahi hogi.",
                    )
                    return "live", 201
                except BiographerAppError as exc:
                    self.assertEqual(exc.status_code, 409)
                    self.assertEqual(exc.code, "SESSION_PAUSED")
                    return "live", 409

            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [
                    pool.submit(_pause_worker),
                    pool.submit(_http_turn_worker, 1),
                    pool.submit(_http_turn_worker, 2),
                    pool.submit(_live_turn_worker, 3),
                    pool.submit(_live_turn_worker, 4),
                    pool.submit(_http_turn_worker, 5),
                ]
                race2_outcomes = [f.result() for f in futs]

            self.assertIn(("pause", 200), race2_outcomes)
            for kind, code in race2_outcomes:
                if kind in ("turn", "live"):
                    self.assertIn(code, (201, 409))

            _, det_r2, _ = _http_json(f"{base}/sessions/{sid}")
            self.assertEqual(det_r2["session"]["status"], "paused")
            indices = [t["turn_index"] for t in det_r2["turns"]]
            self.assertEqual(indices, list(range(len(det_r2["turns"]))))

            # After pause settled, every turn submission must fail 409
            st, late_err, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "Too late"},
            )
            self.assertEqual(st, 409)
            self.assertEqual(late_err["error"]["code"], "SESSION_PAUSED")

            # Race 3: Pause fires DURING an in-flight outbound LLM HTTP call -> BEGIN IMMEDIATE rejects 409
            _, _, _ = _http_json(
                f"{base}/sessions/{sid}/resume",
                method="POST",
                payload={"profile_id": pid},
            )
            _, det_before_r3, _ = _http_json(f"{base}/sessions/{sid}")
            turns_before_r3 = len(det_before_r3["turns"])

            @contextmanager
            def _pause_mid_http(req: urllib.request.Request, timeout: float = 25.0):
                del req, timeout
                # Pause the session concurrently while outbound HTTP is "in flight"
                p_res = engine.pause_session(sid, SessionPauseRequest(profile_id=pid))
                self.assertEqual(p_res.session.status, "paused")
                yield _FakeHttpResponse(
                    status=200,
                    payload=json.dumps(
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": "Aapki yeh yaad bahut pyaari hai."
                                    }
                                }
                            ]
                        }
                    ).encode("utf-8"),
                )

            slow_llm = LLMProviderClient(config=self.cfg, transport=_pause_mid_http)
            engine.llm_client = slow_llm

            with self.assertRaises(BiographerAppError) as mid_ctx:
                engine.submit_turn(
                    sid,
                    TurnCreate(user_text="Delhi ke din yaad aaye"),
                    ephemeral_provider="openai",
                    ephemeral_api_key="sk-inflight-test-1234",
                    ephemeral_model="gpt-4o-mini",
                )
            self.assertEqual(mid_ctx.exception.status_code, 409)
            self.assertEqual(mid_ctx.exception.code, "SESSION_PAUSED")

            _, det_after_r3, _ = _http_json(f"{base}/sessions/{sid}")
            self.assertEqual(len(det_after_r3["turns"]), turns_before_r3)
            # Confirm no memory from the rejected mid-flight turn leaked into memory_items
            st, mem_list, _ = _http_json(f"{base}/profiles/{pid}/memory")
            self.assertEqual(st, 200)
            self.assertFalse(
                any("delhi" in m["canonical_key"] for m in mem_list["items"])
            )


if __name__ == "__main__":
    unittest.main()
