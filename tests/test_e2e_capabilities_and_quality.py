"""Full unmocked E2E capabilities, mock-seeder, quality-eval, and Chrome provenance tests (M11-e2e-tests)."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.request
import uuid
import wave
from contextlib import closing
from pathlib import Path
from typing import Any

import uvicorn
from playwright.sync_api import sync_playwright

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.main import create_app
from app.services.mock_seed import (
    DEMO_PERSONA_SPECS,
    main as mock_seed_main,
    reset_demo_personas,
    seed_demo_personas,
)
from app.services.quality_eval import evaluate_quality, main as quality_eval_main

# Mandatory Chrome 158 headless launch flags (TL Hardening Directive)
_CHROME_158_ARGS: list[str] = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-gpu-sandbox",
    "--disable-features=Vulkan",
    "--use-fake-ui-for-media-stream",
    "--use-fake-device-for-media-stream",
]

_EXPECTED_METRIC_KEYS: tuple[str, ...] = (
    "empathy_and_affect_score",
    "hinglish_hindi_adaptation_score",
    "memory_continuity_score",
    "anti_repetition_and_deferral_score",
    "barge_in_interruption_score",
    "book_compilation_and_search_score",
    "transcript_logging_completeness_score",
    "provenance_traceability_score",
    "elder_ux_compliance_score",
    "safety_redaction_and_isolation_score",
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_wav_bytes(duration_ms: int = 440, sample_rate: int = 16000) -> bytes:
    num_samples = int(sample_rate * duration_ms / 1000)
    frames = bytearray()
    for i in range(num_samples):
        sample = 3200 if (i // 24) % 2 == 0 else -3200
        frames.extend(int(sample).to_bytes(2, byteorder="little", signed=True))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _http_request(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    data = (
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if payload is not None
        else None
    )
    headers = {"Content-Type": "application/json; charset=utf-8"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp.read(), hdrs
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return err.code, err.read(), hdrs


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    status, raw, _hdrs = _http_request(url, method=method, payload=payload)
    text = raw.decode("utf-8", errors="replace")
    return status, (json.loads(text) if text else None)


def _upload_wav_http(
    base_api_url: str,
    profile_id: str,
    wav_bytes: bytes,
    *,
    filename: str = "user_story.wav",
    duration_ms: int = 440,
) -> dict[str, Any]:
    boundary = f"----BiographerE2EBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in (("profile_id", profile_id), ("duration_ms", str(duration_ms))):
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + wav_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        f"{base_api_url}/audio",
        data=body,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


class _LiveUvicornServer:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.app = create_app(config)
        self.srv = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning")
        )
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.base_url = ""

    def __enter__(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + 12.0
        while not self.srv.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Uvicorn server failed to start within 12s.")
            time.sleep(0.02)
        port = self.srv.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self.base_url

    def __exit__(self, *_exc: object) -> None:
        self.srv.should_exit = True
        self.thread.join(timeout=6.0)


class TestE2ECapabilitiesAndQuality(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="biographer_m11_e2e_")
        self.root = Path(self._tmpdir.name)
        self.db_path = self.root / "biographer_e2e.db"
        self.media_dir = self.root / "media"
        self.transcript_dir = self.root / "transcripts"
        self.config = AppConfig(
            db_path=self.db_path,
            media_dir=self.media_dir,
            transcript_dir=self.transcript_dir,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _seed_user_my_story_via_http(self, config: AppConfig) -> dict[str, Any]:
        """Pre-seed a real non-demo 'My Story' profile with session, WAV, FTS5, provenance, and JSONL."""
        with _LiveUvicornServer(config) as base_url:
            api = f"{base_url}/api/v1"
            st, profile = _http_json(
                f"{api}/profiles",
                method="POST",
                payload={
                    "display_name": "My Story",
                    "preferred_language": "hinglish",
                    "bio_note": "Personal non-demo storyteller profile.",
                },
            )
            self.assertEqual(st, 201)
            pid = profile["id"]

            wav_asset = _upload_wav_http(
                api, pid, _make_wav_bytes(440), filename="my_story_clip.wav"
            )
            st, sess = _http_json(
                f"{api}/profiles/{pid}/sessions",
                method="POST",
                payload={"language_mode": "hinglish", "title": "My Story Childhood"},
            )
            self.assertEqual(st, 201)

            st, _turn = _http_json(
                f"{api}/sessions/{sess['id']}/turns",
                method="POST",
                payload={
                    "user_text": (
                        "Mera bachpan 1962 mein Dehradun ke purane ghar aur amrood ke "
                        "bagiche mein beeta, jahan Dadi kahaniyan sunati thin."
                    ),
                    "audio_id": wav_asset["id"],
                    "transcript_status": "user_edited",
                },
            )
            self.assertEqual(st, 201)

            st, compiled = _http_json(
                f"{api}/profiles/{pid}/book/compile",
                method="POST",
                payload={},
            )
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(compiled["chapters"]), 1)

            with closing(get_connection(config.db_path)) as conn:
                rel_row = conn.execute(
                    "SELECT storage_relpath FROM audio_assets WHERE id = ?",
                    (wav_asset["id"],),
                ).fetchone()
                self.assertIsNotNone(rel_row)
                audio_relpath = str(rel_row["storage_relpath"])

            return {
                "profile_id": pid,
                "session_id": sess["id"],
                "audio_id": wav_asset["id"],
                "audio_relpath": audio_relpath,
                "chapter_id": compiled["chapters"][0]["id"],
            }

    @staticmethod
    def _attach_browser_observers(page):
        console_errors: list[str] = []
        page_errors: list[str] = []
        server_5xx: list[str] = []

        page.on(
            "console",
            lambda m: console_errors.append(m.text) if m.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "response",
            lambda r: server_5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None,
        )
        return console_errors, page_errors, server_5xx

    def test_mock_seed_lifecycle_idempotency_and_reset_cascade(self) -> None:
        """REQ-7, DP-4, AC-5: 3-persona loopback seeding, idempotency, and clean --reset-demo cascade preserving 'My Story'."""
        my_story = self._seed_user_my_story_via_http(self.config)
        my_story_pid = my_story["profile_id"]
        my_story_wav = (self.media_dir / my_story["audio_relpath"]).resolve()
        my_story_jsonl_dir = (self.transcript_dir / my_story_pid).resolve()
        self.assertTrue(my_story_wav.is_file())
        self.assertTrue(my_story_jsonl_dir.is_dir())

        # 1. Seed all 3 demo personas via real loopback Uvicorn REST + wsproto WS
        seed_res = seed_demo_personas(self.config)
        self.assertEqual(seed_res["status"], "seeded")
        self.assertFalse(seed_res["skipped"])
        self.assertEqual(seed_res["seeded_count"], 3)
        self.assertEqual(len(seed_res["profiles"]), 3)

        demo_pids = {p["id"] for p in seed_res["profiles"]}
        self.assertEqual(len(demo_pids), 3)
        self.assertNotIn(my_story_pid, demo_pids)

        with closing(get_connection(self.db_path)) as conn:
            all_profiles = conn.execute(
                "SELECT id, display_name, preferred_language, bio_note FROM profiles"
            ).fetchall()
            self.assertEqual(len(all_profiles), 4)

            for spec in DEMO_PERSONA_SPECS:
                slug = spec["slug"]
                match = next(
                    (
                        r
                        for r in all_profiles
                        if f"[demo-persona:{slug}]" in (r["bio_note"] or "")
                    ),
                    None,
                )
                self.assertIsNotNone(match, f"Missing seeded persona {slug}")
                pid = match["id"]
                self.assertEqual(match["display_name"], spec["display_name"])
                self.assertEqual(match["preferred_language"], spec["preferred_language"])

                sess_cnt = conn.execute(
                    "SELECT COUNT(*) FROM sessions WHERE profile_id = ?", (pid,)
                ).fetchone()[0]
                expected_sess = 4 if slug == "kamala-sharma" else 3
                self.assertEqual(sess_cnt, expected_sess)

                log_cnt = conn.execute(
                    "SELECT COUNT(*) FROM transcript_logs WHERE profile_id = ?", (pid,)
                ).fetchone()[0]
                self.assertGreater(log_cnt, 0)

                prov_cnt = conn.execute(
                    "SELECT COUNT(*) FROM provenance_links WHERE profile_id = ?", (pid,)
                ).fetchone()[0]
                self.assertGreater(prov_cnt, 0)

                mem_cnt = conn.execute(
                    "SELECT COUNT(*) FROM memory_items WHERE profile_id = ?", (pid,)
                ).fetchone()[0]
                self.assertGreater(mem_cnt, 0)

                chap_cnt = conn.execute(
                    "SELECT COUNT(*) FROM chapters WHERE profile_id = ?", (pid,)
                ).fetchone()[0]
                self.assertGreater(chap_cnt, 0)

                # Verify live WS & audio artifacts on disk
                p_tdir = self.transcript_dir / pid
                self.assertTrue(p_tdir.is_dir())
                self.assertGreater(len(list((p_tdir / "sessions").glob("*.jsonl"))), 0)
                self.assertTrue((p_tdir / "book_events.jsonl").is_file())

            # Verify Kamala's barge-in WS log + INV-4 empty audio-only transcript
            kamala_id = next(p["id"] for p in seed_res["profiles"] if p["slug"] == "kamala-sharma")
            barge_in_cnt = conn.execute(
                "SELECT COUNT(*) FROM transcript_logs WHERE profile_id = ? AND event_type = 'ws.assistant_interrupted'",
                (kamala_id,),
            ).fetchone()[0]
            self.assertGreaterEqual(barge_in_cnt, 1)

            inv4_rows = conn.execute(
                """
                SELECT t.text, tl.raw_text, tl.audio_id
                FROM turns t
                JOIN transcript_logs tl ON tl.turn_id = t.id AND tl.speaker = 'user'
                WHERE t.profile_id = ? AND t.transcript_status = 'none' AND t.audio_id IS NOT NULL
                """,
                (kamala_id,),
            ).fetchall()
            self.assertGreaterEqual(len(inv4_rows), 1)
            for row in inv4_rows:
                self.assertEqual(row["text"], "")
                self.assertEqual(row["raw_text"], "")
                self.assertIsNotNone(row["audio_id"])

            demo_audio_paths = [
                (self.media_dir / r["storage_relpath"]).resolve()
                for r in conn.execute(
                    f"SELECT storage_relpath FROM audio_assets WHERE profile_id IN ({','.join('?' for _ in demo_pids)})",
                    tuple(demo_pids),
                ).fetchall()
            ]
            self.assertGreaterEqual(len(demo_audio_paths), 4)
            for ap in demo_audio_paths:
                self.assertTrue(ap.is_file(), f"Missing seeded WAV {ap}")

            demo_entry_ids = [
                r["id"]
                for r in conn.execute(
                    f"SELECT id FROM story_entries WHERE profile_id IN ({','.join('?' for _ in demo_pids)})",
                    tuple(demo_pids),
                ).fetchall()
            ]
            self.assertGreater(len(demo_entry_ids), 0)

            pre_logs_total = conn.execute("SELECT COUNT(*) FROM transcript_logs").fetchone()[0]
            pre_turns_total = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]

        # 2. Idempotent re-run must skip and never duplicate demo profiles or rows
        second_res = seed_demo_personas(self.config)
        self.assertEqual(second_res["status"], "skipped")
        self.assertTrue(second_res["skipped"])
        self.assertEqual(second_res["seeded_count"], 0)
        with closing(get_connection(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0], 4)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM transcript_logs").fetchone()[0],
                pre_logs_total,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0],
                pre_turns_total,
            )

        # 3. Reset cascade via CLI (--reset-only) removes all demo DB/FTS5/provenance/WAV/JSONL while preserving 'My Story'
        rc_reset = mock_seed_main(
            [
                "--db-path",
                str(self.db_path),
                "--media-dir",
                str(self.media_dir),
                "--transcript-dir",
                str(self.transcript_dir),
                "--reset-only",
            ]
        )
        self.assertEqual(rc_reset, 0)

        for ap in demo_audio_paths:
            self.assertFalse(ap.exists(), f"Demo WAV leaked after reset: {ap}")
        for dpid in demo_pids:
            self.assertFalse((self.transcript_dir / dpid).exists(), f"Demo JSONL dir leaked: {dpid}")

        # 'My Story' files remain intact
        self.assertTrue(my_story_wav.is_file())
        self.assertTrue(my_story_jsonl_dir.is_dir())

        with closing(get_connection(self.db_path)) as conn:
            remaining_profiles = conn.execute("SELECT id, display_name FROM profiles").fetchall()
            self.assertEqual(len(remaining_profiles), 1)
            self.assertEqual(remaining_profiles[0]["id"], my_story_pid)
            self.assertEqual(remaining_profiles[0]["display_name"], "My Story")

            for table in (
                "sessions",
                "turns",
                "memory_items",
                "story_entries",
                "chapters",
                "chapter_revisions",
                "annotations",
                "audio_assets",
                "settings",
                "transcript_logs",
                "provenance_links",
            ):
                orphan_cnt = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE profile_id != ?",
                    (my_story_pid,),
                ).fetchone()[0]
                self.assertEqual(orphan_cnt, 0, f"Orphan rows left in {table} after reset")

            # Zero demo rows in FTS5 virtual table (by profile_id or entry_id)
            fts_demo_pid_cnt = conn.execute(
                f"SELECT COUNT(*) FROM story_fts WHERE profile_id IN ({','.join('?' for _ in demo_pids)})",
                tuple(demo_pids),
            ).fetchone()[0]
            self.assertEqual(fts_demo_pid_cnt, 0)
            fts_demo_entry_cnt = conn.execute(
                f"SELECT COUNT(*) FROM story_fts WHERE entry_id IN ({','.join('?' for _ in demo_entry_ids)})",
                tuple(demo_entry_ids),
            ).fetchone()[0]
            self.assertEqual(fts_demo_entry_cnt, 0)

            # 'My Story' FTS5 search & provenance remain intact
            my_fts = conn.execute(
                "SELECT COUNT(*) FROM story_fts WHERE profile_id = ? AND story_fts MATCH 'Dehradun'",
                (my_story_pid,),
            ).fetchone()[0]
            self.assertGreaterEqual(my_fts, 1)
            my_prov = conn.execute(
                "SELECT COUNT(*) FROM provenance_links WHERE profile_id = ?",
                (my_story_pid,),
            ).fetchone()[0]
            self.assertGreaterEqual(my_prov, 1)

        # 4. --reset-demo CLI cleanly re-seeds all 3 personas without touching 'My Story'
        rc_reseed = mock_seed_main(
            [
                "--db-path",
                str(self.db_path),
                "--media-dir",
                str(self.media_dir),
                "--transcript-dir",
                str(self.transcript_dir),
                "--reset-demo",
            ]
        )
        self.assertEqual(rc_reseed, 0)
        with closing(get_connection(self.db_path)) as conn:
            names = {r["display_name"] for r in conn.execute("SELECT display_name FROM profiles").fetchall()}
            self.assertEqual(
                names,
                {"My Story", "Kamala Sharma", "रामेश्वर प्रसाद मिश्र", "Harpreet Kaur"},
            )

        # Explicitly exercise reset_demo_personas again directly
        reset_summary = reset_demo_personas(self.config)
        self.assertEqual(reset_summary["deleted_count"], 3)
        self.assertGreater(reset_summary["deleted_audio_files"], 0)
        self.assertEqual(reset_summary["deleted_transcript_dirs"], 3)

    def test_quality_eval_full_metrics_readonly_invariance_and_non_tautology(self) -> None:
        """REQ-8, DP-5, AC-5: 10-metric evaluation (with & without Chrome), CLI reports, RO DB SHA-256 invariance, and defect detection."""
        seed_res = seed_demo_personas(self.config)
        self.assertEqual(seed_res["status"], "seeded")

        db_sha_before = _sha256_file(self.db_path)

        # 1. Non-browser evaluation: elder_ux_compliance_score MUST be None; 9 other metrics MUST be 1.0
        no_browser_report = evaluate_quality(self.config, run_browser_audit=False)
        self.assertFalse(no_browser_report["run_browser_audit"])
        self.assertEqual(no_browser_report["profile_count"], 3)
        self.assertEqual(set(no_browser_report["metrics"].keys()), set(_EXPECTED_METRIC_KEYS))
        self.assertIsNone(no_browser_report["metrics"]["elder_ux_compliance_score"])
        for key in _EXPECTED_METRIC_KEYS:
            if key == "elder_ux_compliance_score":
                continue
            self.assertEqual(
                no_browser_report["metrics"][key],
                1.0,
                f"Metric {key} failed on clean seeded DB: {no_browser_report['details'].get(key)}",
            )
        self.assertEqual(no_browser_report["overall_score"], 1.0)
        self.assertEqual(_sha256_file(self.db_path), db_sha_before)

        # 2. Full 10-metric CLI evaluation with --run-browser-audit + report files
        report_dir = self.root / "reports"
        rc = quality_eval_main(
            [
                "--db-path",
                str(self.db_path),
                "--media-dir",
                str(self.media_dir),
                "--transcript-dir",
                str(self.transcript_dir),
                "--run-browser-audit",
                "--output-dir",
                str(report_dir),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(_sha256_file(self.db_path), db_sha_before)

        json_report_path = report_dir / "quality_report.json"
        md_report_path = report_dir / "quality_report.md"
        self.assertTrue(json_report_path.is_file())
        self.assertTrue(md_report_path.is_file())

        parsed_json = json.loads(json_report_path.read_text(encoding="utf-8"))
        self.assertTrue(parsed_json["run_browser_audit"])
        self.assertEqual(parsed_json["profile_count"], 3)
        self.assertEqual(parsed_json["overall_score"], 1.0)
        for key in _EXPECTED_METRIC_KEYS:
            self.assertEqual(
                parsed_json["metrics"][key],
                1.0,
                f"Full metric {key} != 1.0: {parsed_json['details'].get(key)}",
            )

        md_text = md_report_path.read_text(encoding="utf-8")
        for key in _EXPECTED_METRIC_KEYS:
            self.assertIn(key, md_text)
        for spec in DEMO_PERSONA_SPECS:
            self.assertIn(spec["display_name"], md_text)

        # 3. Defect-detection sensitivity (anti-tautology) on an isolated copy
        defect_root = self.root / "defect_copy"
        defect_root.mkdir(parents=True, exist_ok=True)
        defect_db = defect_root / "defect.db"
        defect_media = defect_root / "media"
        defect_transcripts = defect_root / "transcripts"
        shutil.copy2(self.db_path, defect_db)
        shutil.copytree(self.media_dir, defect_media)
        shutil.copytree(self.transcript_dir, defect_transcripts)
        defect_cfg = AppConfig(
            db_path=defect_db,
            media_dir=defect_media,
            transcript_dir=defect_transcripts,
        )

        with closing(get_connection(defect_db)) as conn:
            with begin_immediate(conn):
                # 3a. Empathy non-tautology: replace an assistant reply after a grief user turn
                # WITHOUT changing turns.affect_tag -> score MUST drop below 1.0!
                grief_asst = conn.execute(
                    """
                    SELECT a.id AS asst_id
                    FROM turns u
                    JOIN turns a ON a.session_id = u.session_id AND a.turn_index = u.turn_index + 1
                    WHERE u.role = 'user' AND a.role = 'assistant'
                      AND (u.text LIKE '%guzar%' OR u.text LIKE '%गुज़र%')
                    LIMIT 1
                    """
                ).fetchone()
                self.assertIsNotNone(grief_asst)
                conn.execute(
                    "UPDATE turns SET text = ? WHERE id = ?",
                    ("Wah badhai ho! Kamaal kar diya!", grief_asst["asst_id"]),
                )

                # 3b. Script adaptation defect: overwrite a Hindi-mode assistant reply with pure English ASCII
                hindi_asst = conn.execute(
                    """
                    SELECT t.id
                    FROM turns t
                    JOIN sessions s ON s.id = t.session_id
                    WHERE t.role = 'assistant' AND s.language_mode = 'hindi'
                    LIMIT 1
                    """
                ).fetchone()
                self.assertIsNotNone(hindi_asst)
                conn.execute(
                    "UPDATE turns SET text = ? WHERE id = ?",
                    ("Hello there, nice weather today in the city.", hindi_asst["id"]),
                )

                # 3c. Orphaned provenance_link defect
                sample_log = conn.execute(
                    "SELECT id, profile_id, session_id FROM transcript_logs LIMIT 1"
                ).fetchone()
                self.assertIsNotNone(sample_log)
                conn.execute(
                    """
                    INSERT INTO provenance_links (
                        id, profile_id, target_type, target_id, target_sub_index,
                        target_excerpt, session_id, transcript_log_id, source_kind,
                        source_quote, source_timestamp, source_timestamp_ms, confidence, created_at
                    ) VALUES (?, ?, 'memory_item', ?, 0, 'orphan', ?, ?, 'turn_user', 'orphan', '2026-01-01T00:00:00Z', 1767225600000, 1.0, '2026-01-01T00:00:00Z')
                    """,
                    (
                        f"orphan-{uuid.uuid4().hex}",
                        sample_log["profile_id"],
                        f"missing-mem-{uuid.uuid4().hex}",
                        sample_log["session_id"],
                        sample_log["id"],
                    ),
                )

                # 3d. Secret leak defect in transcript_logs.raw_text
                conn.execute(
                    "UPDATE transcript_logs SET raw_text = ? WHERE id = ?",
                    ("Leaked token sk-leakedsecret123456789", sample_log["id"]),
                )

        # 3e. Append an unterminated partial JSONL line on disk
        any_jsonl = next(defect_transcripts.rglob("*.jsonl"))
        with any_jsonl.open("ab") as fh:
            fh.write(b'{"id":"partial-unterminated"')

        defect_report = evaluate_quality(defect_cfg, run_browser_audit=False)
        dm = defect_report["metrics"]
        self.assertLess(dm["empathy_and_affect_score"], 1.0)
        self.assertLess(dm["hinglish_hindi_adaptation_score"], 1.0)
        self.assertLess(dm["provenance_traceability_score"], 1.0)
        self.assertLess(dm["transcript_logging_completeness_score"], 1.0)
        self.assertLess(dm["safety_redaction_and_isolation_score"], 1.0)
        self.assertLess(defect_report["overall_score"], 1.0)

    def test_live_chrome_provenance_ui_elder_ux_and_book_load_epoch(self) -> None:
        """REQ-6, REQ-9, INV-8, AC-4: Headless Chrome E2E across 3 seeded personas, drawers, 375x812 A++, AAA contrast, loadEpoch, 0 errors."""
        seed_res = seed_demo_personas(self.config)
        self.assertEqual(seed_res["status"], "seeded")
        by_slug = {p["slug"]: p for p in seed_res["profiles"]}
        kamala_id = by_slug["kamala-sharma"]["id"]
        rameshwar_id = by_slug["rameshwar-mishra"]["id"]
        harpreet_id = by_slug["harpreet-kaur"]["id"]

        with _LiveUvicornServer(self.config) as base_url:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    executable_path="/usr/bin/google-chrome",
                    headless=True,
                    args=_CHROME_158_ARGS,
                )
                context = None
                try:
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        permissions=["microphone"],
                    )
                    page = context.new_page()
                    console_errors, page_errors, server_5xx = self._attach_browser_observers(page)

                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached", timeout=10000)

                    # 1. Switch across all 3 seeded profiles (Hinglish, Hindi, Auto -> normalized Hinglish)
                    page.select_option("#profile-select", rameshwar_id)
                    page.wait_for_function(
                        "() => document.getElementById('interview-lang-select')?.value === 'hindi' && document.querySelectorAll('#session-select option[data-session-number]').length === 3",
                        timeout=10000,
                    )

                    page.select_option("#profile-select", harpreet_id)
                    page.wait_for_function(
                        "() => document.getElementById('interview-lang-select')?.value === 'hinglish' && document.getElementById('interview-lang-select')?.selectedIndex >= 0 && document.querySelectorAll('#session-select option[data-session-number]').length === 3",
                        timeout=10000,
                    )

                    page.select_option("#profile-select", kamala_id)
                    page.wait_for_function(
                        "() => document.getElementById('interview-lang-select')?.value === 'hinglish' && document.querySelectorAll('#session-select option[data-session-number]').length === 4",
                        timeout=10000,
                    )
                    kamala_nums = page.evaluate(
                        "() => Array.from(document.querySelectorAll('#session-select option[data-session-number]')).map(o => Number(o.dataset.sessionNumber))"
                    )
                    self.assertEqual(kamala_nums, [4, 3, 2, 1])

                    # 2. Interview #session-raw-logs-details: visible when activeSessionId set, toggles interim, 200 JSONL/JSON export
                    self.assertEqual(
                        page.locator("#session-raw-logs-details.hidden").count(),
                        0,
                    )
                    page.locator("#session-raw-logs-details > summary").click()
                    page.wait_for_function(
                        "() => document.getElementById('session-raw-logs-details')?.open && document.querySelectorAll('#session-raw-logs-list .raw-log-row').length >= 1",
                        timeout=10000,
                    )

                    # Session 4 of Kamala has an interim user.transcript log (is_final=0)
                    interim_badges_before = page.locator(
                        "#session-raw-logs-list .raw-log-meta .badge",
                        has_text="interim",
                    ).count()
                    self.assertEqual(interim_badges_before, 0)

                    page.check("#session-raw-logs-interim-toggle")
                    page.wait_for_function(
                        """() => Array.from(document.querySelectorAll('#session-raw-logs-list .raw-log-meta .badge'))
                            .some((b) => b.textContent.trim() === 'interim')""",
                        timeout=10000,
                    )
                    page.uncheck("#session-raw-logs-interim-toggle")
                    page.wait_for_function(
                        """() => !Array.from(document.querySelectorAll('#session-raw-logs-list .raw-log-meta .badge'))
                            .some((b) => b.textContent.trim() === 'interim')""",
                        timeout=10000,
                    )

                    # Verify JSONL and JSON download links return HTTP 200 with attachment headers & valid content
                    jsonl_href = page.get_attribute("#session-raw-logs-export-jsonl", "href")
                    json_href = page.get_attribute("#session-raw-logs-export-json", "href")
                    self.assertTrue(jsonl_href)
                    self.assertTrue(json_href)

                    st_jl, body_jl, hdrs_jl = _http_request(f"{base_url}{jsonl_href}")
                    self.assertEqual(st_jl, 200)
                    self.assertEqual(hdrs_jl.get("x-content-type-options"), "nosniff")
                    self.assertIn("attachment;", hdrs_jl.get("content-disposition", ""))
                    jl_lines = [ln for ln in body_jl.decode("utf-8").splitlines() if ln.strip()]
                    self.assertGreaterEqual(len(jl_lines), 1)
                    for ln in jl_lines:
                        rec = json.loads(ln)
                        self.assertEqual(rec["profile_id"], kamala_id)

                    st_js, body_js, hdrs_js = _http_request(f"{base_url}{json_href}")
                    self.assertEqual(st_js, 200)
                    self.assertEqual(hdrs_js.get("x-content-type-options"), "nosniff")
                    parsed_js = json.loads(body_js.decode("utf-8"))
                    self.assertIsInstance(parsed_js, dict)
                    self.assertEqual(parsed_js.get("profile_id"), kamala_id)
                    self.assertIsInstance(parsed_js.get("logs"), list)
                    self.assertEqual(parsed_js.get("total_count"), len(jl_lines))
                    self.assertEqual(len(parsed_js["logs"]), len(jl_lines))

                    # 3. Book tab: chapter & per-paragraph provenance drawers + REQ-9 loadEpoch dirty-annotation preservation
                    page.click('.tab-btn[data-tab="book"]')
                    page.wait_for_selector("#view-book.active", timeout=10000)
                    page.wait_for_selector("#chapter-prose .chapter-para-block", timeout=10000)

                    # Open chapter-level provenance drawer
                    page.locator("#chapter-provenance-details > summary").click()
                    page.wait_for_selector(
                        "#chapter-provenance-details .provenance-source-item",
                        timeout=10000,
                    )

                    # Open non-intro paragraph provenance drawer (paraIndex >= 1)
                    para_details = page.locator(
                        '#chapter-prose .chapter-para-block[data-para-index="1"] details.provenance-details'
                    )
                    self.assertEqual(para_details.count(), 1)
                    para_details.locator("summary").click()
                    para_details.locator(".provenance-source-item").first.wait_for(
                        state="visible", timeout=10000
                    )
                    para_prov_text = para_details.locator(".provenance-drawer").inner_text()
                    self.assertIn("Session", para_prov_text)
                    self.assertIn("UTC", para_prov_text)

                    # REQ-9: Populate pendingSelection + dirty note, then trigger bookCtrl.refresh() via tab navigation
                    target_block = page.locator('#chapter-prose .chapter-para-block[data-para-index="1"]')
                    target_block.locator(".para-comment-btn").click()
                    expected_badge = page.locator("#highlight-offset-badge").inner_text()
                    self.assertRegex(expected_badge, r"\[\d+\.\.\d+\]")
                    dirty_note = "Dirty draft note must survive refresh()"
                    page.fill("#annotation-note-input", dirty_note)

                    # Switching away and rapidly clicking Book tab fires bookCtrl.refresh()
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_selector("#view-settings.active", timeout=10000)
                    page.evaluate(
                        """() => {
                            const b = document.querySelector('.tab-btn[data-tab="book"]');
                            b.click();
                            b.click();
                        }"""
                    )
                    page.wait_for_selector("#view-book.active", timeout=10000)
                    page.wait_for_timeout(200)
                    self.assertEqual(page.input_value("#annotation-note-input"), dirty_note)
                    self.assertEqual(
                        page.locator("#highlight-offset-badge").inner_text(),
                        expected_badge,
                    )

                    # 4. Memory tab: provenance drawer + zero aria-expanded collision + zero nested .card-white
                    page.click('.tab-btn[data-tab="memory"]')
                    page.wait_for_selector("#view-memory.active", timeout=10000)
                    page.wait_for_selector("#memory-items-list .card-white", timeout=10000)

                    mem_cards = page.locator("#memory-items-list .card-white")
                    mem_count = mem_cards.count()
                    self.assertGreaterEqual(mem_count, 3)

                    first_mem = mem_cards.first
                    # Exactly 1 aria-expanded button (Safe Delete trigger), zero inside provenance-details
                    self.assertEqual(first_mem.locator("button[aria-expanded]").count(), 1)
                    first_mem.locator("details.provenance-details > summary").click()
                    first_mem.locator("details.provenance-details .provenance-source-item").first.wait_for(
                        state="visible", timeout=10000
                    )
                    self.assertEqual(
                        page.locator("#memory-items-list .provenance-drawer .card-white").count(),
                        0,
                    )
                    # Safe Delete still toggles cleanly without altering card count
                    first_mem.locator("button[aria-expanded]").click()
                    self.assertTrue(first_mem.locator(".safe-delete-confirm").is_visible())
                    first_mem.locator(".safe-delete-confirm button:has-text('Cancel')").click()
                    self.assertFalse(first_mem.locator(".safe-delete-confirm").is_visible())
                    self.assertEqual(mem_cards.count(), mem_count)

                    # 5. Desktop >= 48px targets & WCAG AAA contrast audit
                    target_audit_js = """() => {
                        const bad = [];
                        for (const el of document.querySelectorAll('button, select, input:not([type="checkbox"]), textarea, summary')) {
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) continue;
                            if (r.height < 47.9) {
                                bad.push({ tag: el.tagName, id: el.id || '', h: r.height, text: (el.textContent || '').trim().slice(0, 24) });
                            }
                        }
                        return bad;
                    }"""
                    contrast_js = """(selectors) => {
                        function parseColor(str) {
                            const m = str.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                            if (!m) return null;
                            return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
                        }
                        function blend(fg, bg) {
                            const a = fg.a;
                            return { r: fg.r * a + bg.r * (1 - a), g: fg.g * a + bg.g * (1 - a), b: fg.b * a + bg.b * (1 - a), a: 1 };
                        }
                        function effectiveBg(el) {
                            const stack = [];
                            let cur = el;
                            while (cur) {
                                const c = parseColor(getComputedStyle(cur).backgroundColor);
                                if (c && c.a > 0) stack.unshift(c);
                                cur = cur.parentElement;
                            }
                            let out = { r: 251, g: 247, b: 240, a: 1 };
                            for (const layer of stack) out = blend(layer, out);
                            return out;
                        }
                        function lum(c) {
                            const ch = [c.r, c.g, c.b].map((v) => {
                                const s = v / 255;
                                return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                            });
                            return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
                        }
                        function ratio(fg, bg) {
                            const l1 = lum(fg), l2 = lum(bg);
                            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                        }
                        const out = [];
                        for (const sel of selectors) {
                            for (const el of document.querySelectorAll(sel)) {
                                const r = el.getBoundingClientRect();
                                if (r.width <= 0 || r.height <= 0) continue;
                                const bg = effectiveBg(el);
                                const rawFg = parseColor(getComputedStyle(el).color);
                                if (!rawFg) continue;
                                const fg = rawFg.a < 1 ? blend(rawFg, bg) : rawFg;
                                out.push({ sel, ratio: Number(ratio(fg, bg).toFixed(2)) });
                            }
                        }
                        return out;
                    }"""
                    for tab in ("interview", "book", "memory", "settings"):
                        page.click(f'.tab-btn[data-tab="{tab}"]')
                        page.wait_for_selector(f"#view-{tab}.active", timeout=10000)
                        bad_desktop = page.evaluate(target_audit_js)
                        self.assertEqual(bad_desktop, [], f"Desktop <48px targets on {tab}: {bad_desktop}")
                        body_c = page.evaluate(contrast_js, ["body", ".muted-text"])
                        for item in body_c:
                            self.assertGreaterEqual(item["ratio"], 7.0, f"Low body contrast on {tab}: {item}")
                        inter_c = page.evaluate(contrast_js, [".btn-primary", ".btn-secondary", "summary"])
                        for item in inter_c:
                            self.assertGreaterEqual(item["ratio"], 4.5, f"Low interactive contrast on {tab}: {item}")

                    # 6. Verify #session-raw-logs-details is hidden when !activeSessionId (new empty profile)
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Empty Observer")
                    page.select_option("#new-profile-lang", "hinglish")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Empty Observer')",
                        timeout=10000,
                    )
                    page.click('.tab-btn[data-tab="interview"]')
                    page.wait_for_selector("#view-interview.active", timeout=10000)
                    self.assertEqual(
                        page.locator("#session-raw-logs-details.hidden").count(),
                        1,
                        "#session-raw-logs-details must stay hidden when !activeSessionId",
                    )

                    # Switch back to Kamala for mobile 375x812 A++ check with rich seeded drawers open
                    page.select_option("#profile-select", kamala_id)
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 4",
                        timeout=10000,
                    )

                    # 7. Mobile 375x812 at A++ (xlarge) with drawers open -> 0px overflow & >= 48px targets
                    page.set_viewport_size({"width": 375, "height": 812})
                    page.click("#text-scale-xlarge")
                    self.assertAlmostEqual(
                        page.evaluate("() => parseFloat(getComputedStyle(document.body).fontSize)"),
                        24.0,
                        places=1,
                    )
                    for tab in ("interview", "book", "memory", "settings"):
                        page.click(f'.tab-btn[data-tab="{tab}"]')
                        page.wait_for_selector(f"#view-{tab}.active", timeout=10000)
                        page.evaluate(
                            """(t) => {
                                const root = document.getElementById('view-' + t);
                                if (!root) return;
                                for (const d of root.querySelectorAll('details')) {
                                    if (!d.classList.contains('hidden')) d.open = true;
                                }
                            }""",
                            tab,
                        )
                        page.wait_for_timeout(120)
                        overflow = page.evaluate(
                            "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
                        )
                        self.assertLessEqual(
                            overflow["scrollW"],
                            overflow["innerW"],
                            f"Mobile 375x812 A++ overflow with drawers open on {tab}: {overflow}",
                        )
                        bad_mob = page.evaluate(target_audit_js)
                        self.assertEqual(
                            bad_mob,
                            [],
                            f"Mobile 375x812 A++ <48px targets on {tab}: {bad_mob}",
                        )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()


if __name__ == "__main__":
    unittest.main()
