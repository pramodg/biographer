"""Real SQLite WAL/FTS5 + live Uvicorn HTTP tests for M6-book (zero domain mocks)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.db.store import SqliteStore
from app.main import create_app
from app.schemas.api import (
    AnnotationCreate,
    AnnotationUpdate,
    BiographerAppError,
    BookCompileRequest,
    ChapterExpandRequest,
    ChapterRestoreRequest,
    ProfileCreate,
    SettingsUpdate,
)
from app.services.audio import AudioService
from app.services.book import BookService
from app.services.language import LanguageService
from app.services.llm_providers import LLMProviderClient
from app.services.memory import MemoryService


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, str]:
    data = None
    req_headers = dict(headers or {})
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
        yield f"http://127.0.0.1:{port}/api/v1"
    finally:
        srv.should_exit = True
        thread.join(timeout=5.0)


def _seed_session_and_turns(
    db_path: Path,
    profile_id: str,
    session_number: int,
    turns: list[dict[str, Any]],
    *,
    language_mode: str = "auto",
) -> str:
    session_id = str(uuid.uuid4())
    now = _utc_now()
    with closing(get_connection(db_path)) as conn:
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO sessions (
                    id, profile_id, session_number, title, language_mode,
                    session_goal, opening_hook, target_thread_ids_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '', '', '[]', 'active', ?, ?)
                """,
                (
                    session_id,
                    profile_id,
                    session_number,
                    f"Session {session_number}",
                    language_mode,
                    now,
                    now,
                ),
            )
            for idx, turn in enumerate(turns):
                conn.execute(
                    """
                    INSERT INTO turns (
                        id, session_id, profile_id, turn_index, role, text,
                        script_mode, affect_tag, audio_id, transcript_status,
                        engine_used, provider, model, tts_hints_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'local', 'local', NULL, '{}', ?)
                    """,
                    (
                        turn.get("id") or str(uuid.uuid4()),
                        session_id,
                        profile_id,
                        idx,
                        turn.get("role", "user"),
                        turn.get("text", ""),
                        turn.get("script_mode", "hinglish"),
                        turn.get("affect_tag", "neutral_detail"),
                        turn.get("audio_id"),
                        turn.get("transcript_status", "none"),
                        now,
                    ),
                )
    return session_id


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


class BookModuleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = AppConfig(
            db_path=self.root / "biographer.db",
            media_dir=self.root / "media",
        )
        init_db(self.cfg.db_path)
        self.store = SqliteStore(self.cfg)
        self.audio = AudioService(self.cfg)
        self.language = LanguageService()
        self.llm_client = LLMProviderClient(self.cfg)
        self.memory = MemoryService(self.cfg, self.language)
        self.book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _upload_webm(self, profile_id: str, marker: bytes = b"opus-frame") -> str:
        payload = b"\x1a\x45\xdf\xa3" + marker + b"\x00" * 32
        asset = self.audio.save_upload(
            profile_id=profile_id,
            filename="clip.webm",
            content_type="audio/webm;codecs=opus",
            data=payload,
            duration_ms=1400,
        )
        return asset.id

    def test_compile_hybrid_timeline_and_devanagari_cross_script_fts5(self) -> None:
        prof_a = self.store.create_profile(
            ProfileCreate(display_name="Aarav", preferred_language="auto")
        )
        prof_b = self.store.create_profile(
            ProfileCreate(display_name="Meera", preferred_language="hindi")
        )
        audio_a = self._upload_webm(prof_a.id, b"captioned")
        audio_uncaptioned = self._upload_webm(prof_a.id, b"uncaptioned")

        s1 = _seed_session_and_turns(
            self.cfg.db_path,
            prof_a.id,
            1,
            [
                {"role": "assistant", "text": "Namaste! Apne bachpan ke baare mein batayein."},
                {
                    "role": "user",
                    "text": "Bachpan mein Lucknow mein Nani ke ghar garmiyon ki chhutti mein aam khate the",
                    "affect_tag": "nostalgia_warm",
                },
                {
                    "role": "user",
                    "text": "हाँ, मुझे अपनी नानी की बहुत याद आती है",
                    "script_mode": "hindi",
                    "affect_tag": "nostalgia_warm",
                    "audio_id": audio_a,
                    "transcript_status": "browser_caption",
                },
                {
                    "role": "user",
                    "text": "1998 mein pehli naukri aur career ki shuruat mein bahut mehnat ki",
                    "affect_tag": "struggle_conflict",
                },
                {
                    "role": "user",
                    "text": "Is baare mein baat nahi karni",
                    "affect_tag": "hesitant_skip",
                },
                {
                    "role": "user",
                    "text": "",
                    "audio_id": audio_uncaptioned,
                    "transcript_status": "none",
                },
            ],
        )
        _seed_session_and_turns(
            self.cfg.db_path,
            prof_b.id,
            1,
            [
                {
                    "role": "user",
                    "text": "मेरी नानी लखनऊ के पुराने घर में रहती थीं",
                    "script_mode": "hindi",
                    "affect_tag": "nostalgia_warm",
                }
            ],
        )

        # Empty session_ids=[] is safe and returns 0 entries
        empty_compile = self.book.compile_book(prof_a.id, BookCompileRequest(session_ids=[]))
        self.assertEqual(empty_compile.timeline_count, 0)
        self.assertEqual(empty_compile.chapters, [])

        # Compile Profile A (excluding hesitant_skip and uncaptioned audio-only turns)
        compiled = self.book.compile_book(prof_a.id, BookCompileRequest(session_ids=[s1]))
        self.assertEqual(compiled.timeline_count, 3)
        self.assertGreaterEqual(len(compiled.chapters), 2)
        eras = [c.era for c in compiled.chapters]
        self.assertEqual(eras[0], "bachpan")
        self.assertIn("career", eras)

        # Timeline ordering, era filter, and cross-script topic filter
        timeline = self.book.get_timeline(prof_a.id)
        self.assertEqual(len(timeline.entries), 3)
        self.assertEqual(timeline.entries[0].era, "bachpan")
        self.assertEqual(timeline.entries[-1].era, "career")
        self.assertEqual(timeline.entries[-1].year_start, 1998)
        self.assertIn(audio_a, [e.source_audio_id for e in timeline.entries])

        career_tl = self.book.get_timeline(prof_a.id, era="career")
        self.assertEqual(len(career_tl.entries), 1)
        self.assertEqual(career_tl.entries[0].year_start, 1998)

        with self.assertRaises(BiographerAppError) as invalid_era_ctx:
            self.book.get_timeline(prof_a.id, era="nonexistent_era")
        self.assertEqual(invalid_era_ctx.exception.status_code, 422)

        nani_topic_tl = self.book.get_timeline(prof_a.id, topic="नानी")
        self.assertEqual(len(nani_topic_tl.entries), 2)

        # Compile Profile B separately
        self.book.compile_book(prof_b.id, BookCompileRequest())

        # AC-3 FTS5 Devanagari combining-mark integrity + cross-script + isolation
        res_deva = self.book.search(prof_a.id, "नानी")
        self.assertEqual(len(res_deva.hits), 2)
        self.assertTrue(all(h.entry.profile_id == prof_a.id for h in res_deva.hits))

        # Partial combining-mark stem "नान" MUST return 0 false hits
        res_partial = self.book.search(prof_a.id, "नान")
        self.assertEqual(len(res_partial.hits), 0)

        # Cross-script queries: "nani" <-> "नानी", "लखनऊ" <-> "lucknow"
        res_roman = self.book.search(prof_a.id, "nani")
        self.assertEqual(len(res_roman.hits), 2)
        res_lko_deva = self.book.search(prof_a.id, "लखनऊ")
        self.assertEqual(len(res_lko_deva.hits), 1)
        self.assertIn("Lucknow", res_lko_deva.hits[0].entry.narrative_text)

        res_b_lko = self.book.search(prof_b.id, "lucknow")
        self.assertEqual(len(res_b_lko.hits), 1)
        self.assertEqual(res_b_lko.hits[0].entry.profile_id, prof_b.id)

        # Adversarial FTS5 syntax punctuation queries must NEVER 500
        for tricky_q in ("?:-C++", "C++", "AND OR NOT", "???", '""', "Nani:Lucknow?"):
            res_q = self.book.search(prof_a.id, tricky_q)
            self.assertEqual(res_q.profile_id, prof_a.id)

    def test_compile_book_incremental_revision_immutability_inv1(self) -> None:
        prof = self.store.create_profile(ProfileCreate(display_name="Riya"))
        _seed_session_and_turns(
            self.cfg.db_path,
            prof.id,
            1,
            [
                {
                    "role": "user",
                    "text": "Bachpan mein 1994 mein school jaate the",
                    "affect_tag": "nostalgia_warm",
                }
            ],
        )
        c1 = self.book.compile_book(prof.id, BookCompileRequest())
        ch_id = c1.chapters[0].id
        v1_detail = self.book.get_chapter_detail(ch_id)
        v1_content = v1_detail.revision.content

        # Idempotent recompile creates no spurious v2
        c1_again = self.book.compile_book(prof.id, BookCompileRequest())
        self.assertEqual(c1_again.chapters[0].current_version, 1)

        # Add a second session in the same era and compile only session 2 (Guardrail 1 + INV-1)
        s2 = _seed_session_and_turns(
            self.cfg.db_path,
            prof.id,
            2,
            [
                {
                    "role": "user",
                    "text": "Bachpan mein Nani ke aangan mein baarish dekhna pasand tha",
                    "affect_tag": "nostalgia_warm",
                }
            ],
        )
        c2 = self.book.compile_book(prof.id, BookCompileRequest(session_ids=[s2]))
        self.assertEqual(c2.chapters[0].current_version, 2)

        revs = self.book.list_revisions(ch_id)
        self.assertEqual([r.version for r in revs], [1, 2])
        self.assertEqual(revs[0].content, v1_content)
        self.assertEqual(revs[1].parent_revision_id, revs[0].id)
        self.assertIn("1994", revs[1].content)
        self.assertIn("aangan", revs[1].content)

    def test_unicode_codepoint_highlights_nfd_emojis_and_stale_revision_409(self) -> None:
        prof = self.store.create_profile(ProfileCreate(display_name="Kiran"))
        _seed_session_and_turns(
            self.cfg.db_path,
            prof.id,
            1,
            [
                {
                    "role": "user",
                    "text": "🏡 मेरी ऩानी \u0958िले के पास रहती थीं 😊 और आम के पेड़ के नीचे कहानियाँ सुनाती थीं।",
                    "script_mode": "hindi",
                    "affect_tag": "nostalgia_warm",
                }
            ],
        )
        compiled = self.book.compile_book(prof.id, BookCompileRequest())
        ch = compiled.chapters[0]
        detail = self.book.get_chapter_detail(ch.id)
        v1_content = detail.revision.content

        # Verify stored content is strictly Unicode NFC (\u0958 -> \u0915\u093c, \u0928\u093c -> \u0929)
        self.assertEqual(v1_content, unicodedata.normalize("NFC", v1_content))

        quote_nfc = unicodedata.normalize("NFC", "ऩानी क़िले के पास")
        self.assertIn(quote_nfc, v1_content)
        start_cp = v1_content.index(quote_nfc)
        end_cp = start_cp + len(quote_nfc)

        # UTF-16 length would differ due to 🏡 emoji; NFD (\u0928\u093c) differs in code points from NFC (\u0929)
        nfd_quote = unicodedata.normalize("NFD", quote_nfc)
        self.assertNotEqual(nfd_quote, quote_nfc)
        self.assertNotEqual(len(nfd_quote), len(quote_nfc))

        ann_v1 = self.book.create_annotation(
            ch.id,
            AnnotationCreate(
                chapter_revision_id=detail.revision.id,
                start_offset=start_cp,
                end_offset=end_cp,
                selected_quote=nfd_quote,
                prefix_context=v1_content[max(0, start_cp - 12) : start_cp],
                suffix_context=v1_content[end_cp : end_cp + 12],
                intent="expand",
                note_text="क़िले के आँगन के बारे में और बताइए।",
            ),
        )
        self.assertEqual(ann_v1.selected_quote, quote_nfc)
        self.assertEqual(v1_content[ann_v1.start_offset : ann_v1.end_offset], quote_nfc)

        # Clearing note_text when audio_id is None must fail 422
        with self.assertRaises(BiographerAppError) as empty_upd_ctx:
            self.book.update_annotation(ann_v1.id, AnnotationUpdate(note_text="   "))
        self.assertEqual(empty_upd_ctx.exception.status_code, 422)

        # Invalid export format fails 422
        with self.assertRaises(BiographerAppError) as bad_fmt_ctx:
            self.book.export_book(prof.id, fmt="pdf")
        self.assertEqual(bad_fmt_ctx.exception.status_code, 422)

        # Out-of-bounds / mismatched offsets fail 422
        with self.assertRaises(BiographerAppError) as oob_ctx:
            self.book.create_annotation(
                ch.id,
                AnnotationCreate(
                    chapter_revision_id=detail.revision.id,
                    start_offset=start_cp + 1,
                    end_offset=end_cp + 1,
                    selected_quote=quote_nfc,
                    intent="expand",
                    note_text="bad offset",
                ),
            )
        self.assertEqual(oob_ctx.exception.status_code, 422)

        with self.assertRaises(BiographerAppError) as beyond_ctx:
            self.book.create_annotation(
                ch.id,
                AnnotationCreate(
                    chapter_revision_id=detail.revision.id,
                    start_offset=0,
                    end_offset=len(v1_content) + 10,
                    selected_quote=quote_nfc,
                    intent="expand",
                    note_text="beyond end",
                ),
            )
        self.assertEqual(beyond_ctx.exception.status_code, 422)

        # Add a pending anchor on another unique phrase, then expand chapter to v2
        # using only ann_v1 so v1 becomes stale while "आम के पेड़" remains unique in v2.
        mango_quote = "आम के पेड़"
        m_start = v1_content.index(mango_quote)
        m_end = m_start + len(mango_quote)
        m_prefix = v1_content[max(0, m_start - 10) : m_start]
        m_suffix = v1_content[m_end : m_end + 10]

        v2_detail = self.book.expand_chapter(
            ch.id,
            ChapterExpandRequest(annotation_ids=[ann_v1.id], expected_version=1),
        )
        self.assertEqual(v2_detail.chapter.current_version, 2)

        # Stale v1 anchor WITH unique prefix+quote+suffix remaps onto v2 cleanly
        remapped_stale = self.book.create_annotation(
            ch.id,
            AnnotationCreate(
                chapter_revision_id=detail.revision.id,
                start_offset=m_start,
                end_offset=m_end,
                selected_quote=mango_quote,
                prefix_context=m_prefix,
                suffix_context=m_suffix,
                intent="add_detail",
                note_text="आम के पेड़ पर झूला भी था।",
            ),
        )
        self.assertEqual(remapped_stale.chapter_revision_id, v2_detail.revision.id)
        self.assertEqual(
            v2_detail.revision.content[
                remapped_stale.start_offset : remapped_stale.end_offset
            ],
            mango_quote,
        )

        # Stale v1 anchor WITHOUT unique prefix+quote+suffix (altered context) fails 409
        with self.assertRaises(BiographerAppError) as stale_ctx:
            self.book.create_annotation(
                ch.id,
                AnnotationCreate(
                    chapter_revision_id=detail.revision.id,
                    start_offset=m_start,
                    end_offset=m_end,
                    selected_quote=mango_quote,
                    prefix_context="गलत संदर्भ ",
                    suffix_context=" नहीं मिलता",
                    intent="expand",
                    note_text="stale conflict",
                ),
            )
        self.assertEqual(stale_ctx.exception.status_code, 409)
        self.assertEqual(stale_ctx.exception.code, "STALE_REVISION")

    def test_expand_audio_only_dp5_reconciliation_remapping_diff_and_restore(self) -> None:
        prof = self.store.create_profile(
            ProfileCreate(display_name="Vikram", preferred_language="hinglish")
        )
        audio_only_id = self._upload_webm(prof.id, b"audio-only-feedback")
        audio_combo_id = self._upload_webm(prof.id, b"combo-feedback")

        _seed_session_and_turns(
            self.cfg.db_path,
            prof.id,
            1,
            [
                {
                    "role": "user",
                    "text": "Bachpan mein Nani ke ghar aam khate the aur subah bagiche mein khelte the.",
                    "affect_tag": "nostalgia_warm",
                },
                {
                    "role": "user",
                    "text": "Bachpan mein 1995 mein Shimla gaye the aur barf dekhi thi.",
                    "affect_tag": "nostalgia_warm",
                },
            ],
        )

        compiled = self.book.compile_book(prof.id, BookCompileRequest())
        ch = compiled.chapters[0]
        v1_detail = self.book.get_chapter_detail(ch.id)
        v1_content = v1_detail.revision.content
        v1_rev_id = v1_detail.revision.id

        # 1. Audio-only feedback annotation on Paragraph 1 (note_text == "", INV-8)
        q_nani = "Nani ke ghar"
        n_start = v1_content.index(q_nani)
        n_end = n_start + len(q_nani)
        ann_audio_only = self.book.create_annotation(
            ch.id,
            AnnotationCreate(
                chapter_revision_id=v1_rev_id,
                start_offset=n_start,
                end_offset=n_end,
                selected_quote=q_nani,
                prefix_context=v1_content[max(0, n_start - 12) : n_start],
                suffix_context=v1_content[n_end : n_end + 12],
                intent="expand",
                note_text="   ",  # whitespace normalizes to ""
                audio_id=audio_only_id,
            ),
        )
        self.assertEqual(ann_audio_only.note_text, "")
        self.assertEqual(ann_audio_only.audio_id, audio_only_id)

        # 2. Surviving pending text+audio annotation AFTER Paragraph 1 (offset will shift!)
        q_barf = "barf dekhi thi"
        b_start = v1_content.index(q_barf)
        b_end = b_start + len(q_barf)
        ann_pending_shift = self.book.create_annotation(
            ch.id,
            AnnotationCreate(
                chapter_revision_id=v1_rev_id,
                start_offset=b_start,
                end_offset=b_end,
                selected_quote=q_barf,
                prefix_context=v1_content[max(0, b_start - 12) : b_start],
                suffix_context=v1_content[b_end : b_end + 12],
                intent="add_detail",
                note_text="Us din chai aur pakode bhi khaye the.",
                audio_id=audio_combo_id,
            ),
        )

        # 3. correct_fact annotation on "1995" -> "1996" (triggers DP-5 reconciliation)
        q_year = "1995"
        y_start = v1_content.index(q_year)
        y_end = y_start + len(q_year)
        ann_fact = self.book.create_annotation(
            ch.id,
            AnnotationCreate(
                chapter_revision_id=v1_rev_id,
                start_offset=y_start,
                end_offset=y_end,
                selected_quote=q_year,
                prefix_context=v1_content[max(0, y_start - 12) : y_start],
                suffix_context=v1_content[y_end : y_end + 12],
                intent="correct_fact",
                note_text="1996",
            ),
        )

        # Expand using ann_audio_only and ann_fact (leaving ann_pending_shift pending!)
        v2_detail = self.book.expand_chapter(
            ch.id,
            ChapterExpandRequest(
                expected_version=1,
                annotation_ids=[ann_audio_only.id, ann_fact.id],
            ),
        )
        self.assertEqual(v2_detail.chapter.current_version, 2)
        self.assertEqual(v2_detail.revision.parent_revision_id, v1_rev_id)
        v2_content = v2_detail.revision.content
        self.assertIn("1996", v2_content)
        self.assertNotIn("1995", v2_content)
        # INV-8: Audio-only feedback references audio_id honestly, never fabricating spoken prose
        self.assertIn(audio_only_id[:8], v2_content)

        # Verify surviving annotation was deterministically remapped to shifted v2 offsets
        ann_map = {a.id: a for a in v2_detail.annotations}
        self.assertEqual(ann_map[ann_audio_only.id].status, "applied")
        self.assertEqual(ann_map[ann_fact.id].status, "applied")
        remapped = ann_map[ann_pending_shift.id]
        self.assertEqual(remapped.status, "pending")
        self.assertEqual(remapped.chapter_revision_id, v2_detail.revision.id)
        self.assertNotEqual(remapped.start_offset, b_start)
        self.assertEqual(v2_content[remapped.start_offset : remapped.end_offset], q_barf)

        # DP-5: Verify story_entries and FTS5 reconciled to 1996 with reconciled_revision_id
        shimla_entry = [e for e in v2_detail.story_entries if "Shimla" in e.narrative_text][0]
        self.assertEqual(shimla_entry.reconciled_revision_id, v2_detail.revision.id)
        self.assertIn("1996", shimla_entry.narrative_text)
        self.assertNotIn("1995", shimla_entry.narrative_text)
        self.assertEqual(shimla_entry.year_start, 1996)

        self.assertEqual(len(self.book.search(prof.id, "1996").hits), 1)
        self.assertEqual(len(self.book.search(prof.id, "1995").hits), 0)

        # Diff v1 vs v2 + Guardrail 3 (404 on missing version)
        diff = self.book.diff_revisions(ch.id, from_version=1, to_version=2)
        self.assertGreater(diff.added_lines, 0)
        self.assertGreater(diff.removed_lines, 0)
        self.assertTrue(any(ln.startswith("+") and "1996" in ln for ln in diff.unified_diff))

        with self.assertRaises(BiographerAppError) as missing_diff_ctx:
            self.book.diff_revisions(ch.id, from_version=1, to_version=99)
        self.assertEqual(missing_diff_ctx.exception.status_code, 404)

        # Restore Guardrail 3: 409 on expected_version mismatch, 404 on missing target version
        with self.assertRaises(BiographerAppError) as restore_conflict_ctx:
            self.book.restore_revision(
                ch.id, 1, ChapterRestoreRequest(expected_version=1, reason="stale")
            )
        self.assertEqual(restore_conflict_ctx.exception.status_code, 409)

        with self.assertRaises(BiographerAppError) as restore_missing_ctx:
            self.book.restore_revision(
                ch.id, 99, ChapterRestoreRequest(expected_version=2, reason="missing")
            )
        self.assertEqual(restore_missing_ctx.exception.status_code, 404)

        # Non-destructive restore v1 -> creates v3 (INV-1)
        v3_detail = self.book.restore_revision(
            ch.id, 1, ChapterRestoreRequest(expected_version=2, reason="Revert to v1")
        )
        self.assertEqual(v3_detail.chapter.current_version, 3)
        self.assertEqual(v3_detail.revision.content, v1_content)
        self.assertEqual(v3_detail.revision.parent_revision_id, v2_detail.revision.id)

        revs = self.book.list_revisions(ch.id)
        self.assertEqual([r.version for r in revs], [1, 2, 3])
        self.assertEqual(revs[0].content, v1_content)
        self.assertEqual(revs[1].content, v2_content)
        self.assertEqual(revs[2].content, v1_content)

        # Surviving pending annotation also remapped cleanly back onto v3!
        ann_v3 = {a.id: a for a in v3_detail.annotations}[ann_pending_shift.id]
        self.assertEqual(ann_v3.chapter_revision_id, v3_detail.revision.id)
        self.assertEqual(
            v3_detail.revision.content[ann_v3.start_offset : ann_v3.end_offset], q_barf
        )

    def test_cross_profile_isolation_inv2(self) -> None:
        prof_a = self.store.create_profile(ProfileCreate(display_name="Profile A"))
        prof_b = self.store.create_profile(ProfileCreate(display_name="Profile B"))

        s_b = _seed_session_and_turns(
            self.cfg.db_path,
            prof_b.id,
            1,
            [{"role": "user", "text": "Bachpan mein Bikaner mein rehte the"}],
        )
        _seed_session_and_turns(
            self.cfg.db_path,
            prof_a.id,
            1,
            [{"role": "user", "text": "Bachpan mein Jaipur mein rehte the"}],
        )
        audio_b = self._upload_webm(prof_b.id, b"profile-b-audio")

        # Cross-profile session_ids rejected 404
        with self.assertRaises(BiographerAppError) as sess_ctx:
            self.book.compile_book(prof_a.id, BookCompileRequest(session_ids=[s_b]))
        self.assertEqual(sess_ctx.exception.status_code, 404)

        comp_a = self.book.compile_book(prof_a.id, BookCompileRequest())
        comp_b = self.book.compile_book(prof_b.id, BookCompileRequest())
        ch_a = self.book.get_chapter_detail(comp_a.chapters[0].id)
        ch_b = self.book.get_chapter_detail(comp_b.chapters[0].id)

        # Cross-profile audio_id in create_annotation -> 404
        q_a = "Jaipur"
        idx_a = ch_a.revision.content.index(q_a)
        with self.assertRaises(BiographerAppError) as ann_audio_ctx:
            self.book.create_annotation(
                ch_a.chapter.id,
                AnnotationCreate(
                    chapter_revision_id=ch_a.revision.id,
                    start_offset=idx_a,
                    end_offset=idx_a + len(q_a),
                    selected_quote=q_a,
                    intent="expand",
                    note_text="",
                    audio_id=audio_b,
                ),
            )
        self.assertEqual(ann_audio_ctx.exception.status_code, 404)

        # Cross-profile audio_id in expand_chapter -> 404
        with self.assertRaises(BiographerAppError) as exp_audio_ctx:
            self.book.expand_chapter(
                ch_a.chapter.id,
                ChapterExpandRequest(expected_version=1, audio_id=audio_b),
            )
        self.assertEqual(exp_audio_ctx.exception.status_code, 404)

        # Cross-profile annotation_ids in expand_chapter -> 404
        q_b = "Bikaner"
        idx_b = ch_b.revision.content.index(q_b)
        ann_b = self.book.create_annotation(
            ch_b.chapter.id,
            AnnotationCreate(
                chapter_revision_id=ch_b.revision.id,
                start_offset=idx_b,
                end_offset=idx_b + len(q_b),
                selected_quote=q_b,
                intent="expand",
                note_text="Bikaner details",
            ),
        )
        with self.assertRaises(BiographerAppError) as exp_ann_ctx:
            self.book.expand_chapter(
                ch_a.chapter.id,
                ChapterExpandRequest(expected_version=1, annotation_ids=[ann_b.id]),
            )
        self.assertEqual(exp_ann_ctx.exception.status_code, 404)

    def test_concurrent_expand_chapter_enforces_409_via_begin_immediate(self) -> None:
        prof = self.store.create_profile(ProfileCreate(display_name="Race Tester"))
        _seed_session_and_turns(
            self.cfg.db_path,
            prof.id,
            1,
            [{"role": "user", "text": "Bachpan mein Lucknow mein school jaate the."}],
        )
        comp = self.book.compile_book(prof.id, BookCompileRequest())
        ch_id = comp.chapters[0].id

        barrier = threading.Barrier(4)

        def _worker(i: int) -> tuple[str, int]:
            barrier.wait(timeout=5.0)
            try:
                res = self.book.expand_chapter(
                    ch_id,
                    ChapterExpandRequest(
                        expected_version=1,
                        custom_instruction=f"Worker {i} detail",
                    ),
                )
                return ("ok", res.chapter.current_version)
            except BiographerAppError as exc:
                return ("err", exc.status_code)

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(_worker, range(4)))

        ok_outcomes = [o for o in outcomes if o[0] == "ok"]
        err_outcomes = [o for o in outcomes if o[0] == "err"]
        self.assertEqual(len(ok_outcomes), 1)
        self.assertEqual(ok_outcomes[0][1], 2)
        self.assertEqual(len(err_outcomes), 3)
        self.assertTrue(all(code == 409 for _, code in err_outcomes))

    def test_live_provider_multimodal_guardrail2_and_secret_isolation(self) -> None:
        prof = self.store.create_profile(ProfileCreate(display_name="LiveUser"))
        audio_id = self._upload_webm(prof.id, b"live-voice-note")
        _seed_session_and_turns(
            self.cfg.db_path,
            prof.id,
            1,
            [{"role": "user", "text": "Bachpan mein Delhi mein rehte the."}],
        )
        comp = self.book.compile_book(prof.id, BookCompileRequest())
        ch_id = comp.chapters[0].id

        # Explicit live provider with missing key must fail 401 (never silent local fallback, INV-8)
        with self.assertRaises(BiographerAppError) as no_key_ctx:
            self.book.expand_chapter(
                ch_id,
                ChapterExpandRequest(
                    expected_version=1,
                    provider="gemini",
                    custom_instruction="Expand in poetic Hinglish",
                ),
            )
        self.assertEqual(no_key_ctx.exception.status_code, 401)

        # Spy HttpTransport (ONLY allowed mock boundary) verifying Gemini v1beta + audio inlineData
        seen_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

        def _spy_transport(req: urllib.request.Request, timeout: float = 25.0):
            del timeout
            body_obj = json.loads(req.data.decode("utf-8"))
            seen_requests.append((req.full_url, dict(req.headers), body_obj))
            return _FakeHttpResponse(
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": "Shuruati dinon ki woh yaadein Delhi ki galiyon se judi hain.\n\nBachpan mein Delhi mein rehte the aur shaam ko park mein khelte the."
                                    }
                                ]
                            }
                        }
                    ]
                },
            )

        spy_client = LLMProviderClient(self.cfg, transport=_spy_transport)
        live_book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=spy_client,
            memory=self.memory,
        )

        # Ephemeral headers must work without writing API key to SQLite (INV-2, INV-3)
        ephemeral_secret = "AIzaTestEphemeralSecretKey123456"
        expanded = live_book.expand_chapter(
            ch_id,
            ChapterExpandRequest(
                expected_version=1,
                audio_id=audio_id,
                custom_instruction="Incorporate audio feedback warmly",
            ),
            ephemeral_provider="gemini",
            ephemeral_api_key=ephemeral_secret,
            ephemeral_model="gemini-2.5-flash",
        )
        self.assertEqual(expanded.chapter.current_version, 2)
        self.assertTrue(expanded.revision.engine_used.startswith("gemini:"))
        self.assertEqual(len(seen_requests), 1)
        url, hdrs, wire_body = seen_requests[0]
        self.assertNotIn("key=", url)
        hdrs_low = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(hdrs_low.get("x-goog-api-key"), ephemeral_secret)
        user_parts = wire_body["contents"][-1]["parts"]
        self.assertTrue(any("inlineData" in p for p in user_parts))

        # Verify ephemeral secret was NOT persisted into SQLite settings
        stored_after = self.store.get_settings_with_secret(prof.id)
        self.assertEqual(stored_after.provider, "local")
        self.assertIsNone(stored_after.api_key)

        # Containment guard (Guardrail 2): corrupted path traversal storage_relpath must fail 404
        evil_audio_id = str(uuid.uuid4())
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO audio_assets (
                        id, profile_id, storage_relpath, mime_type,
                        size_bytes, duration_ms, sha256, created_at
                    ) VALUES (?, ?, '../outside.webm', 'audio/webm', 10, NULL, 'abc', ?)
                    """,
                    (evil_audio_id, prof.id, _utc_now()),
                )
        with self.assertRaises(BiographerAppError) as escape_ctx:
            live_book.expand_chapter(
                ch_id,
                ChapterExpandRequest(expected_version=2, audio_id=evil_audio_id),
            )
        self.assertEqual(escape_ctx.exception.status_code, 404)

    def test_live_uvicorn_http_routes_export_and_restart_persistence(self) -> None:
        with _running_server(self.cfg) as base_url:
            st, prof, _ = _http_json(
                f"{base_url}/profiles",
                method="POST",
                payload={"display_name": "Sunita", "preferred_language": "auto"},
            )
            self.assertEqual(st, 201)
            prof_id = prof["id"]

            _seed_session_and_turns(
                self.cfg.db_path,
                prof_id,
                1,
                [
                    {
                        "role": "user",
                        "text": "🏡 Bachpan mein Lucknow mein Nani ke saath 1995 mein Diwali manate the.",
                        "affect_tag": "nostalgia_warm",
                    }
                ],
            )

            # Compile via HTTP
            st, compiled, _ = _http_json(
                f"{base_url}/profiles/{prof_id}/book/compile",
                method="POST",
                payload={},
            )
            self.assertEqual(st, 200)
            self.assertEqual(compiled["timeline_count"], 1)
            ch_id = compiled["chapters"][0]["id"]

            # Search via HTTP (cross-script + punctuation)
            st, search_res, _ = _http_json(
                f"{base_url}/profiles/{prof_id}/search?q="
                + urllib.parse.quote("नानी")
            )
            self.assertEqual(st, 200)
            self.assertEqual(len(search_res["hits"]), 1)

            st, bad_q_res, _ = _http_json(
                f"{base_url}/profiles/{prof_id}/search?q="
                + urllib.parse.quote("?:-C++")
            )
            self.assertEqual(st, 200)
            self.assertIsInstance(bad_q_res["hits"], list)

            # Detail + create annotation + PATCH annotation + expand + diff + restore
            st, detail, _ = _http_json(f"{base_url}/chapters/{ch_id}")
            self.assertEqual(st, 200)
            content = detail["revision"]["content"]
            rev_id = detail["revision"]["id"]
            q_str = "1995"
            s_idx = content.index(q_str)

            st, ann, _ = _http_json(
                f"{base_url}/chapters/{ch_id}/annotations",
                method="POST",
                payload={
                    "chapter_revision_id": rev_id,
                    "start_offset": s_idx,
                    "end_offset": s_idx + len(q_str),
                    "selected_quote": q_str,
                    "prefix_context": content[max(0, s_idx - 10) : s_idx],
                    "suffix_context": content[s_idx + len(q_str) : s_idx + len(q_str) + 10],
                    "intent": "correct_fact",
                    "note_text": "1997",
                },
            )
            self.assertEqual(st, 201)

            st, patched_ann, _ = _http_json(
                f"{base_url}/annotations/{ann['id']}",
                method="PATCH",
                payload={"note_text": "1996"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(patched_ann["note_text"], "1996")

            st, exp_out, _ = _http_json(
                f"{base_url}/chapters/{ch_id}/expand",
                method="POST",
                payload={"expected_version": 1},
            )
            self.assertEqual(st, 200)
            self.assertEqual(exp_out["chapter"]["current_version"], 2)
            self.assertIn("1996", exp_out["revision"]["content"])

            st, tl_out, _ = _http_json(f"{base_url}/profiles/{prof_id}/timeline")
            self.assertEqual(st, 200)
            self.assertEqual(tl_out["entries"][0]["year_start"], 1996)

            st, diff_out, _ = _http_json(
                f"{base_url}/chapters/{ch_id}/revisions/diff?from_version=1&to_version=2"
            )
            self.assertEqual(st, 200)
            self.assertGreater(diff_out["added_lines"], 0)

            st, rest_out, _ = _http_json(
                f"{base_url}/chapters/{ch_id}/revisions/1/restore",
                method="POST",
                payload={"expected_version": 2, "reason": "Keep original"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(rest_out["chapter"]["current_version"], 3)

            # UTF-8 Markdown & JSON Export
            st, md_exp, _ = _http_json(
                f"{base_url}/profiles/{prof_id}/book/export?format=markdown"
            )
            self.assertEqual(st, 200)
            self.assertIn("🏡", md_exp["content"])
            self.assertIn("Chronological Timeline", md_exp["content"])

            st, json_exp, _ = _http_json(
                f"{base_url}/profiles/{prof_id}/book/export?format=json"
            )
            self.assertEqual(st, 200)
            parsed_export = json.loads(json_exp["content"])
            self.assertEqual(parsed_export["profile"]["id"], prof_id)
            self.assertEqual(len(parsed_export["chapters"]), 1)

        # Reboot a fresh Uvicorn server instance against the same DB and verify persistence
        with _running_server(self.cfg) as base_url_restarted:
            st, chs_after, _ = _http_json(f"{base_url_restarted}/profiles/{prof_id}/chapters")
            self.assertEqual(st, 200)
            self.assertEqual(chs_after[0]["current_version"], 3)

            st, revs_after, _ = _http_json(f"{base_url_restarted}/chapters/{ch_id}/revisions")
            self.assertEqual(st, 200)
            self.assertEqual([r["version"] for r in revs_after], [1, 2, 3])

    def test_english_book_compilation_intro_provenance_and_expansion(self) -> None:
        from app.services.book import _CHAPTER_TEMPLATES

        prof = self.store.create_profile(
            ProfileCreate(display_name="Arthur", preferred_language="english")
        )
        audio_id = self._upload_webm(prof.id, b"english-audio")

        _seed_session_and_turns(
            self.cfg.db_path,
            prof.id,
            1,
            [
                {
                    "role": "user",
                    "text": "My childhood home in Shimla had a quiet apple orchard",
                    "script_mode": "english",
                    "affect_tag": "nostalgia_warm",
                },
                {
                    "role": "user",
                    "text": "In 1988 I won a scholarship at school",
                    "script_mode": "english",
                    "affect_tag": "pride_milestone",
                },
            ],
            language_mode="english",
        )

        # Compile in English -> uses title_english & exact NFC intro_english
        compiled = self.book.compile_book(
            prof.id, BookCompileRequest(language_mode="english")
        )
        self.assertGreaterEqual(len(compiled.chapters), 1)
        bachpan_ch = next(c for c in compiled.chapters if c.era == "bachpan")
        self.assertEqual(bachpan_ch.title, _CHAPTER_TEMPLATES["bachpan"]["title_english"])

        detail = self.book.get_chapter_detail(bachpan_ch.id)
        paras = [p for p in detail.revision.content.split("\n\n") if p.strip()]
        expected_intro = unicodedata.normalize(
            "NFC", _CHAPTER_TEMPLATES["bachpan"]["intro_english"]
        ).strip()
        self.assertEqual(paras[0], expected_intro)

        # Provenance matches intro + story paragraphs cleanly
        prov = self.book.transcript_logs.get_chapter_provenance(bachpan_ch.id)
        self.assertEqual(len(prov.paragraphs), len(paras))
        self.assertEqual(prov.paragraphs[0].sources, [])
        self.assertTrue(prov.paragraphs[1].sources)

        # Expand locally in English -> produces English prose + full provenance
        quote = "quiet apple orchard"
        q_start = detail.revision.content.index(quote)
        ann = self.book.create_annotation(
            bachpan_ch.id,
            AnnotationCreate(
                chapter_revision_id=detail.revision.id,
                start_offset=q_start,
                end_offset=q_start + len(quote),
                selected_quote=quote,
                prefix_context=detail.revision.content[max(0, q_start - 12) : q_start],
                suffix_context=detail.revision.content[
                    q_start + len(quote) : q_start + len(quote) + 12
                ],
                intent="expand",
                note_text="My grandmother planted those trees in 1965",
            ),
        )
        expanded = self.book.expand_chapter(
            bachpan_ch.id,
            ChapterExpandRequest(
                expected_version=1,
                annotation_ids=[ann.id],
                custom_instruction="Include the autumn harvest evenings",
                audio_id=audio_id,
                language_mode="english",
            ),
        )
        self.assertEqual(expanded.chapter.current_version, 2)
        self.assertIn("Expanding on the memory of 'quiet apple orchard'", expanded.revision.content)
        self.assertIn("New detail added to the chapter:", expanded.revision.content)
        self.assertIn("Additional voice feedback", expanded.revision.content)

        exp_prov = self.book.transcript_logs.get_chapter_provenance(
            bachpan_ch.id, version=2
        )
        exp_paras = [p for p in expanded.revision.content.split("\n\n") if p.strip()]
        self.assertEqual(len(exp_prov.paragraphs), len(exp_paras))
        for p_idx in range(1, len(exp_paras)):
            self.assertTrue(
                exp_prov.paragraphs[p_idx].sources,
                msg=f"Paragraph {p_idx} missing provenance: {exp_paras[p_idx]!r}",
            )

        # Recompile in Hinglish switches title & intro cleanly without crashing
        recompiled_hg = self.book.compile_book(
            prof.id, BookCompileRequest(language_mode="hinglish")
        )
        hg_ch = next(c for c in recompiled_hg.chapters if c.era == "bachpan")
        self.assertEqual(hg_ch.title, _CHAPTER_TEMPLATES["bachpan"]["title_hinglish"])

        # Era whose title_hinglish == title_english ("youth") still updates intro on language switch
        prof2 = self.store.create_profile(
            ProfileCreate(display_name="Vikram", preferred_language="hinglish")
        )
        _seed_session_and_turns(
            self.cfg.db_path,
            prof2.id,
            1,
            [
                {
                    "role": "user",
                    "text": "College hostel days in Pune were full of quiet friendships",
                    "script_mode": "english",
                    "affect_tag": "nostalgia_warm",
                }
            ],
            language_mode="hinglish",
        )
        c_hg = self.book.compile_book(prof2.id, BookCompileRequest(language_mode="hinglish"))
        youth_hg = next(c for c in c_hg.chapters if c.era == "youth")
        self.assertEqual(
            self.book.get_chapter_detail(youth_hg.id).revision.content.split("\n\n")[0],
            unicodedata.normalize("NFC", _CHAPTER_TEMPLATES["youth"]["intro_hinglish"]).strip(),
        )
        c_en = self.book.compile_book(prof2.id, BookCompileRequest(language_mode="english"))
        youth_en = next(c for c in c_en.chapters if c.era == "youth")
        self.assertEqual(
            self.book.get_chapter_detail(youth_en.id).revision.content.split("\n\n")[0],
            unicodedata.normalize("NFC", _CHAPTER_TEMPLATES["youth"]["intro_english"]).strip(),
        )


if __name__ == "__main__":
    unittest.main()
