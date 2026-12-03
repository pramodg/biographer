"""Real SQLite + Audio + Language + Memory + live Uvicorn HTTP tests for M5-biographer."""

from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import unittest
import urllib.error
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
from app.db.schema import begin_immediate, get_connection
from app.main import create_app
from app.services.llm_providers import LLMProviderClient

_VALID_WEBM = b"\x1a\x45\xdf\xa3" + b"\x9f\x42\x86\x81\x01" + b"\x00" * 48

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


@dataclass
class _FakeHttpResponse:
    status: int
    payload: bytes

    def read(self) -> bytes:
        return self.payload


class _SpyTransport:
    """Spy strictly at the HttpTransport boundary for live provider routing tests."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[urllib.request.Request, float]] = []

    @contextmanager
    def __call__(self, req: urllib.request.Request, timeout: float = 25.0):
        self.calls.append((req, timeout))
        if not self._responses:
            raise AssertionError("Unexpected extra HTTP transport call.")
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        yield nxt


def _json_resp(data: dict[str, Any], status: int = 200) -> _FakeHttpResponse:
    return _FakeHttpResponse(status=status, payload=json.dumps(data).encode("utf-8"))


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
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None), raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, (json.loads(raw) if raw else None), raw


def _upload_webm(base_url: str, profile_id: str, data: bytes = _VALID_WEBM) -> dict[str, Any]:
    boundary = f"----M5TestBoundary{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="profile_id"\r\n\r\n'
        f"{profile_id}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="clip.webm"\r\n'
        f"Content-Type: audio/webm;codecs=opus\r\n\r\n"
    ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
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
def _running_server(cfg: AppConfig, spy_transport: _SpyTransport | None = None):
    app = create_app(cfg)
    uvi_cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    srv = uvicorn.Server(uvi_cfg)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.02)
    if spy_transport is not None:
        llm = LLMProviderClient(config=cfg, transport=spy_transport)
        app.state.container.llm_client = llm
        app.state.container.biographer.llm_client = llm
    port = srv.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/api/v1"
    finally:
        srv.should_exit = True
        thread.join(timeout=5.0)


def _seed_chapter_and_annotation(
    db_path: Path,
    profile_id: str,
    *,
    chapter_title: str = "Lucknow Ki Garmiyan",
    era: str = "bachpan",
    content: str = "Bachpan mein Nani ke ghar aam khate the.",
    selected_quote: str = "Nani ke ghar aam khate the",
    note_text: str = "Nani ke aangan ke ped ka naam bhi likhein",
    audio_id: str | None = None,
) -> tuple[str, str]:
    chapter_id = str(uuid.uuid4())
    rev_id = str(uuid.uuid4())
    ann_id = str(uuid.uuid4())
    now = _utc_now()
    start_off = content.index(selected_quote)
    end_off = start_off + len(selected_quote)
    with closing(get_connection(db_path)) as conn:
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO chapters (
                    id, profile_id, slug, title, era, current_version,
                    current_revision_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (chapter_id, profile_id, f"slug-{chapter_id[:8]}", chapter_title, era, rev_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO chapter_revisions (
                    id, chapter_id, profile_id, version, parent_revision_id,
                    content, change_summary, engine_used, created_at
                ) VALUES (?, ?, ?, 1, NULL, ?, 'Initial', 'local', ?)
                """,
                (rev_id, chapter_id, profile_id, content, now),
            )
            conn.execute(
                """
                INSERT INTO annotations (
                    id, chapter_id, chapter_revision_id, profile_id,
                    start_offset, end_offset, selected_quote, prefix_context,
                    suffix_context, intent, note_text, audio_id, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', 'add_detail', ?, ?, 'pending', ?, ?)
                """,
                (
                    ann_id,
                    chapter_id,
                    rev_id,
                    profile_id,
                    start_off,
                    end_off,
                    selected_quote,
                    note_text,
                    audio_id,
                    now,
                    now,
                ),
            )
    return chapter_id, ann_id


class TestM5Biographer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.cfg = AppConfig(db_path=self.root / "bio.db", media_dir=self.root / "media")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _assert_respectful_aap(self, text: str) -> None:
        self.assertIsNone(
            _INFORMAL_REGISTER_RE.search(text),
            msg=f"Informal pronoun leaked in reply: {text!r}",
        )
        lowered = text.casefold()
        self.assertTrue(
            ("aap" in lowered) or ("आप" in text),
            msg=f"Expected respectful 'aap' register in reply: {text!r}",
        )

    def test_ac1_script_switching_unseen_domains_non_repetition_and_aap_register(self) -> None:
        with _running_server(self.cfg) as base:
            st, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Meera", "preferred_language": "auto"},
            )
            self.assertEqual(st, 201)
            pid = prof["id"]

            st, sess, _ = _http_json(
                f"{base}/profiles/{pid}/sessions",
                method="POST",
                payload={"language_mode": "auto"},
            )
            self.assertEqual(st, 201)
            sid = sess["id"]
            self.assertEqual(sess["session_number"], 1)
            self._assert_respectful_aap(sess["opening_hook"])

            turns_input = [
                ("Bachpan mein Lucknow mein Nani ke ghar aam khate the", "hinglish", "nostalgia_warm"),
                ("हाँ, मुझे अपनी नानी की बहुत याद आती है", "hindi", "nostalgia_warm"),
                ("मेरी Nani लखनऊ में रहती थीं aur unka aangan bahut bada tha", "mixed", "nostalgia_warm"),
                ("1995 mein Pune mein pehli factory job mili, subah 6 baje bus pakadni padti thi aur bahut sangharsh tha", "hinglish", "struggle_conflict"),
                ("Pehli naukri aur graduation par maa papa ko bahut garv hua", "hinglish", "pride_milestone"),
                ("Yes, 1998 in Delhi", "hinglish", "neutral_detail"),
            ]
            assistant_replies: list[str] = [sess["opening_hook"]]

            for idx, (text, exp_script, exp_affect) in enumerate(turns_input):
                st, res, _ = _http_json(
                    f"{base}/sessions/{sid}/turns",
                    method="POST",
                    payload={"user_text": text},
                )
                self.assertEqual(st, 201)
                ut = res["user_turn"]
                at = res["assistant_turn"]
                self.assertEqual(ut["script_mode"], exp_script)
                self.assertEqual(ut["affect_tag"], exp_affect)
                self.assertEqual(ut["turn_index"], 2 * idx + 1)
                self.assertEqual(at["turn_index"], 2 * idx + 2)
                self.assertEqual(at["engine_used"], "local")
                self.assertEqual(at["provider"], "local")
                self._assert_respectful_aap(at["text"])
                self.assertNotIn(at["text"], assistant_replies)
                assistant_replies.append(at["text"])

                if exp_script == "hindi":
                    self.assertRegex(at["text"], r"[\u0900-\u097F]")
                if idx == 3:
                    # Unseen career/struggle anchors must be grounded in user details
                    self.assertTrue("1995" in at["text"] or "Pune" in at["text"])
                if idx == 5:
                    self.assertTrue("1998" in at["text"] and "Delhi" in at["text"])

            st, detail, _ = _http_json(f"{base}/sessions/{sid}")
            self.assertEqual(st, 200)
            self.assertEqual(len(detail["turns"]), 1 + 2 * len(turns_input))
            self.assertEqual([t["turn_index"] for t in detail["turns"]], list(range(len(detail["turns"]))))

    def test_ac1_grief_loss_tenderness_and_zero_celebratory_words(self) -> None:
        with _running_server(self.cfg) as base:
            _, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Rohan", "preferred_language": "auto"},
            )
            _, sess, _ = _http_json(
                f"{base}/profiles/{prof['id']}/sessions",
                method="POST",
                payload={},
            )
            sid = sess["id"]

            for grief_text in (
                "Nani guzar gayi, hospital mein bahut dard tha",
                "नानी के गुज़र जाने पर अस्पताल में बहुत दर्द और दुख था",
            ):
                st, res, _ = _http_json(
                    f"{base}/sessions/{sid}/turns",
                    method="POST",
                    payload={"user_text": grief_text},
                )
                self.assertEqual(st, 201)
                self.assertEqual(res["user_turn"]["affect_tag"], "grief_loss")
                reply = res["assistant_turn"]["text"]
                self._assert_respectful_aap(reply)
                self.assertIsNone(
                    _CELEBRATORY_WORDS_RE.search(reply),
                    msg=f"Celebratory word/punctuation leaked on grief turn: {reply!r}",
                )
                for sug in res["adaptive_suggestions"]:
                    self.assertIsNone(
                        _CELEBRATORY_WORDS_RE.search(sug),
                        msg=f"Celebratory word leaked in grief suggestion: {sug!r}",
                    )
                self.assertLess(res["assistant_turn"]["tts_hints"]["rate"], 0.9)
                self.assertLess(res["assistant_turn"]["tts_hints"]["pitch"], 1.0)

    def test_ac5_hesitant_skip_defers_lead_pivots_and_rotates_sessions_1_to_3(self) -> None:
        with _running_server(self.cfg) as base:
            _, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Kavita", "preferred_language": "hinglish"},
            )
            pid = prof["id"]

            # Session 1 introduces two distinct threads: Nani-Lucknow and Jaipur-College
            _, s1, _ = _http_json(f"{base}/profiles/{pid}/sessions", method="POST", payload={})
            st, _, _ = _http_json(
                f"{base}/sessions/{s1['id']}/turns",
                method="POST",
                payload={"user_text": "Bachpan mein Lucknow mein Nani ke ghar aam khate the"},
            )
            self.assertEqual(st, 201)
            st, _, _ = _http_json(
                f"{base}/sessions/{s1['id']}/turns",
                method="POST",
                payload={"user_text": "College mein Jaipur hostel ke dost bahut yaad aate hain"},
            )
            self.assertEqual(st, 201)

            # Session 2 should target lead thread T1 and set last_prompted_session_id ONLY on lead T1
            st, s2, _ = _http_json(f"{base}/profiles/{pid}/sessions", method="POST", payload={})
            self.assertEqual(st, 201)
            self.assertEqual(s2["session_number"], 2)
            self.assertNotEqual(s2["opening_hook"], s1["opening_hook"])

            with closing(get_connection(self.cfg.db_path)) as conn:
                s2_row = conn.execute(
                    "SELECT target_thread_ids_json FROM sessions WHERE id = ?",
                    (s2["id"],),
                ).fetchone()
                target_ids = json.loads(s2_row["target_thread_ids_json"])
                self.assertGreaterEqual(len(target_ids), 2)
                lead_id = target_ids[0]
                second_id = target_ids[1]
                lead_row = conn.execute(
                    "SELECT label, last_prompted_session_id FROM memory_items WHERE id = ?",
                    (lead_id,),
                ).fetchone()
                second_row = conn.execute(
                    "SELECT label, last_prompted_session_id FROM memory_items WHERE id = ?",
                    (second_id,),
                ).fetchone()
                self.assertEqual(lead_row["last_prompted_session_id"], s2["id"])
                self.assertIsNone(second_row["last_prompted_session_id"])
                lead_label = lead_row["label"]
                second_label = second_row["label"]

            # User skips current topic in Session 2 -> defers lead thread & pivots to unrelated thread
            st, skip_res, _ = _http_json(
                f"{base}/sessions/{s2['id']}/turns",
                method="POST",
                payload={"user_text": "Is baare mein baat nahi karni"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(skip_res["user_turn"]["affect_tag"], "hesitant_skip")
            pivot_reply = skip_res["assistant_turn"]["text"]
            self._assert_respectful_aap(pivot_reply)
            self.assertIn(second_label, pivot_reply)
            for token in re.findall(r"[A-Za-z]+", lead_label):
                self.assertNotIn(token.casefold(), pivot_reply.casefold())

            # Session 3 rotates cleanly to second_label and excludes deferred lead_label
            st, s3, _ = _http_json(f"{base}/profiles/{pid}/sessions", method="POST", payload={})
            self.assertEqual(st, 201)
            self.assertEqual(s3["session_number"], 3)
            self.assertNotEqual(s3["opening_hook"], s1["opening_hook"])
            self.assertNotEqual(s3["opening_hook"], s2["opening_hook"])
            self.assertNotEqual(s3["session_goal"], s2["session_goal"])
            self.assertIn(second_label, s3["opening_hook"])
            for token in re.findall(r"[A-Za-z]+", lead_label):
                self.assertNotIn(token.casefold(), s3["opening_hook"].casefold())

    def test_inv8_local_audio_only_never_fabricates_transcript(self) -> None:
        with _running_server(self.cfg) as base:
            _, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Asha", "preferred_language": "auto"},
            )
            pid = prof["id"]
            asset = _upload_webm(base, pid)

            _, sess, _ = _http_json(
                f"{base}/profiles/{pid}/sessions",
                method="POST",
                payload={"language_mode": "hinglish"},
            )
            st, res, _ = _http_json(
                f"{base}/sessions/{sess['id']}/turns",
                method="POST",
                payload={"user_text": "", "audio_id": asset["id"]},
            )
            self.assertEqual(st, 201)
            self.assertEqual(res["user_turn"]["text"], "")
            self.assertEqual(res["user_turn"]["transcript_status"], "none")
            self.assertEqual(res["user_turn"]["audio_id"], asset["id"])
            self.assertEqual(res["assistant_turn"]["engine_used"], "local")
            self.assertEqual(res["assistant_turn"]["provider"], "local")
            self.assertEqual(res["extracted_memories"], [])
            self._assert_respectful_aap(res["assistant_turn"]["text"])

            # Second audio-only turn in Hindi mode responds honestly in Devanagari & doesn't repeat identically
            st, res_hi, _ = _http_json(
                f"{base}/sessions/{sess['id']}/turns",
                method="POST",
                payload={"user_text": "   ", "audio_id": asset["id"], "language_mode": "hindi"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(res_hi["user_turn"]["text"], "")
            self.assertEqual(res_hi["user_turn"]["transcript_status"], "none")
            self.assertRegex(res_hi["assistant_turn"]["text"], r"[\u0900-\u097F]")
            self.assertNotEqual(res_hi["assistant_turn"]["text"], res["assistant_turn"]["text"])

    def test_inv2_cross_profile_audio_and_focus_chapter_annotation_guards(self) -> None:
        with _running_server(self.cfg) as base:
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

            audio_a = _upload_webm(base, pid_a)
            _, sess_b, _ = _http_json(
                f"{base}/profiles/{pid_b}/sessions",
                method="POST",
                payload={},
            )

            # Profile B cannot attach Profile A's audio_id -> 404 AUDIO_NOT_FOUND
            st, err_audio, _ = _http_json(
                f"{base}/sessions/{sess_b['id']}/turns",
                method="POST",
                payload={"user_text": "Hijack attempt", "audio_id": audio_a["id"]},
            )
            self.assertEqual(st, 404)
            self.assertEqual(err_audio["error"]["code"], "AUDIO_NOT_FOUND")
            _, det_b, _ = _http_json(f"{base}/sessions/{sess_b['id']}")
            self.assertEqual(len(det_b["turns"]), 1)  # Only turn_index=0 greeting exists

            # Seed chapter & annotations on Profile A
            chap_a, ann_a = _seed_chapter_and_annotation(self.cfg.db_path, pid_a)
            chap_a2, ann_audio_only = _seed_chapter_and_annotation(
                self.cfg.db_path,
                pid_a,
                chapter_title="Purana Aangan",
                note_text="",
                audio_id=audio_a["id"],
            )

            # Profile B cannot launch focus session on Profile A's chapter or annotation -> 404
            st, err_chap, _ = _http_json(
                f"{base}/profiles/{pid_b}/sessions",
                method="POST",
                payload={"focus_chapter_id": chap_a},
            )
            self.assertEqual(st, 404)
            self.assertEqual(err_chap["error"]["code"], "CHAPTER_NOT_FOUND")

            st, err_ann, _ = _http_json(
                f"{base}/profiles/{pid_b}/sessions",
                method="POST",
                payload={"focus_annotation_id": ann_a},
            )
            self.assertEqual(st, 404)
            self.assertEqual(err_ann["error"]["code"], "ANNOTATION_NOT_FOUND")

            # Mismatched chapter + annotation within same profile -> 422
            st, err_mis, _ = _http_json(
                f"{base}/profiles/{pid_a}/sessions",
                method="POST",
                payload={"focus_chapter_id": chap_a, "focus_annotation_id": ann_audio_only},
            )
            self.assertEqual(st, 422)
            self.assertEqual(err_mis["error"]["code"], "ANNOTATION_CHAPTER_MISMATCH")

            # Profile A launches focus session with chapter + text annotation -> incorporates both
            st, focus_s, _ = _http_json(
                f"{base}/profiles/{pid_a}/sessions",
                method="POST",
                payload={"focus_chapter_id": chap_a, "focus_annotation_id": ann_a},
            )
            self.assertEqual(st, 201)
            self.assertIn("Lucknow Ki Garmiyan", focus_s["opening_hook"])
            self.assertIn("Nani ke ghar aam khate the", focus_s["opening_hook"])
            self.assertIn("Nani ke aangan ke ped", focus_s["opening_hook"])

            # Profile A launches focus session on audio-only annotation -> honest voice note framing
            st, focus_audio_s, _ = _http_json(
                f"{base}/profiles/{pid_a}/sessions",
                method="POST",
                payload={"focus_annotation_id": ann_audio_only},
            )
            self.assertEqual(st, 201)
            self.assertIn("Purana Aangan", focus_audio_s["opening_hook"])
            self.assertIn("voice note", focus_audio_s["opening_hook"].lower())

    def test_ac6_inv2_inv3_inv8_live_providers_ephemeral_byok_and_no_silent_fallback(self) -> None:
        openai_ephemeral_key = "sk-ephemeral-OpenAITest998877"
        gemini_stored_key = "AIzaSyStoredGeminiSecret112233"

        spy = _SpyTransport(
            [
                # 1. OpenAI audio-only turn: Whisper transcription + chat completion
                _json_resp({"text": "Bachpan mein chai aur pakode khate the", "language": "hi"}),
                _json_resp(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "Chai aur pakodon ki woh shaam bahut pyaari rahi hogi — aapke saath kaun rehta tha?"
                                }
                            }
                        ]
                    }
                ),
                # 2. Gemini stored BYOK text turn
                _json_resp(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": "Dada ji ke saath shaam ki woh baat-cheet kitni khaas rahi hogi, unki kaun-si baat aaj bhi yaad hai?"
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ),
                # 3. Gemini audio-only turn: transcribe_audio + generate_reply
                _json_resp(
                    {
                        "candidates": [
                            {"content": {"parts": [{"text": "गंगा किनारे सुबह की सैर बहुत शांत थी"}]}}
                        ]
                    }
                ),
                _json_resp(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": "गंगा किनारे सुबह की सैर की शांति आज भी महसूस होती होगी — उस समय कौन साथ रहता था?"
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ),
                # 4. Gemini upstream error containing secret -> must scrub secret, return 502, and NOT write partial user turn
                urllib.error.URLError(f"Network reset calling {gemini_stored_key}"),
                # 5. Gemini audio-only unexpected non-URLError exception in transcribe_audio -> must scrub secret & return 502
                RuntimeError(f"Unexpected audio transport crash {gemini_stored_key}"),
            ]
        )

        with _running_server(self.cfg, spy_transport=spy) as base:
            _, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Vikram", "preferred_language": "hinglish"},
            )
            pid = prof["id"]
            asset = _upload_webm(base, pid)
            _, sess, _ = _http_json(f"{base}/profiles/{pid}/sessions", method="POST", payload={})
            sid = sess["id"]

            # 1. Ephemeral headers with OpenAI audio-only turn -> must NOT persist key to settings
            st, oa_res, raw_oa = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "", "audio_id": asset["id"]},
                headers={
                    "X-LLM-Provider": "openai",
                    "X-LLM-Api-Key": openai_ephemeral_key,
                    "X-LLM-Model": "gpt-4o-mini",
                },
            )
            self.assertEqual(st, 201)
            self.assertNotIn(openai_ephemeral_key, raw_oa)
            self.assertEqual(oa_res["user_turn"]["text"], "Bachpan mein chai aur pakode khate the")
            self.assertEqual(oa_res["user_turn"]["transcript_status"], "transcribed")
            self.assertEqual(oa_res["assistant_turn"]["engine_used"], "live_llm")
            self.assertEqual(oa_res["assistant_turn"]["provider"], "openai")
            self.assertEqual(oa_res["assistant_turn"]["model"], "gpt-4o-mini")
            self.assertGreaterEqual(len(oa_res["extracted_memories"]), 1)

            # Verify ephemeral header was NEVER persisted to SQLite settings (INV-2)
            st, settings_after, _ = _http_json(f"{base}/profiles/{pid}/settings")
            self.assertEqual(st, 200)
            self.assertEqual(settings_after["provider"], "local")
            self.assertFalse(settings_after["configured"])
            self.assertIsNone(settings_after["key_hint"])

            # 2. Explicit live provider without key -> 401 LLM_AUTH_ERROR, NEVER silent local fallback (INV-8)
            st, no_key_err, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "Hello"},
                headers={"X-LLM-Provider": "gemini"},
            )
            self.assertEqual(st, 401)
            self.assertEqual(no_key_err["error"]["code"], "LLM_AUTH_ERROR")

            # 3. Configure profile-scoped stored Gemini settings + allowlisted base_url
            st, saved_cfg, raw_cfg = _http_json(
                f"{base}/profiles/{pid}/settings",
                method="PUT",
                payload={
                    "provider": "gemini",
                    "model": "gemini-2.5-flash",
                    "api_key": gemini_stored_key,
                    "base_url": "https://generativelanguage.googleapis.com/v1beta",
                },
            )
            self.assertEqual(st, 200)
            self.assertNotIn(gemini_stored_key, raw_cfg)
            self.assertEqual(saved_cfg["key_hint"], "****2233")

            st, gem_res, raw_gem = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "Dada ji ke saath shaam ko sair par jaate the"},
            )
            self.assertEqual(st, 201)
            self.assertNotIn(gemini_stored_key, raw_gem)
            self.assertEqual(gem_res["assistant_turn"]["engine_used"], "live_llm")
            self.assertEqual(gem_res["assistant_turn"]["provider"], "gemini")
            # Verify header-only x-goog-api-key and zero ?key=
            gem_req = spy.calls[2][0]
            self.assertEqual(gem_req.get_header("X-goog-api-key"), gemini_stored_key)
            self.assertNotIn("?key=", gem_req.full_url)

            # 3b. Gemini audio-only turn with stored BYOK + base_url -> transcribes + replies cleanly
            st, gem_aud_res, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "", "audio_id": asset["id"]},
            )
            self.assertEqual(st, 201)
            self.assertEqual(
                gem_aud_res["user_turn"]["text"],
                "गंगा किनारे सुबह की सैर बहुत शांत थी",
            )
            self.assertEqual(gem_aud_res["user_turn"]["transcript_status"], "transcribed")
            self.assertEqual(gem_aud_res["assistant_turn"]["provider"], "gemini")

            # 4. Anthropic audio-only via ephemeral override -> 422 UNSUPPORTED_AUDIO_PROVIDER
            st, anth_err, _ = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "", "audio_id": asset["id"]},
                headers={
                    "X-LLM-Provider": "anthropic",
                    "X-LLM-Api-Key": "sk-ant-api03-TestKey123456",
                },
            )
            self.assertEqual(st, 422)
            self.assertEqual(anth_err["error"]["code"], "UNSUPPORTED_AUDIO_PROVIDER")

            # 5. Upstream 502 error scrubs secret and persists zero partial turns
            _, before_det, _ = _http_json(f"{base}/sessions/{sid}")
            turn_count_before = len(before_det["turns"])

            st, up_err, raw_up = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "Yeh turn fail hoga"},
            )
            self.assertEqual(st, 502)
            self.assertEqual(up_err["error"]["code"], "LLM_UPSTREAM_ERROR")
            self.assertNotIn(gemini_stored_key, raw_up)

            # 6. Audio-only transcribe_audio unexpected exception scrubs secret & returns 502
            st, tx_err, raw_tx = _http_json(
                f"{base}/sessions/{sid}/turns",
                method="POST",
                payload={"user_text": "", "audio_id": asset["id"]},
            )
            self.assertEqual(st, 502)
            self.assertEqual(tx_err["error"]["code"], "LLM_UPSTREAM_ERROR")
            self.assertNotIn(gemini_stored_key, raw_tx)
            self.assertIn("[REDACTED]", raw_tx)

            _, after_det, _ = _http_json(f"{base}/sessions/{sid}")
            self.assertEqual(len(after_det["turns"]), turn_count_before)

    def test_404_routes_and_persistence_across_server_restart(self) -> None:
        with _running_server(self.cfg) as base:
            st, err_list, _ = _http_json(f"{base}/profiles/missing-id/sessions")
            self.assertEqual(st, 404)
            self.assertEqual(err_list["error"]["code"], "PROFILE_NOT_FOUND")

            st, err_sess, _ = _http_json(f"{base}/sessions/missing-session")
            self.assertEqual(st, 404)
            self.assertEqual(err_sess["error"]["code"], "SESSION_NOT_FOUND")

            _, prof, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Suman", "preferred_language": "hindi"},
            )
            pid = prof["id"]
            st, sess, _ = _http_json(
                f"{base}/profiles/{pid}/sessions",
                method="POST",
                payload={"language_mode": "hindi"},
            )
            self.assertEqual(st, 201)
            self.assertRegex(sess["opening_hook"], r"[\u0900-\u097F]")

            st, turn_res, _ = _http_json(
                f"{base}/sessions/{sess['id']}/turns",
                method="POST",
                payload={"user_text": "बचपन में दिल्ली के स्कूल में बहुत मज़ा आता था"},
            )
            self.assertEqual(st, 201)
            saved_sid = sess["id"]
            saved_reply = turn_res["assistant_turn"]["text"]

        # Boot brand new server instance pointing at the exact same SQLite DB
        with _running_server(self.cfg) as base2:
            st, sessions_list, _ = _http_json(f"{base2}/profiles/{pid}/sessions")
            self.assertEqual(st, 200)
            self.assertEqual(len(sessions_list["sessions"]), 1)
            self.assertEqual(sessions_list["sessions"][0]["id"], saved_sid)

            st, det, _ = _http_json(f"{base2}/sessions/{saved_sid}")
            self.assertEqual(st, 200)
            self.assertEqual(len(det["turns"]), 3)
            self.assertEqual(det["turns"][2]["text"], saved_reply)

    def test_regression_grief_grammar_hinglish_s2_override_stale_year_and_concurrency(self) -> None:
        with _running_server(self.cfg) as base:
            # 1. Grief possessive grammar across all 3 rotations for Hindi ("भाई की") & Hinglish ("Dadi ki")
            _, p_grief, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "GriefCheck", "preferred_language": "auto"},
            )
            _, s_hi, _ = _http_json(
                f"{base}/profiles/{p_grief['id']}/sessions",
                method="POST",
                payload={"language_mode": "hindi"},
            )
            grief_hi_replies: list[str] = []
            for _ in range(3):
                st, r, _ = _http_json(
                    f"{base}/sessions/{s_hi['id']}/turns",
                    method="POST",
                    payload={"user_text": "भाई गुज़र गए, अस्पताल में बहुत दर्द था"},
                )
                self.assertEqual(st, 201)
                self.assertEqual(r["user_turn"]["affect_tag"], "grief_loss")
                txt = r["assistant_turn"]["text"]
                self.assertNotIn("भाई कमी", txt)
                grief_hi_replies.append(txt)
            self.assertTrue(any("भाई की कमी" in r for r in grief_hi_replies))

            _, s_hg, _ = _http_json(
                f"{base}/profiles/{p_grief['id']}/sessions",
                method="POST",
                payload={"language_mode": "hinglish"},
            )
            grief_hg_replies: list[str] = []
            for _ in range(3):
                st, r, _ = _http_json(
                    f"{base}/sessions/{s_hg['id']}/turns",
                    method="POST",
                    payload={"user_text": "Dadi guzar gayi, hospital mein bahut dard tha"},
                )
                self.assertEqual(st, 201)
                self.assertEqual(r["user_turn"]["affect_tag"], "grief_loss")
                txt = r["assistant_turn"]["text"]
                self.assertNotIn("Dadi kami", txt)
                grief_hg_replies.append(txt)
            self.assertTrue(any("Dadi ki kami" in r for r in grief_hg_replies))

            # 2. Session 2+ language_mode="hinglish" override on Hindi profile with prior Hindi memories
            _, p_hi, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "HindiUser", "preferred_language": "hindi"},
            )
            _, s1_hi, _ = _http_json(
                f"{base}/profiles/{p_hi['id']}/sessions",
                method="POST",
                payload={"language_mode": "hindi"},
            )
            st, _, _ = _http_json(
                f"{base}/sessions/{s1_hi['id']}/turns",
                method="POST",
                payload={"user_text": "हाँ, मुझे अपनी नानी की बहुत याद आती है, लखनऊ में आम खाते थे"},
            )
            self.assertEqual(st, 201)

            st, s2_hg, _ = _http_json(
                f"{base}/profiles/{p_hi['id']}/sessions",
                method="POST",
                payload={"language_mode": "hinglish"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(s2_hg["language_mode"], "hinglish")
            self.assertNotRegex(s2_hg["opening_hook"], r"[\u0900-\u097F]")
            self.assertNotRegex(s2_hg["session_goal"], r"[\u0900-\u097F]")
            self._assert_respectful_aap(s2_hg["opening_hook"])
            _, s2_det, _ = _http_json(f"{base}/sessions/{s2_hg['id']}")
            self.assertEqual(s2_det["turns"][0]["script_mode"], "hinglish")

            # 3. Stale year cross-contamination: 1984 from "makaan" must NOT leak into later "ghar" turn
            _, p_yr, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "YearCheck", "preferred_language": "hinglish"},
            )
            _, s_yr, _ = _http_json(
                f"{base}/profiles/{p_yr['id']}/sessions",
                method="POST",
                payload={"language_mode": "hinglish"},
            )
            st, r1, _ = _http_json(
                f"{base}/sessions/{s_yr['id']}/turns",
                method="POST",
                payload={"user_text": "1984 mein humne naya makaan banwaya tha"},
            )
            self.assertEqual(st, 201)
            self.assertIn("1984", r1["assistant_turn"]["text"])

            st, r2, _ = _http_json(
                f"{base}/sessions/{s_yr['id']}/turns",
                method="POST",
                payload={"user_text": "Chacha ghar aaye aur chai pi"},
            )
            self.assertEqual(st, 201)
            self.assertNotIn("1984", r2["assistant_turn"]["text"])

            # 4. 6-thread concurrency on submit_turn -> INV-7 BEGIN IMMEDIATE serialization, zero 500s
            _, p_conc, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Concurrency", "preferred_language": "hinglish"},
            )
            _, s_conc, _ = _http_json(
                f"{base}/profiles/{p_conc['id']}/sessions",
                method="POST",
                payload={},
            )

            def _submit(i: int) -> int:
                code, _, _ = _http_json(
                    f"{base}/sessions/{s_conc['id']}/turns",
                    method="POST",
                    payload={"user_text": f"Pune mein 199{i} mein dost ke saath chai pi"},
                )
                return code

            with ThreadPoolExecutor(max_workers=6) as pool:
                statuses = list(pool.map(_submit, range(6)))

            self.assertTrue(all(c == 201 for c in statuses), msg=f"Unexpected statuses: {statuses}")
            _, conc_det, _ = _http_json(f"{base}/sessions/{s_conc['id']}")
            indices = [t["turn_index"] for t in conc_det["turns"]]
            self.assertEqual(indices, list(range(1 + 2 * 6)))

    def test_req2_req3_descending_sessions_english_overrides_and_adaptive_switching(self) -> None:
        hinglish_fn_words_re = re.compile(
            r"\b(?:aap|aapka|aapki|aapke|hai|hain|mein|aur|ke|ki|ka|ko|se|yaad|yaadein|kissa|baat|ghar|shukriya|dhanyawad|namaste)\b",
            re.IGNORECASE,
        )
        warm_en_re = re.compile(
            r"\b(?:memory|memories|story|share|sharing|gentle|thank|warm|warmth|precious|welcome)\b",
            re.IGNORECASE,
        )
        pacing_en_re = re.compile(
            r"(?:take your time|no rush|whenever you|at your own pace|another topic|different memory|move on|leave that|skip that|comfortable)",
            re.IGNORECASE,
        )

        with _running_server(self.cfg) as base:
            # 1. Default profile preferred_language is "hinglish" & list_sessions returns strictly DESC [4,3,2,1]
            st, prof_hg, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Kamala"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(prof_hg["preferred_language"], "hinglish")
            pid_hg = prof_hg["id"]

            created_nums: list[int] = []
            session_ids: list[str] = []
            for _ in range(4):
                st, s_obj, _ = _http_json(
                    f"{base}/profiles/{pid_hg}/sessions",
                    method="POST",
                    payload={},
                )
                self.assertEqual(st, 201)
                created_nums.append(s_obj["session_number"])
                session_ids.append(s_obj["id"])
            self.assertEqual(created_nums, [1, 2, 3, 4])

            st, listed, _ = _http_json(f"{base}/profiles/{pid_hg}/sessions")
            self.assertEqual(st, 200)
            self.assertEqual([s["session_number"] for s in listed["sessions"]], [4, 3, 2, 1])

            # 2. Default "hinglish" session adapts mid-session to English (with homographs), Hindi, Hinglish, and preserves "Yes, 1998 in Delhi"
            sid_adapt = session_ids[-1]
            # (a) English with Indian proper nouns & homographs ("main", "Lucknow")
            st, r_en, _ = _http_json(
                f"{base}/sessions/{sid_adapt}/turns",
                method="POST",
                payload={"user_text": "The main gate of our Lucknow home where my grandmother lived"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(r_en["user_turn"]["script_mode"], "english")
            self.assertEqual(r_en["assistant_turn"]["script_mode"], "english")
            self.assertEqual(r_en["assistant_turn"]["tts_hints"]["lang"], "en-US")
            en_reply = r_en["assistant_turn"]["text"]
            self.assertNotRegex(en_reply, r"[\u0900-\u097F]")
            self.assertIsNone(hinglish_fn_words_re.search(en_reply), msg=f"Hinglish token leaked in English reply: {en_reply!r}")
            latin_chars = sum(1 for c in en_reply if "a" <= c.lower() <= "z")
            alpha_chars = sum(1 for c in en_reply if c.isalpha())
            self.assertGreaterEqual(latin_chars / max(1, alpha_chars), 0.85)

            # (b) Devanagari Hindi turn in same hinglish session
            st, r_hi, _ = _http_json(
                f"{base}/sessions/{sid_adapt}/turns",
                method="POST",
                payload={"user_text": "हाँ, मुझे अपनी नानी की बहुत याद आती है"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(r_hi["user_turn"]["script_mode"], "hindi")
            self.assertEqual(r_hi["assistant_turn"]["script_mode"], "hindi")
            self.assertEqual(r_hi["assistant_turn"]["tts_hints"]["lang"], "hi-IN")
            self.assertRegex(r_hi["assistant_turn"]["text"], r"[\u0900-\u097F]")

            # (c) Hinglish turn in same session
            st, r_hg, _ = _http_json(
                f"{base}/sessions/{sid_adapt}/turns",
                method="POST",
                payload={"user_text": "Bachpan mein Lucknow mein Nani ke ghar aam khate the"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(r_hg["user_turn"]["script_mode"], "hinglish")
            self.assertEqual(r_hg["assistant_turn"]["script_mode"], "hinglish")
            self.assertEqual(r_hg["assistant_turn"]["tts_hints"]["lang"], "en-IN")

            # (d) Short ambiguous turn preserves hinglish fallback
            st, r_amb, _ = _http_json(
                f"{base}/sessions/{sid_adapt}/turns",
                method="POST",
                payload={"user_text": "Yes, 1998 in Delhi"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(r_amb["user_turn"]["script_mode"], "hinglish")
            self.assertTrue("1998" in r_amb["assistant_turn"]["text"] and "Delhi" in r_amb["assistant_turn"]["text"])

            # 3. English profile + explicit English session override on Hindi profile (cold start + Session 2+)
            st, prof_en, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Eleanor", "preferred_language": "english"},
            )
            self.assertEqual(st, 201)
            pid_en = prof_en["id"]
            st, sess_en, _ = _http_json(
                f"{base}/profiles/{pid_en}/sessions",
                method="POST",
                payload={"language_mode": "english"},
            )
            self.assertEqual(st, 201)
            self.assertNotRegex(sess_en["opening_hook"], r"[\u0900-\u097F]")
            self.assertIsNone(hinglish_fn_words_re.search(sess_en["opening_hook"]))

            # English audio-only turn
            asset_en = _upload_webm(base, pid_en)
            st, r_aud_en, _ = _http_json(
                f"{base}/sessions/{sess_en['id']}/turns",
                method="POST",
                payload={"user_text": "", "audio_id": asset_en["id"]},
            )
            self.assertEqual(st, 201)
            self.assertEqual(r_aud_en["user_turn"]["text"], "")
            self.assertIsNone(hinglish_fn_words_re.search(r_aud_en["assistant_turn"]["text"]))

            # Seed two memories so skip-pivot can rotate cleanly
            _http_json(
                f"{base}/sessions/{sess_en['id']}/turns",
                method="POST",
                payload={"user_text": "My childhood home in Shimla had a quiet garden"},
            )
            _http_json(
                f"{base}/sessions/{sess_en['id']}/turns",
                method="POST",
                payload={"user_text": "In college in Mumbai my friends and I drank tea after lectures"},
            )

            # English hesitant_skip includes warm word + pacing phrase and pivots cleanly
            st, r_skip_en, _ = _http_json(
                f"{base}/sessions/{sess_en['id']}/turns",
                method="POST",
                payload={"user_text": "I prefer not to talk about Shimla right now, please move on"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(r_skip_en["user_turn"]["affect_tag"], "hesitant_skip")
            skip_txt = r_skip_en["assistant_turn"]["text"]
            self.assertIsNotNone(warm_en_re.search(skip_txt), msg=f"Missing warm token in English skip reply: {skip_txt!r}")
            self.assertIsNotNone(pacing_en_re.search(skip_txt), msg=f"Missing pacing phrase in English skip reply: {skip_txt!r}")
            self.assertNotIn("shimla", skip_txt.casefold())

            # English grief_loss has ZERO '!' and ZERO celebratory words across all 3 rotations + pause/resume
            for _ in range(3):
                st, r_grief_en, _ = _http_json(
                    f"{base}/sessions/{sess_en['id']}/turns",
                    method="POST",
                    payload={"user_text": "My grandfather passed away in 1990 and the loss was heartbreaking"},
                )
                self.assertEqual(st, 201)
                self.assertEqual(r_grief_en["user_turn"]["affect_tag"], "grief_loss")
                grief_txt = r_grief_en["assistant_turn"]["text"]
                self.assertIsNone(_CELEBRATORY_WORDS_RE.search(grief_txt), msg=f"Celebratory/! leaked in English grief reply: {grief_txt!r}")
                self.assertLess(r_grief_en["assistant_turn"]["tts_hints"]["rate"], 0.9)
                self.assertLess(r_grief_en["assistant_turn"]["tts_hints"]["pitch"], 1.0)
                self.assertIsNone(hinglish_fn_words_re.search(grief_txt))

            st, paused_en, _ = _http_json(
                f"{base}/sessions/{sess_en['id']}/pause",
                method="POST",
                payload={"profile_id": pid_en, "draft_user_text": "I want to add more later"},
            )
            self.assertEqual(st, 200)
            self.assertIsNone(hinglish_fn_words_re.search(paused_en["pause_summary"]))
            st, resumed_en, _ = _http_json(
                f"{base}/sessions/{sess_en['id']}/resume",
                method="POST",
                payload={"profile_id": pid_en},
            )
            self.assertEqual(st, 200)
            self.assertNotIn("!", resumed_en["resume_prompt"])
            self.assertIsNone(hinglish_fn_words_re.search(resumed_en["resume_prompt"]))

            # 4. Hindi profile with Devanagari memory overridden to language_mode="english" on Session 2
            st, prof_hi, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Savitri", "preferred_language": "hindi"},
            )
            self.assertEqual(st, 201)
            st, s1_hi, _ = _http_json(
                f"{base}/profiles/{prof_hi['id']}/sessions",
                method="POST",
                payload={"language_mode": "hindi"},
            )
            self.assertEqual(st, 201)
            _http_json(
                f"{base}/sessions/{s1_hi['id']}/turns",
                method="POST",
                payload={"user_text": "मेरी नानी लखनऊ में रहती थीं और आम के पेड़ के नीचे कहानियाँ सुनाती थीं"},
            )
            st, s2_en_override, _ = _http_json(
                f"{base}/profiles/{prof_hi['id']}/sessions",
                method="POST",
                payload={"language_mode": "english"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(s2_en_override["language_mode"], "english")
            self.assertNotRegex(s2_en_override["opening_hook"], r"[\u0900-\u097F]")
            self.assertNotRegex(s2_en_override["session_goal"], r"[\u0900-\u097F]")
            self.assertIsNone(hinglish_fn_words_re.search(s2_en_override["opening_hook"]))

            # 5. Focus chapter framing in English + zero KeyError across all 4 LanguageMode values
            chap_en, ann_en = _seed_chapter_and_annotation(
                self.cfg.db_path,
                pid_en,
                chapter_title="Childhood & Early Roots",
                content="Memories of home in Shimla.",
                selected_quote="home in Shimla",
                note_text="Add details about the apple orchard",
            )
            st, focus_en, _ = _http_json(
                f"{base}/profiles/{pid_en}/sessions",
                method="POST",
                payload={
                    "language_mode": "english",
                    "focus_chapter_id": chap_en,
                    "focus_annotation_id": ann_en,
                },
            )
            self.assertEqual(st, 201)
            self.assertIn("Childhood & Early Roots", focus_en["opening_hook"])
            self.assertIsNone(hinglish_fn_words_re.search(focus_en["opening_hook"]))

            for mode in ("hinglish", "hindi", "english", "auto"):
                st, s_mode, _ = _http_json(
                    f"{base}/profiles/{pid_en}/sessions",
                    method="POST",
                    payload={"language_mode": mode},
                )
                self.assertEqual(st, 201)
                st, t_mode, _ = _http_json(
                    f"{base}/sessions/{s_mode['id']}/turns",
                    method="POST",
                    payload={"user_text": "In 1995 we visited Jaipur together"},
                )
                self.assertEqual(st, 201)
                self.assertTrue(t_mode["assistant_turn"]["text"])

    def test_cross_language_session_overrides_with_embedded_memories(self) -> None:
        from app.services.quality_eval import _eval_script_adaptation

        with _running_server(self.cfg) as base:
            # 1. Hinglish profile with Devanagari memory ('नानी') -> Hindi Session 2 override
            st, prof_hg, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "KavitaOverride", "preferred_language": "hinglish"},
            )
            self.assertEqual(st, 201)
            st, s1_hg, _ = _http_json(
                f"{base}/profiles/{prof_hg['id']}/sessions",
                method="POST",
                payload={"language_mode": "hinglish"},
            )
            self.assertEqual(st, 201)
            st, _ = _http_json(
                f"{base}/sessions/{s1_hg['id']}/turns",
                method="POST",
                payload={"user_text": "मेरी नानी बहुत प्यार से कहानियाँ सुनाती थीं"},
            )[:2]
            self.assertEqual(st, 201)

            st, s2_hi_override, _ = _http_json(
                f"{base}/profiles/{prof_hg['id']}/sessions",
                method="POST",
                payload={"language_mode": "hindi"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(s2_hi_override["language_mode"], "hindi")
            self.assertRegex(s2_hi_override["opening_hook"], r"[\u0900-\u097F]")
            self.assertRegex(s2_hi_override["session_goal"], r"[\u0900-\u097F]")
            self.assertNotIn("Aapki kahani", s2_hi_override["opening_hook"])
            self.assertNotIn("Session ", s2_hi_override["session_goal"])

            # 2. English profile with Hinglish memory ('Nani — Lucknow' / 'aam') -> Hinglish Session 2 override
            st, prof_en, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "ArthurOverride", "preferred_language": "english"},
            )
            self.assertEqual(st, 201)
            st, s1_en, _ = _http_json(
                f"{base}/profiles/{prof_en['id']}/sessions",
                method="POST",
                payload={"language_mode": "english"},
            )
            self.assertEqual(st, 201)
            st, _, _ = _http_json(
                f"{base}/sessions/{s1_en['id']}/turns",
                method="POST",
                payload={"user_text": "Bachpan mein Lucknow mein Nani ke ghar aam khate the"},
            )
            self.assertEqual(st, 201)

            st, s2_hg_override, _ = _http_json(
                f"{base}/profiles/{prof_en['id']}/sessions",
                method="POST",
                payload={"language_mode": "hinglish"},
            )
            self.assertEqual(st, 201)
            self.assertEqual(s2_hg_override["language_mode"], "hinglish")
            self.assertNotRegex(s2_hg_override["opening_hook"], r"[\u0900-\u097F]")
            self.assertNotIn("Let us begin Session", s2_hg_override["opening_hook"])
            self.assertNotIn("Following new threads", s2_hg_override["session_goal"])
            self._assert_respectful_aap(s2_hg_override["opening_hook"])

        with closing(get_connection(self.cfg.db_path)) as conn:
            score, details = _eval_script_adaptation(conn)
        self.assertEqual(score, 1.0, msg=f"Script adaptation mismatch: {details}")


if __name__ == "__main__":
    unittest.main()

