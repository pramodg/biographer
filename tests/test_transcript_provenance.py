"""End-to-end integration tests for raw transcript logs & provenance (M10-provenance-tests).

Strictly isolated to per-test TemporaryDirectory paths (DP-4) with zero SUT mocks.
Only outbound external cloud HTTP/WSS transports (HttpTransport / LiveUpstreamTransport)
are replaced with boundary spies when testing cloud STT/502/relay behavior.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import struct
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
import wsproto
from wsproto.connection import ConnectionType
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    RejectConnection,
    RejectData,
    Request,
    TextMessage,
)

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
    MemoryItemCreate,
    MemoryItemUpdate,
    ProfileCreate,
    SessionCreate,
    SessionPauseRequest,
    SessionResumeRequest,
    SettingsUpdate,
    TurnCreate,
)
from app.services import transcript_logs as tl_mod
from app.services.audio import AudioService
from app.services.biographer import BiographerEngine
from app.services.book import BookService
from app.services.language import LanguageService
from app.services.llm_providers import LLMProviderClient
from app.services.memory import MemoryService
from app.services.transcript_logs import TranscriptLogService


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _make_pcm16_samples(
    duration_ms: int = 360, sample_rate: int = 16000, amp: int = 3500
) -> bytes:
    num_samples = int(sample_rate * duration_ms / 1000)
    samples = bytearray()
    for idx in range(num_samples):
        val = amp if (idx // 26) % 2 == 0 else -amp
        samples.extend(struct.pack("<h", val))
    return bytes(samples)


def _make_wav_bytes(duration_ms: int = 350, sample_rate: int = 16000) -> bytes:
    pcm = _make_pcm16_samples(duration_ms=duration_ms, sample_rate=sample_rate)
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


def _make_webm_bytes(marker: bytes = b"opus-clip") -> bytes:
    return b"\x1a\x45\xdf\xa3" + marker + b"\x00" * 48


def _http_request(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = None
    req_headers = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read()


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    status, hdrs, body = _http_request(url, method=method, payload=payload, headers=headers)
    decoded = body.decode("utf-8") if body else ""
    return status, (json.loads(decoded) if decoded else None), hdrs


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
        yield port, f"http://127.0.0.1:{port}/api/v1", app
    finally:
        srv.should_exit = True
        thread.join(timeout=5.0)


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


class _QueueUpstreamConnection:
    """Boundary spy upstream connection for LiveSessionService cloud WS tests."""

    def __init__(self, initial_frames: list[dict[str, Any]] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        for item in initial_frames or []:
            self._incoming.put_nowait(item)
        self.closed = False

    def push(self, frame: dict[str, Any] | None) -> None:
        self._incoming.put_nowait(frame)

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)

    async def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        if timeout is None:
            return await self._incoming.get()
        return await asyncio.wait_for(self._incoming.get(), timeout=timeout)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        if not self.closed:
            self.closed = True
            self._incoming.put_nowait(None)

    async def wait_sent(self, predicate, *, timeout: float = 3.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            for item in self.sent:
                if predicate(item):
                    return item
            await asyncio.sleep(0.02)
        raise TimeoutError("Timed out waiting for upstream sent frame.")


class _SpyUpstreamTransport:
    """Boundary spy strictly replacing outbound WSS dialer."""

    def __init__(self, conn: _QueueUpstreamConnection) -> None:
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
        provider: str | None = None,
    ) -> _QueueUpstreamConnection:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "connect_timeout": connect_timeout,
                "idle_timeout": idle_timeout,
                "extra_secrets": tuple(extra_secrets),
                "provider": provider,
            }
        )
        return self.conn


class _RealWsTestClient:
    """Real TCP + wsproto WebSocket client against live Uvicorn."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ws_conn: wsproto.WSConnection,
        initial_events: list[Any],
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._ws = ws_conn
        self._events: list[Any] = list(initial_events)
        self._text_frags: list[str] = []
        self.closed = False
        self.close_code: int | None = None

    @classmethod
    async def connect(cls, port: int, target: str) -> _RealWsTestClient:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        ws_conn = wsproto.WSConnection(ConnectionType.CLIENT)
        req = ws_conn.send(Request(host=f"127.0.0.1:{port}", target=target))
        writer.write(req)
        await writer.drain()

        accepted = False
        rejected_status: int | None = None
        reject_chunks: list[bytes] = []
        initial_events: list[Any] = []

        while not accepted:
            data = await asyncio.wait_for(reader.read(65536), timeout=5.0)
            if not data:
                break
            ws_conn.receive_data(data)
            for ev in ws_conn.events():
                if accepted:
                    initial_events.append(ev)
                elif isinstance(ev, AcceptConnection):
                    accepted = True
                elif isinstance(ev, RejectConnection):
                    rejected_status = ev.status_code
                elif isinstance(ev, RejectData):
                    reject_chunks.append(bytes(ev.data))
            if rejected_status is not None:
                writer.close()
                await writer.wait_closed()
                raise RuntimeError(f"WS rejected HTTP {rejected_status}")

        return cls(reader, writer, ws_conn, initial_events)

    async def send_json(self, payload: dict[str, Any]) -> None:
        frame = self._ws.send(TextMessage(data=json.dumps(payload)))
        self._writer.write(frame)
        await self._writer.drain()

    async def send_bytes(self, data: bytes) -> None:
        frame = self._ws.send(BytesMessage(data=data))
        self._writer.write(frame)
        await self._writer.drain()

    async def recv_event(self, timeout: float = 5.0) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            while self._events:
                ev = self._events.pop(0)
                if isinstance(ev, TextMessage):
                    self._text_frags.append(ev.data)
                    if ev.message_finished:
                        full = "".join(self._text_frags)
                        self._text_frags.clear()
                        return json.loads(full)
                elif isinstance(ev, Ping):
                    self._writer.write(self._ws.send(ev.response()))
                    await self._writer.drain()
                elif isinstance(ev, CloseConnection):
                    self.close_code = ev.code
                    self.closed = True
                    try:
                        if self._ws.state == wsproto.connection.ConnectionState.REMOTE_CLOSING:
                            self._writer.write(self._ws.send(ev.response()))
                            await self._writer.drain()
                    except Exception:
                        pass
                    return None
            if self.closed:
                return None
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for WS event.")
            chunk = await asyncio.wait_for(self._reader.read(65536), timeout=remaining)
            if not chunk:
                self.closed = True
                return None
            self._ws.receive_data(chunk)
            self._events.extend(self._ws.events())

    async def recv_until(self, predicate, *, timeout: float = 6.0) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for WS condition; got={[m.get('type') for m in collected]}"
                )
            msg = await self.recv_event(timeout=remaining)
            if msg is None:
                return collected
            collected.append(msg)
            if predicate(msg, collected):
                return collected

    async def close(self, *, abrupt: bool = False) -> None:
        if not abrupt and not self.closed:
            try:
                if self._ws.state == wsproto.connection.ConnectionState.OPEN:
                    self._writer.write(self._ws.send(CloseConnection(code=1000, reason="done")))
                    await self._writer.drain()
            except Exception:
                pass
        self.closed = True
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    raw = path.read_bytes()
    if raw:
        assert raw.endswith(b"\n"), f"JSONL file {path} does not end with newline"
    text = raw.decode("utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestTranscriptLogEngine(unittest.TestCase):
    """REQ-1, REQ-3, DP-1, DP-4, INV-1..3 tests for TranscriptLogService."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = AppConfig(
            db_path=self.root / "biographer.db",
            media_dir=self.root / "media",
        )
        init_db(self.cfg.db_path)
        self.store = SqliteStore(self.cfg)
        self.language = LanguageService()
        self.logs = TranscriptLogService(self.cfg, self.language)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_profile_and_session(self, name: str = "Asha") -> tuple[str, str]:
        prof = self.store.create_profile(ProfileCreate(display_name=name))
        sid = str(uuid.uuid4())
        now = _utc_now()
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, profile_id, session_number, title, language_mode,
                        session_goal, opening_hook, target_thread_ids_json,
                        status, created_at, updated_at
                    ) VALUES (?, ?, 1, 'Session 1', 'auto', '', '', '[]', 'active', ?, ?)
                    """,
                    (sid, prof.id, now, now),
                )
        return prof.id, sid

    def test_config_transcript_dir_isolation_dp4(self) -> None:
        self.assertEqual(self.cfg.transcript_dir, self.root / "transcripts")
        explicit_dir = self.root / "custom_tx"
        cfg_explicit = AppConfig(
            db_path=self.root / "other.db",
            media_dir=self.root / "other_media",
            transcript_dir=explicit_dir,
        )
        self.assertEqual(cfg_explicit.transcript_dir, explicit_dir)

        env_dir = self.root / "env_tx"
        prev = os.environ.get("BIOGRAPHER_TRANSCRIPT_DIR")
        os.environ["BIOGRAPHER_TRANSCRIPT_DIR"] = str(env_dir)
        try:
            cfg_env = AppConfig(
                db_path=self.root / "env.db",
                media_dir=self.root / "env_media",
            )
            self.assertEqual(cfg_env.transcript_dir, env_dir)
        finally:
            if prev is None:
                os.environ.pop("BIOGRAPHER_TRANSCRIPT_DIR", None)
            else:
                os.environ["BIOGRAPHER_TRANSCRIPT_DIR"] = prev

    def test_monotonic_seq_session_seq_offset_and_jsonl_routing(self) -> None:
        pid1, sid1 = self._create_profile_and_session("Rani")
        pid2, sid2 = self._create_profile_and_session("Mohan")

        # Create a second session for pid1
        sid1b = str(uuid.uuid4())
        now = _utc_now()
        with closing(get_connection(self.cfg.db_path)) as conn:
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, profile_id, session_number, title, language_mode,
                        session_goal, opening_hook, target_thread_ids_json,
                        status, created_at, updated_at
                    ) VALUES (?, ?, 2, 'Session 2', 'auto', '', '', '[]', 'active', ?, ?)
                    """,
                    (sid1b, pid1, now, now),
                )

        l1 = self.logs.append_log(
            profile_id=pid1,
            session_id=sid1,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text="Session 1 turn",
        )
        l2 = self.logs.append_log(
            profile_id=pid1,
            session_id=None,
            speaker="user",
            source="api",
            event_type="book.annotation_created",
            raw_text="Book event",
        )
        l3 = self.logs.append_log(
            profile_id=pid1,
            session_id=sid1b,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text="Session 2 turn",
        )
        l4 = self.logs.append_log(
            profile_id=pid1,
            session_id=sid1,
            speaker="assistant",
            source="local",
            event_type="turn.assistant",
            raw_text="Session 1 reply",
        )
        p2_log = self.logs.append_log(
            profile_id=pid2,
            session_id=sid2,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text="Profile 2 turn",
        )

        self.assertEqual([l1.seq, l2.seq, l3.seq, l4.seq], [1, 2, 3, 4])
        self.assertEqual(l1.session_seq, 1)
        self.assertIsNone(l2.session_seq)
        self.assertIsNone(l2.session_offset_ms)
        self.assertEqual(l3.session_seq, 1)
        self.assertEqual(l4.session_seq, 2)
        self.assertIsNotNone(l1.session_offset_ms)
        self.assertGreaterEqual(l1.session_offset_ms, 0)
        self.assertGreaterEqual(l4.session_offset_ms, 0)

        self.assertEqual(p2_log.seq, 1)
        self.assertEqual(p2_log.session_seq, 1)

        s1_path = self.cfg.transcript_dir / pid1 / "sessions" / f"{sid1}.jsonl"
        s1b_path = self.cfg.transcript_dir / pid1 / "sessions" / f"{sid1b}.jsonl"
        book_path = self.cfg.transcript_dir / pid1 / "book_events.jsonl"
        self.assertTrue(s1_path.exists())
        self.assertTrue(s1b_path.exists())
        self.assertTrue(book_path.exists())

        s1_recs = _read_jsonl_records(s1_path)
        self.assertEqual([r["seq"] for r in s1_recs], [1, 4])
        self.assertEqual([r["session_seq"] for r in s1_recs], [1, 2])
        book_recs = _read_jsonl_records(book_path)
        self.assertEqual([r["seq"] for r in book_recs], [2])
        self.assertIsNone(book_recs[0]["session_offset_ms"])

    def test_restart_timestamp_ms_clamping_across_clock_regression(self) -> None:
        pid, sid = self._create_profile_and_session("ClockTest")
        future_ms = int(time.time() * 1000) + 600_000
        first = self.logs.append_log(
            profile_id=pid,
            session_id=sid,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text="Future clock",
            timestamp_ms=future_ms,
        )
        self.assertEqual(first.timestamp_ms, future_ms)

        # Simulate process restart: clear in-memory cache and instantiate fresh service
        key = (str(self.cfg.db_path.resolve()), pid)
        with tl_mod._REGISTRY_LOCK:
            tl_mod._PROFILE_MAX_TS_MS.pop(key, None)

        restarted_svc = TranscriptLogService(self.cfg, self.language)
        regressed_ms = future_ms - 500_000
        second = restarted_svc.append_log(
            profile_id=pid,
            session_id=sid,
            speaker="assistant",
            source="local",
            event_type="turn.assistant",
            raw_text="Regressed clock",
            timestamp_ms=regressed_ms,
        )
        self.assertGreaterEqual(second.timestamp_ms, future_ms)
        self.assertEqual(second.seq, 2)
        self.assertTrue(second.created_at.endswith("Z"))

    def test_partial_jsonl_truncation_repair_and_per_file_gap_reconciliation(self) -> None:
        pid, sid = self._create_profile_and_session("CrashRecovery")
        self.logs.append_log(
            profile_id=pid,
            session_id=sid,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text="First valid session line",
        )
        self.logs.append_log(
            profile_id=pid,
            session_id=sid,
            speaker="assistant",
            source="local",
            event_type="turn.assistant",
            raw_text="Second valid session line",
        )
        self.logs.append_log(
            profile_id=pid,
            session_id=None,
            speaker="user",
            source="api",
            event_type="book.annotation_created",
            raw_text="Book event seq 3",
        )

        s_path = self.cfg.transcript_dir / pid / "sessions" / f"{sid}.jsonl"
        b_path = self.cfg.transcript_dir / pid / "book_events.jsonl"

        # Simulate crash leaving only seq=1 + partial corrupt trailing line in session JSONL
        # (so seq=2 is missing from sessions/<sid>.jsonl while seq=3 is already in book_events.jsonl)
        first_line_bytes = s_path.read_bytes().splitlines(keepends=True)[0]
        s_path.write_bytes(first_line_bytes + b'{"id":"corrupt-partial","seq":')

        # Also append a malformed non-newline tail to book_events.jsonl
        b_existing = b_path.read_bytes()
        b_path.write_bytes(b_existing + b"{broken-json-without-newline")

        # Next session append must truncate partial tail, reconcile missing seq=2, then append seq=4
        l4 = self.logs.append_log(
            profile_id=pid,
            session_id=sid,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text="Fourth line after recovery",
        )
        self.assertEqual(l4.seq, 4)
        s_recs = _read_jsonl_records(s_path)
        self.assertEqual([r["seq"] for r in s_recs], [1, 2, 4])
        self.assertEqual(s_recs[1]["raw_text"], "Second valid session line")
        self.assertEqual(s_recs[2]["raw_text"], "Fourth line after recovery")

        # Next book append must repair book_events.jsonl tail cleanly
        l5 = self.logs.append_log(
            profile_id=pid,
            session_id=None,
            speaker="user",
            source="api",
            event_type="book.restore",
            raw_text="Book event seq 5",
        )
        self.assertEqual(l5.seq, 5)
        b_recs = _read_jsonl_records(b_path)
        self.assertEqual([r["seq"] for r in b_recs], [3, 5])

    def test_sqlite_rollback_leaves_zero_phantom_jsonl_lines(self) -> None:
        pid, sid = self._create_profile_and_session("RollbackTest")
        s_path = self.cfg.transcript_dir / pid / "sessions" / f"{sid}.jsonl"

        with self.assertRaises(RuntimeError):
            with self.logs.profile_write_guard(pid) as batch:
                with closing(get_connection(self.cfg.db_path)) as conn:
                    with begin_immediate(conn):
                        batch.stage_in_tx(
                            conn,
                            profile_id=pid,
                            session_id=sid,
                            speaker="user",
                            source="api",
                            event_type="turn.user",
                            raw_text="Should roll back",
                        )
                        raise RuntimeError("Simulated SQLite abort before commit")

        self.assertFalse(s_path.exists())
        listed = self.logs.list_logs(pid)
        self.assertEqual(listed.total_count, 0)

        committed = self.logs.append_log(
            profile_id=pid,
            session_id=sid,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text="Committed cleanly",
        )
        self.assertEqual(committed.seq, 1)
        self.assertEqual(len(_read_jsonl_records(s_path)), 1)

    def test_path_traversal_rejection_and_secret_scrubbing(self) -> None:
        pid, sid = self._create_profile_and_session("SecretOwner")

        # Path traversal / invalid ID rejection -> 404
        for bad_id in ("../escape", "a/b", "..", "id with spaces", "bad\\path"):
            with self.assertRaises(BiographerAppError) as ctx_app:
                self.logs.append_log(
                    profile_id=bad_id,
                    speaker="user",
                    source="api",
                    event_type="turn.user",
                    raw_text="x",
                )
            self.assertEqual(ctx_app.exception.status_code, 404)

            with self.assertRaises(BiographerAppError) as ctx_sess:
                self.logs.append_log(
                    profile_id=pid,
                    session_id=bad_id,
                    speaker="user",
                    source="api",
                    event_type="turn.user",
                    raw_text="x",
                )
            self.assertEqual(ctx_sess.exception.status_code, 404)

            with self.assertRaises(BiographerAppError) as ctx_list:
                self.logs.list_logs(bad_id)
            self.assertEqual(ctx_list.exception.status_code, 404)

        # Secret scrubbing across SQLite, JSONL, list_logs, and export_logs
        secrets = (
            "AIzaSySecretGeminiKey987654321",
            "sk-proj-OpenAISecretKey123456",
            "sk-ant-AnthropicSecretKey123456",
            "Bearer my_bearer_token_999",
            "https://example.test/api?key=query_secret_value",
        )
        raw_msg = "Keys: " + " | ".join(secrets)
        logged = self.logs.append_log(
            profile_id=pid,
            session_id=sid,
            speaker="user",
            source="api",
            event_type="turn.user",
            raw_text=raw_msg,
            metadata={"leaked_header": "Bearer header_secret_xyz", "url": "https://x.test?token=tok_abc"},
        )
        for token in ("AIzaSySecret", "sk-proj-OpenAI", "sk-ant-Anthropic", "my_bearer_token_999", "query_secret_value", "header_secret_xyz", "tok_abc"):
            self.assertNotIn(token, logged.raw_text)
            self.assertNotIn(token, json.dumps(logged.metadata))

        s_path = self.cfg.transcript_dir / pid / "sessions" / f"{sid}.jsonl"
        jsonl_blob = s_path.read_text(encoding="utf-8")
        for token in ("AIzaSySecret", "sk-proj-OpenAI", "sk-ant-Anthropic", "my_bearer_token_999", "query_secret_value", "header_secret_xyz", "tok_abc"):
            self.assertNotIn(token, jsonl_blob)

        _, _, exp_jsonl = self.logs.export_logs(pid, fmt="jsonl")
        _, _, exp_json = self.logs.export_logs(pid, fmt="json")
        for blob in (exp_jsonl, exp_json):
            self.assertIn("[REDACTED]", blob)
            for token in ("AIzaSySecret", "sk-proj-OpenAI", "sk-ant-Anthropic", "my_bearer_token_999", "query_secret_value", "header_secret_xyz", "tok_abc"):
                self.assertNotIn(token, blob)

    def test_concurrent_profile_writes_across_independent_services(self) -> None:
        pid, sid = self._create_profile_and_session("ConcurrentProfile")
        svc_a = TranscriptLogService(self.cfg, self.language)
        svc_b = TranscriptLogService(self.cfg, self.language)

        barrier = threading.Barrier(6)

        def _worker(idx: int) -> None:
            barrier.wait(timeout=5.0)
            svc = svc_a if idx % 2 == 0 else svc_b
            for step in range(8):
                is_book = (idx + step) % 3 == 0
                svc.append_log(
                    profile_id=pid,
                    session_id=None if is_book else sid,
                    speaker="user",
                    source="api",
                    event_type="book.expand" if is_book else "turn.user",
                    raw_text=f"worker-{idx}-step-{step}",
                )

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(_worker, range(6)))

        listed = self.logs.list_logs(pid, limit=200)
        self.assertEqual(listed.total_count, 48)
        self.assertEqual([item.seq for item in listed.logs], list(range(1, 49)))

        sess_logs = [item for item in listed.logs if item.session_id == sid]
        self.assertEqual(
            [item.session_seq for item in sess_logs],
            list(range(1, len(sess_logs) + 1)),
        )

        s_recs = _read_jsonl_records(self.cfg.transcript_dir / pid / "sessions" / f"{sid}.jsonl")
        b_recs = _read_jsonl_records(self.cfg.transcript_dir / pid / "book_events.jsonl")
        self.assertEqual(len(s_recs) + len(b_recs), 48)
        self.assertEqual([r["seq"] for r in s_recs], [item.seq for item in sess_logs])


class TestBiographerAndLiveWSProvenance(unittest.TestCase):
    """REQ-2, INV-4, INV-5, INV-7 tests across BiographerEngine & LiveSessionService."""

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
        self.logs = TranscriptLogService(self.cfg, self.language)
        self.memory = MemoryService(self.cfg, self.language, transcript_logs=self.logs)
        self.biographer = BiographerEngine(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
            transcript_logs=self.logs,
        )
        self.book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
            transcript_logs=self.logs,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _save_webm(self, profile_id: str, tag: bytes = b"audio") -> str:
        return self.audio.save_upload(
            profile_id=profile_id,
            filename="clip.webm",
            content_type="audio/webm",
            data=_make_webm_bytes(tag),
            duration_ms=1200,
        ).id

    def test_turn0_greeting_focus_metadata_and_local_audio_only_inv4(self) -> None:
        prof = self.store.create_profile(
            ProfileCreate(display_name="Savitri", preferred_language="hinglish")
        )
        # Seed a chapter + annotation to verify focus_chapter_id / focus_annotation_id metadata on Turn 0
        s1 = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        self.biographer.submit_turn(
            s1.id,
            TurnCreate(user_text="Bachpan mein Lucknow mein Nani ke ghar aam khate the."),
        )
        comp = self.book.compile_book(prof.id, BookCompileRequest())
        ch_detail = self.book.get_chapter_detail(comp.chapters[0].id)
        q = "Lucknow"
        idx = ch_detail.revision.content.index(q)
        ann = self.book.create_annotation(
            ch_detail.chapter.id,
            AnnotationCreate(
                chapter_revision_id=ch_detail.revision.id,
                start_offset=idx,
                end_offset=idx + len(q),
                selected_quote=q,
                intent="expand",
                note_text="Nani ke aangan ke baare mein aur batayein",
            ),
        )

        s2 = self.biographer.create_session(
            prof.id,
            SessionCreate(
                language_mode="hinglish",
                focus_chapter_id=ch_detail.chapter.id,
                focus_annotation_id=ann.id,
            ),
        )
        s2_logs = self.logs.list_logs(prof.id, session_id=s2.id).logs
        self.assertEqual(len(s2_logs), 1)
        g_log = s2_logs[0]
        self.assertEqual(g_log.event_type, "session.greeting")
        self.assertEqual(g_log.chapter_id, ch_detail.chapter.id)
        self.assertEqual(g_log.annotation_id, ann.id)
        self.assertEqual(g_log.metadata.get("focus_chapter_id"), ch_detail.chapter.id)
        self.assertEqual(g_log.metadata.get("focus_annotation_id"), ann.id)

        # Local audio-only turn (INV-4): raw_text MUST remain "" (never fabricated)
        audio_id = self._save_webm(prof.id, b"local-audio-only")
        pair = self.biographer.submit_turn(
            s2.id,
            TurnCreate(user_text="", audio_id=audio_id),
        )
        self.assertEqual(pair.user_turn.text, "")
        s2_logs_after = self.logs.list_logs(prof.id, session_id=s2.id).logs
        user_logs = [lg for lg in s2_logs_after if lg.event_type == "turn.user"]
        self.assertEqual(len(user_logs), 1)
        self.assertEqual(user_logs[0].raw_text, "")
        self.assertEqual(user_logs[0].audio_id, audio_id)
        self.assertEqual(user_logs[0].metadata.get("transcript_status"), "none")

    def test_cloud_stt_persisted_on_502_failure_and_openai_success(self) -> None:
        prof = self.store.create_profile(
            ProfileCreate(display_name="Kiran", preferred_language="hinglish")
        )
        sess = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        audio_gem = self._save_webm(prof.id, b"gemini-502")
        audio_oai = self._save_webm(prof.id, b"openai-ok")

        # 1. Gemini STT succeeds, then generate_reply fails 502 -> turn.user_transcribed MUST survive!
        call_idx = {"n": 0}

        def _gemini_stt_then_502(req: urllib.request.Request, timeout: float = 25.0):
            del timeout
            call_idx["n"] += 1
            body = json.loads(req.data.decode("utf-8"))
            is_stt = any(
                isinstance(p, dict) and "Transcribe the spoken audio" in p.get("text", "")
                for c in body.get("contents", [])
                for p in c.get("parts", [])
            )
            if is_stt:
                return _FakeHttpResponse(
                    200,
                    {
                        "candidates": [
                            {"content": {"parts": [{"text": "Bachpan mein Shimla gaye the."}]}}
                        ]
                    },
                )
            raise urllib.error.HTTPError(
                req.full_url,
                502,
                "Bad Gateway",
                hdrs={},  # type: ignore[arg-type]
                fp=None,
            )

        spy_client = LLMProviderClient(self.cfg, transport=_gemini_stt_then_502)
        cloud_bio = BiographerEngine(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            llm_client=spy_client,
            memory=self.memory,
            transcript_logs=self.logs,
        )

        with self.assertRaises(BiographerAppError) as err_502:
            cloud_bio.submit_turn(
                sess.id,
                TurnCreate(audio_id=audio_gem),
                ephemeral_provider="gemini",
                ephemeral_api_key="AIzaTestGemini502Key123456",
            )
        self.assertEqual(err_502.exception.status_code, 502)
        self.assertEqual(call_idx["n"], 2)

        # No user/assistant turn rows created on 502, yet turn.user_transcribed is durably logged
        detail_after_502 = cloud_bio.get_session_detail(sess.id)
        self.assertEqual(len(detail_after_502.turns), 1)  # Turn 0 greeting only

        logs_502 = self.logs.list_logs(prof.id, session_id=sess.id, event_type="turn.user_transcribed").logs
        self.assertEqual(len(logs_502), 1)
        self.assertEqual(logs_502[0].raw_text, "Bachpan mein Shimla gaye the.")
        self.assertEqual(logs_502[0].audio_id, audio_gem)
        self.assertEqual(logs_502[0].metadata.get("status"), "failed_reply")

        s_recs = _read_jsonl_records(self.cfg.transcript_dir / prof.id / "sessions" / f"{sess.id}.jsonl")
        self.assertTrue(any(r["event_type"] == "turn.user_transcribed" and r["raw_text"] == "Bachpan mein Shimla gaye the." for r in s_recs))

        # 2. OpenAI audio turn succeeds -> turn.user_transcribed + turn.user + turn.assistant with turn_id
        def _openai_stt_and_reply(req: urllib.request.Request, timeout: float = 25.0):
            del timeout
            if req.full_url.endswith("/v1/audio/transcriptions"):
                return _FakeHttpResponse(200, {"text": "1992 mein pehli cycle mili thi", "language": "hi"})
            return _FakeHttpResponse(
                200,
                {
                    "choices": [
                        {"message": {"content": "Bahut pyari yaad hai! Kisne dilayi thi woh cycle?"}}
                    ]
                },
            )

        oai_client = LLMProviderClient(self.cfg, transport=_openai_stt_and_reply)
        oai_bio = BiographerEngine(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            llm_client=oai_client,
            memory=self.memory,
            transcript_logs=self.logs,
        )
        oai_pair = oai_bio.submit_turn(
            sess.id,
            TurnCreate(audio_id=audio_oai),
            ephemeral_provider="openai",
            ephemeral_api_key="sk-test-openai-key-123456",
        )
        self.assertEqual(oai_pair.user_turn.text, "1992 mein pehli cycle mili thi")
        oai_tx_logs = [
            lg
            for lg in self.logs.list_logs(prof.id, session_id=sess.id, event_type="turn.user_transcribed").logs
            if lg.audio_id == audio_oai
        ]
        self.assertEqual(len(oai_tx_logs), 1)
        self.assertEqual(oai_tx_logs[0].turn_id, oai_pair.user_turn.id)
        self.assertEqual(oai_tx_logs[0].metadata.get("status"), "succeeded")

    def test_pause_and_resume_lifecycle_logs(self) -> None:
        prof = self.store.create_profile(ProfileCreate(display_name="Meena"))
        sess = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        self.biographer.submit_turn(
            sess.id,
            TurnCreate(user_text="Bachpan mein Dehradun ke school mein padhte the."),
        )

        paused = self.biographer.pause_session(
            sess.id,
            SessionPauseRequest(
                profile_id=prof.id,
                draft_user_text="Chhutti mein",
                interrupted_assistant_text="Aapke school ke dost",
                reason="chai_break",
            ),
        )
        self.assertEqual(paused.session.status, "paused")

        resumed_1 = self.biographer.resume_session(
            sess.id,
            SessionResumeRequest(profile_id=prof.id),
        )
        self.assertTrue(resumed_1.was_paused)
        self.assertIsNotNone(resumed_1.resume_turn)

        # Second resume while already active must have was_paused=False and NOT log duplicate session.resume
        resumed_2 = self.biographer.resume_session(
            sess.id,
            SessionResumeRequest(profile_id=prof.id),
        )
        self.assertFalse(resumed_2.was_paused)

        logs = self.logs.list_logs(prof.id, session_id=sess.id).logs
        pause_logs = [lg for lg in logs if lg.event_type == "session.pause"]
        resume_logs = [lg for lg in logs if lg.event_type == "session.resume"]
        self.assertEqual(len(pause_logs), 1)
        self.assertEqual(pause_logs[0].metadata.get("draft_user_text"), "Chhutti mein")
        self.assertEqual(
            pause_logs[0].metadata.get("interrupted_assistant_text"),
            "Aapke school ke dost",
        )
        self.assertEqual(len(resume_logs), 1)
        self.assertTrue(resume_logs[0].metadata.get("was_paused"))
        self.assertEqual(resume_logs[0].turn_id, resumed_1.resume_turn.id)

    def test_live_ws_full_lifecycle_barge_in_inv7_disconnect_flush_and_concurrent_stress(self) -> None:
        async def _scenario() -> None:
            with _running_server(self.cfg) as (port, base_url, app):
                st_p, prof, _ = await asyncio.to_thread(
                    _http_json,
                    f"{base_url}/profiles",
                    "POST",
                    {"display_name": "LiveWSUser", "preferred_language": "hinglish"},
                )
                self.assertEqual(st_p, 201)
                pid = prof["id"]

                st_s, sess, _ = await asyncio.to_thread(
                    _http_json,
                    f"{base_url}/profiles/{pid}/sessions",
                    "POST",
                    {"language_mode": "hinglish", "interaction_mode": "live_voice"},
                )
                self.assertEqual(st_s, 201)
                sid = sess["id"]

                # 1. Connect WS with action="greeting", immediately barge-in on Turn 0 greeting (0 words)
                ws1 = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
                try:
                    await ws1.send_json(
                        {
                            "type": "session.start",
                            "profile_id": pid,
                            "action": "greeting",
                            "provider": "local",
                        }
                    )
                    await ws1.recv_until(
                        lambda m, _all: m.get("type") == "assistant.speak", timeout=4.0
                    )
                    # Immediate barge-in before or during greeting playback
                    await ws1.send_json({"type": "barge_in", "reason": "turn0_interrupt"})
                    await ws1.recv_until(
                        lambda m, _all: m.get("type") == "live.state" and m.get("state") == "listening",
                        timeout=4.0,
                    )

                    # 2. Send 10 binary PCM chunks (50fps simulation) + interim/final captions + input.commit
                    pcm_chunk = _make_pcm16_samples(duration_ms=40)
                    for _ in range(10):
                        await ws1.send_bytes(pcm_chunk)
                    await ws1.send_json(
                        {"type": "user.transcript", "text": "Nani ke", "is_final": False}
                    )
                    await ws1.send_json(
                        {
                            "type": "user.transcript",
                            "text": "Nani ke ghar Lucknow mein khelte the.",
                            "is_final": True,
                        }
                    )
                    await ws1.send_json({"type": "input.commit"})
                    committed_evs = await ws1.recv_until(
                        lambda m, _all: m.get("type") == "turn.committed", timeout=6.0
                    )
                    self.assertTrue(any(e.get("type") == "turn.committed" for e in committed_evs))

                    # 3. Send text.input and barge_in mid-reply
                    await ws1.send_json(
                        {"type": "text.input", "text": "1990 mein school ke din yaad aate hain."}
                    )
                    await ws1.recv_until(
                        lambda m, _all: m.get("type") == "assistant.speak", timeout=4.0
                    )
                    await ws1.send_json({"type": "barge_in", "reason": "user_spoke"})
                    await ws1.recv_until(
                        lambda m, _all: m.get("type") == "live.state" and m.get("state") == "listening",
                        timeout=4.0,
                    )

                    # 4. Queue interim caption and disconnect abruptly (tests finally: bounded flush)
                    await ws1.send_json(
                        {"type": "user.transcript", "text": "Abrupt disconnect caption", "is_final": False}
                    )
                finally:
                    await ws1.close(abrupt=True)

                # Poll briefly for handle_websocket finally: bounded flush completion
                deadline = time.monotonic() + 3.0
                ws1_logs = []
                while time.monotonic() < deadline:
                    st_l, res_l, _ = await asyncio.to_thread(
                        _http_json,
                        f"{base_url}/sessions/{sid}/transcript-logs?limit=500",
                    )
                    self.assertEqual(st_l, 200)
                    ws1_logs = res_l["logs"]
                    if any(lg["raw_text"] == "Abrupt disconnect caption" for lg in ws1_logs):
                        break
                    await asyncio.sleep(0.05)

                event_types = [lg["event_type"] for lg in ws1_logs]
                self.assertIn("session.greeting", event_types)
                self.assertIn("ws.user_caption_interim", event_types)
                self.assertIn("ws.user_caption_final", event_types)
                self.assertIn("ws.input_commit", event_types)
                self.assertIn("ws.text_input", event_types)
                self.assertIn("ws.assistant_speak", event_types)
                self.assertGreaterEqual(event_types.count("ws.assistant_interrupted"), 2)
                self.assertTrue(
                    any(lg["raw_text"] == "Abrupt disconnect caption" and not lg["is_final"] for lg in ws1_logs)
                )

                # INV-7: ZERO binary PCM or audio.output.delta rows in transcript_logs
                self.assertFalse(
                    any(
                        "audio.output.delta" in lg["event_type"]
                        or "pcm" in lg["event_type"].lower()
                        for lg in ws1_logs
                    )
                )

                # 5. Cloud WS relay via LiveUpstreamTransport spy (OpenAI)
                oai_conn = _QueueUpstreamConnection(
                    initial_frames=[{"type": "session.created"}]
                )
                app.state.container.live_session.transport = _SpyUpstreamTransport(oai_conn)
                ws_cloud = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
                try:
                    await ws_cloud.send_json(
                        {
                            "type": "session.start",
                            "profile_id": pid,
                            "action": "listen",
                            "provider": "openai",
                            "ephemeral_api_key": "sk-live-ws-test-9999",
                        }
                    )
                    await ws_cloud.recv_until(
                        lambda m, _all: m.get("type") == "live.state" and m.get("state") == "listening",
                        timeout=4.0,
                    )
                    audio_24k = base64.b64encode(b"\x01\x00" * 480).decode("ascii")
                    oai_conn.push(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "transcript": "Cloud voice yaad",
                        }
                    )
                    oai_conn.push({"type": "response.created", "response": {"id": "cloud_r1"}})
                    oai_conn.push({"type": "response.output_audio.delta", "delta": audio_24k})
                    oai_conn.push(
                        {
                            "type": "response.output_audio_transcript.delta",
                            "delta": "Bahut achha ",
                        }
                    )
                    oai_conn.push(
                        {
                            "type": "response.output_audio_transcript.done",
                            "transcript": "Bahut achha kissa sunaya aapne.",
                        }
                    )
                    oai_conn.push(
                        {
                            "type": "response.done",
                            "response": {"id": "cloud_r1", "status": "completed"},
                        }
                    )
                    await ws_cloud.recv_until(
                        lambda m, _all: m.get("type") == "turn.committed", timeout=5.0
                    )
                finally:
                    await ws_cloud.close()

                # 6. Concurrent REST + WS pause/resume & write stress without 'database is locked'
                ws_stress = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
                try:
                    await ws_stress.send_json(
                        {
                            "type": "session.start",
                            "profile_id": pid,
                            "action": "listen",
                            "provider": "local",
                        }
                    )
                    await ws_stress.recv_until(
                        lambda m, _all: m.get("type") == "live.state" and m.get("state") == "listening",
                        timeout=4.0,
                    )

                    async def _ws_send_loop() -> None:
                        for i in range(4):
                            await ws_stress.send_json(
                                {"type": "user.transcript", "text": f"WS stress caption {i}", "is_final": True}
                            )
                            await asyncio.sleep(0.02)

                    def _rest_turns() -> list[int]:
                        codes: list[int] = []
                        for i in range(4):
                            code, _, _ = _http_json(
                                f"{base_url}/sessions/{sid}/turns",
                                "POST",
                                {"user_text": f"REST stress turn {i} in Jaipur"},
                            )
                            codes.append(code)
                        return codes

                    _, rest_codes = await asyncio.gather(
                        _ws_send_loop(),
                        asyncio.to_thread(_rest_turns),
                    )
                    self.assertTrue(all(c == 201 for c in rest_codes), f"Unexpected REST codes: {rest_codes}")
                finally:
                    await ws_stress.close()

                # Final integrity assertions across entire session
                st_fin, fin_data, _ = await asyncio.to_thread(
                    _http_json, f"{base_url}/profiles/{pid}/transcript-logs?limit=1000"
                )
                self.assertEqual(st_fin, 200)
                all_logs = fin_data["logs"]
                self.assertEqual([x["seq"] for x in all_logs], list(range(1, len(all_logs) + 1)))
                sess_only = [x for x in all_logs if x["session_id"] == sid]
                self.assertEqual(
                    [x["session_seq"] for x in sess_only],
                    list(range(1, len(sess_only) + 1)),
                )
                self.assertFalse(
                    any("audio.output.delta" in x["event_type"] for x in all_logs)
                )

        asyncio.run(_scenario())


class TestMemoryBookProvenanceAndEndpoints(unittest.TestCase):
    """REQ-4, REQ-5, INV-6, AC-2 tests for Memory, Book, Exports & 6 Provenance Endpoints."""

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
        self.logs = TranscriptLogService(self.cfg, self.language)
        self.memory = MemoryService(self.cfg, self.language, transcript_logs=self.logs)
        self.biographer = BiographerEngine(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
            transcript_logs=self.logs,
        )
        self.book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
            transcript_logs=self.logs,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _save_webm(self, profile_id: str, tag: bytes = b"book-audio") -> str:
        return self.audio.save_upload(
            profile_id=profile_id,
            filename="feedback.webm",
            content_type="audio/webm",
            data=_make_webm_bytes(tag),
            duration_ms=1100,
        ).id

    def test_memory_crud_promoted_open_thread_and_zero_orphans_on_delete(self) -> None:
        prof = self.store.create_profile(ProfileCreate(display_name="Radha"))

        # Session 1 creates active entities + open_thread ("Nani — Lucknow")
        s1 = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        t1 = self.biographer.submit_turn(
            s1.id,
            TurnCreate(user_text="Bachpan mein Lucknow mein Nani ke ghar aam khate the."),
        )
        threads = self.memory.list_memories(prof.id, item_type="open_thread")
        self.assertTrue(threads)
        thread_id = threads[0].id

        # Session 2 prompts that open_thread; substantive user reply promotes it active->explored + provenance
        s2 = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        with closing(get_connection(self.cfg.db_path)) as conn:
            s2_targets = json.loads(
                conn.execute(
                    "SELECT target_thread_ids_json FROM sessions WHERE id = ?",
                    (s2.id,),
                ).fetchone()["target_thread_ids_json"]
            )
        self.assertIn(thread_id, s2_targets)
        t2 = self.biographer.submit_turn(
            s2.id,
            TurnCreate(user_text="Haan Nani subah bagiche mein kheer banati thin aur hum sab khush rehte the."),
        )
        updated_thread = [
            m for m in self.memory.list_memories(prof.id, item_type="open_thread") if m.id == thread_id
        ][0]
        self.assertEqual(updated_thread.status, "explored")

        thread_prov = self.logs.get_memory_provenance(prof.id, thread_id)
        prov_sessions = {src.session_id for src in thread_prov.sources}
        self.assertIn(s1.id, prov_sessions)
        self.assertIn(s2.id, prov_sessions)
        self.assertTrue(any(src.turn_id == t2.user_turn.id for src in thread_prov.sources))

        # Manual create -> update -> delete memory item & verify zero orphaned provenance_links
        manual = self.memory.create_memory(
            prof.id,
            MemoryItemCreate(
                item_type="place",
                label="Kashi Ghat",
                era="bachpan",
                emotional_valence="warm",
            ),
        )
        m_prov = self.logs.get_memory_provenance(prof.id, manual.id)
        self.assertEqual(len(m_prov.sources), 1)
        self.assertEqual(m_prov.sources[0].source_kind, "manual")
        self.assertIsNotNone(m_prov.sources[0].transcript_log_id)

        self.memory.update_memory(
            prof.id,
            manual.id,
            MemoryItemUpdate(label="Varanasi Kashi Ghat", status="explored"),
        )
        self.memory.delete_memory(prof.id, manual.id)

        with closing(get_connection(self.cfg.db_path)) as conn:
            orphans = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM provenance_links
                WHERE profile_id = ? AND target_type = 'memory_item' AND target_id = ?
                """,
                (prof.id, manual.id),
            ).fetchone()["cnt"]
        self.assertEqual(int(orphans), 0)

        ev_types = [lg.event_type for lg in self.logs.list_logs(prof.id).logs]
        self.assertIn("memory.created", ev_types)
        self.assertIn("memory.updated", ev_types)
        self.assertIn("memory.deleted", ev_types)
        _ = t1

    def test_book_compile_expand_alignment_cloud_stt_attribution_restore_and_export(self) -> None:
        prof = self.store.create_profile(
            ProfileCreate(display_name="Harish", preferred_language="hinglish")
        )
        s1 = self.biographer.create_session(prof.id, SessionCreate(language_mode="hinglish"))
        t1 = self.biographer.submit_turn(
            s1.id,
            TurnCreate(user_text="Bachpan mein Nani ke ghar aam khate the aur bagiche mein khelte the."),
        )
        t2 = self.biographer.submit_turn(
            s1.id,
            TurnCreate(user_text="Bachpan mein 1994 mein Shimla gaye the aur barf dekhi thi."),
        )

        compiled = self.book.compile_book(prof.id, BookCompileRequest())
        ch_id = compiled.chapters[0].id
        v1 = self.book.get_chapter_detail(ch_id)
        self.assertGreater(v1.provenance_count, 0)

        v1_paras = [p for p in unicodedata.normalize("NFC", v1.revision.content).split("\n\n") if p.strip()]
        v1_prov = self.logs.get_chapter_provenance(ch_id, version=1)
        self.assertEqual(len(v1_prov.paragraphs), len(v1_paras))
        # Paragraph 0 is template intro -> empty sources; Paragraphs 1+ trace to turns
        self.assertEqual(v1_prov.paragraphs[0].sources, [])
        self.assertTrue(any(s.turn_id == t1.user_turn.id for s in v1_prov.paragraphs[1].sources))
        self.assertTrue(any(s.turn_id == t2.user_turn.id for s in v1_prov.paragraphs[2].sources))

        # Annotation create + update + local expand with correct_fact + new paragraph
        q_year = "1994"
        y_start = v1.revision.content.index(q_year)
        ann_fact = self.book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=v1.revision.id,
                start_offset=y_start,
                end_offset=y_start + len(q_year),
                selected_quote=q_year,
                intent="correct_fact",
                note_text="1995",
            ),
        )
        ann_fact = self.book.update_annotation(
            ann_fact.id,
            AnnotationUpdate(note_text="1995"),
        )
        v2 = self.book.expand_chapter(
            ch_id,
            ChapterExpandRequest(
                expected_version=1,
                annotation_ids=[ann_fact.id],
                custom_instruction="Shimla mein Mall Road par chai bhi pi thi.",
            ),
        )
        v2_prov = self.logs.get_chapter_provenance(ch_id, version=2)
        # Paragraph 2 ("1994" -> "1995") MUST preserve original t2 interview provenance AND carry annotation/expand provenance
        p2_kinds = {src.source_kind for src in v2_prov.paragraphs[2].sources}
        self.assertTrue(any(src.turn_id == t2.user_turn.id for src in v2_prov.paragraphs[2].sources))
        self.assertIn("annotation", p2_kinds)
        # Inserted final paragraph carries transcript_log provenance
        self.assertTrue(v2_prov.paragraphs[-1].sources)

        # Cloud OpenAI expand_chapter STT attribution (DP-3):
        # Case A: payload.audio_id + extra annotation audio -> result.transcript_text goes to payload.audio_id (annotation_id=None)
        req_audio = self._save_webm(prof.id, b"chapter-req-audio")
        ann_audio_0 = self._save_webm(prof.id, b"ann-audio-0")
        ann_audio_1 = self._save_webm(prof.id, b"ann-audio-1")

        q_nani = "Nani ke ghar"
        n_idx = v2.revision.content.index(q_nani)
        ann_a0 = self.book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=v2.revision.id,
                start_offset=n_idx,
                end_offset=n_idx + len(q_nani),
                selected_quote=q_nani,
                intent="add_detail",
                note_text="",
                audio_id=ann_audio_0,
            ),
        )
        q_barf = "barf dekhi thi"
        b_idx = v2.revision.content.index(q_barf)
        ann_a1 = self.book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=v2.revision.id,
                start_offset=b_idx,
                end_offset=b_idx + len(q_barf),
                selected_quote=q_barf,
                intent="add_detail",
                note_text="",
                audio_id=ann_audio_1,
            ),
        )

        http_calls: list[str] = []

        def _oai_book_transport(req: urllib.request.Request, timeout: float = 25.0):
            del timeout
            http_calls.append(req.full_url)
            if req.full_url.endswith("/v1/audio/transcriptions"):
                # Distinguish extra annotation audio vs primary chapter audio via call order
                tx_text = (
                    "Annotation audio transcript detail"
                    if len(http_calls) == 1
                    else "Chapter payload audio transcript detail"
                )
                return _FakeHttpResponse(200, {"text": tx_text, "language": "hi"})
            updated_prose = v2.revision.content + "\n\nNani ke aangan mein shaam ko kahaniyan sunte the."
            return _FakeHttpResponse(
                200,
                {"choices": [{"message": {"content": updated_prose}}]},
            )

        spy_client = LLMProviderClient(self.cfg, transport=_oai_book_transport)
        cloud_book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=spy_client,
            memory=self.memory,
            transcript_logs=self.logs,
        )

        v3 = cloud_book.expand_chapter(
            ch_id,
            ChapterExpandRequest(
                expected_version=2,
                annotation_ids=[ann_a0.id],
                audio_id=req_audio,
            ),
            ephemeral_provider="openai",
            ephemeral_api_key="sk-book-cloud-test-123456",
        )
        self.assertEqual(v3.chapter.current_version, 3)
        # 1 transcribe_audio for ann_a0 + 1 generate_reply (which internally transcribes req_audio once + completions once) = 3 HTTP calls, zero duplicate STT
        self.assertEqual(len(http_calls), 3)

        tx_logs_a = self.logs.list_logs(prof.id, event_type="book.audio_transcribed").logs
        by_audio = {lg.audio_id: lg for lg in tx_logs_a}
        self.assertEqual(by_audio[ann_audio_0].annotation_id, ann_a0.id)
        self.assertEqual(by_audio[ann_audio_0].raw_text, "Annotation audio transcript detail")
        self.assertIsNone(by_audio[ann_audio_0].session_id)
        self.assertIsNone(by_audio[ann_audio_0].session_offset_ms)

        self.assertIsNone(by_audio[req_audio].annotation_id)
        self.assertEqual(by_audio[req_audio].raw_text, "Chapter payload audio transcript detail")
        self.assertIsNone(by_audio[req_audio].session_id)
        self.assertIsNone(by_audio[req_audio].session_offset_ms)

        # Case B: payload.audio_id is None, ann_a1_b present -> result.transcript_text attributed to ann_a1_b
        ann_a1_b = self.book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=v3.revision.id,
                start_offset=v3.revision.content.index("Shimla"),
                end_offset=v3.revision.content.index("Shimla") + 6,
                selected_quote="Shimla",
                intent="expand",
                note_text="",
                audio_id=ann_audio_1,
            ),
        )
        ann_only_tx_calls: list[str] = []

        def _oai_ann_primary_only(req: urllib.request.Request, timeout: float = 25.0):
            del timeout
            ann_only_tx_calls.append(req.full_url)
            if req.full_url.endswith("/v1/audio/transcriptions"):
                return _FakeHttpResponse(200, {"text": "Primary annotation audio transcript"})
            return _FakeHttpResponse(
                200,
                {"choices": [{"message": {"content": v3.revision.content + "\n\nShimla ki thandi hawa yaad aati hai."}}]},
            )

        ann_only_book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=LLMProviderClient(self.cfg, transport=_oai_ann_primary_only),
            memory=self.memory,
            transcript_logs=self.logs,
        )
        v4_ann = ann_only_book.expand_chapter(
            ch_id,
            ChapterExpandRequest(
                expected_version=3,
                annotation_ids=[ann_a1_b.id],
            ),
            ephemeral_provider="openai",
            ephemeral_api_key="sk-book-ann-only-123456",
        )
        self.assertEqual(v4_ann.chapter.current_version, 4)
        self.assertEqual(len(ann_only_tx_calls), 2)  # transcribe_audio once + completions once
        ann1_b_logs = [
            lg
            for lg in self.logs.list_logs(prof.id, event_type="book.audio_transcribed").logs
            if lg.annotation_id == ann_a1_b.id
        ]
        self.assertEqual(len(ann1_b_logs), 1)
        self.assertEqual(ann1_b_logs[0].audio_id, ann_audio_1)
        self.assertEqual(ann1_b_logs[0].raw_text, "Primary annotation audio transcript")

        # Case C: STT succeeds then generate_reply fails 502 -> book.audio_transcribed saved with failed_expand!
        ann_a1_502 = self.book.create_annotation(
            ch_id,
            AnnotationCreate(
                chapter_revision_id=v4_ann.revision.id,
                start_offset=v4_ann.revision.content.index("Shimla"),
                end_offset=v4_ann.revision.content.index("Shimla") + 6,
                selected_quote="Shimla",
                intent="expand",
                note_text="",
                audio_id=ann_audio_1,
            ),
        )

        def _oai_stt_then_502(req: urllib.request.Request, timeout: float = 25.0):
            del timeout
            if req.full_url.endswith("/v1/audio/transcriptions"):
                return _FakeHttpResponse(200, {"text": "Saved before 502 error"})
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, None)  # type: ignore[arg-type]

        err_book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=LLMProviderClient(self.cfg, transport=_oai_stt_then_502),
            memory=self.memory,
            transcript_logs=self.logs,
        )
        req_audio_502 = self._save_webm(prof.id, b"req-502")
        with self.assertRaises(BiographerAppError) as ctx_502:
            err_book.expand_chapter(
                ch_id,
                ChapterExpandRequest(
                    expected_version=4,
                    annotation_ids=[ann_a1_502.id],
                    audio_id=req_audio_502,
                ),
                ephemeral_provider="openai",
                ephemeral_api_key="sk-book-502-key-123456",
            )
        self.assertEqual(ctx_502.exception.status_code, 502)
        failed_tx = [
            lg for lg in self.logs.list_logs(prof.id, event_type="book.audio_transcribed").logs
            if lg.annotation_id == ann_a1_502.id
        ]
        self.assertTrue(any(lg.raw_text == "Saved before 502 error" and lg.metadata.get("status") == "failed_expand" for lg in failed_tx))

        # Case D: STT + generate_reply succeed, then concurrent expand causes Phase 2 409 -> book.audio_transcribed STILL saved!
        req_audio_409 = self._save_webm(prof.id, b"req-409")
        raced = {"done": False}

        def _oai_stt_for_409(req: urllib.request.Request, timeout: float = 25.0):
            del timeout
            if req.full_url.endswith("/v1/audio/transcriptions"):
                return _FakeHttpResponse(200, {"text": "Saved before 409 conflict"})
            if not raced["done"]:
                raced["done"] = True
                self.book.expand_chapter(
                    ch_id,
                    ChapterExpandRequest(
                        expected_version=4,
                        custom_instruction="Concurrent update winning v5",
                    ),
                )
            return _FakeHttpResponse(
                200,
                {"choices": [{"message": {"content": v4_ann.revision.content + "\n\nExtra line."}}]},
            )

        conflict_book = BookService(
            config=self.cfg,
            store=self.store,
            language=self.language,
            llm_client=LLMProviderClient(self.cfg, transport=_oai_stt_for_409),
            memory=self.memory,
            transcript_logs=self.logs,
        )
        with self.assertRaises(BiographerAppError) as ctx_409:
            conflict_book.expand_chapter(
                ch_id,
                ChapterExpandRequest(
                    expected_version=4,  # valid in Phase 1, stale in Phase 2 after concurrent v5!
                    audio_id=req_audio_409,
                ),
                ephemeral_provider="openai",
                ephemeral_api_key="sk-book-409-key-123456",
            )
        self.assertEqual(ctx_409.exception.status_code, 409)
        tx_409 = [
            lg for lg in self.logs.list_logs(prof.id, event_type="book.audio_transcribed").logs
            if lg.audio_id == req_audio_409
        ]
        self.assertEqual(len(tx_409), 1)
        self.assertEqual(tx_409[0].raw_text, "Saved before 409 conflict")

        # Restore revision v1 -> creates v6 & logs book.restore & preserves v1 provenance
        v6 = self.book.restore_revision(
            ch_id,
            1,
            ChapterRestoreRequest(expected_version=5, reason="Revert to clean v1"),
        )
        self.assertEqual(v6.chapter.current_version, 6)
        v6_prov = self.logs.get_chapter_provenance(ch_id, version=6)
        self.assertTrue(any(s.turn_id == t1.user_turn.id for s in v6_prov.paragraphs[1].sources))

        # Export Book JSON & Markdown include provenance and scrub secrets
        exp_json = self.book.export_book(prof.id, fmt="json")
        parsed_export = json.loads(exp_json.content)
        self.assertIn("provenance", parsed_export)
        self.assertIn("summary", parsed_export["provenance"])
        self.assertIn(ch_id, parsed_export["provenance"]["chapters"])

        exp_md = self.book.export_book(prof.id, fmt="markdown")
        self.assertIn("## Provenance & Source Logs", exp_md.content)
        self.assertIn(t1.user_turn.id, exp_md.content)
        self.assertNotIn("sk-book-cloud-test", exp_md.content)

    def test_all_six_provenance_api_endpoints_cross_profile_404_and_legacy_fallback(self) -> None:
        with _running_server(self.cfg) as (_port, base_url, _app):
            _, prof_a, _ = _http_json(
                f"{base_url}/profiles",
                "POST",
                {"display_name": "EndpointOwner", "preferred_language": "hinglish"},
            )
            _, prof_b, _ = _http_json(
                f"{base_url}/profiles",
                "POST",
                {"display_name": "OtherOwner", "preferred_language": "hinglish"},
            )
            pid_a = prof_a["id"]
            pid_b = prof_b["id"]

            _, sess_a, _ = _http_json(
                f"{base_url}/profiles/{pid_a}/sessions",
                "POST",
                {"language_mode": "hinglish"},
            )
            sid_a = sess_a["id"]
            _, turn_pair, _ = _http_json(
                f"{base_url}/sessions/{sid_a}/turns",
                "POST",
                {"user_text": "Bachpan mein Lucknow mein Nani ke ghar aam khate the. AIzaSySecretToken123456"},
            )
            _, mems_a, _ = _http_json(f"{base_url}/profiles/{pid_a}/memory")
            self.assertTrue(mems_a["items"])
            mem_id = mems_a["items"][0]["id"]

            _, compiled, _ = _http_json(
                f"{base_url}/profiles/{pid_a}/book/compile",
                "POST",
                {},
            )
            ch_id = compiled["chapters"][0]["id"]

            # 1. GET /profiles/{id}/transcript-logs (filters + pagination + total_count + redaction)
            st1, res1, _ = _http_json(
                f"{base_url}/profiles/{pid_a}/transcript-logs?speaker=user&event_type=turn.user&q=Lucknow&limit=1&offset=0"
            )
            self.assertEqual(st1, 200)
            self.assertEqual(res1["total_count"], 1)
            self.assertEqual(len(res1["logs"]), 1)
            self.assertNotIn("AIzaSySecretToken123456", res1["logs"][0]["raw_text"])

            # 2. GET /sessions/{id}/transcript-logs + cross-profile 404
            st2, res2, _ = _http_json(f"{base_url}/sessions/{sid_a}/transcript-logs")
            self.assertEqual(st2, 200)
            self.assertGreaterEqual(res2["total_count"], 3)
            st2_x, _, _ = _http_json(f"{base_url}/sessions/{sid_a}/transcript-logs?profile_id={pid_b}")
            self.assertEqual(st2_x, 404)

            # 3. GET /profiles/{id}/transcript-logs/export (jsonl & json + headers)
            st3_jl, hdr_jl, body_jl = _http_request(
                f"{base_url}/profiles/{pid_a}/transcript-logs/export?format=jsonl&include_interim=false"
            )
            self.assertEqual(st3_jl, 200)
            self.assertIn("application/x-ndjson", hdr_jl.get("content-type", ""))
            self.assertIn("attachment; filename=", hdr_jl.get("content-disposition", ""))
            self.assertEqual(hdr_jl.get("x-content-type-options"), "nosniff")
            self.assertNotIn(b"AIzaSySecretToken123456", body_jl)
            lines = [json.loads(ln) for ln in body_jl.decode("utf-8").splitlines() if ln.strip()]
            self.assertTrue(all(ln["is_final"] is True for ln in lines))

            st3_j, hdr_j, body_j = _http_request(
                f"{base_url}/profiles/{pid_a}/transcript-logs/export?format=json"
            )
            self.assertEqual(st3_j, 200)
            self.assertIn("application/json", hdr_j.get("content-type", ""))
            self.assertEqual(hdr_j.get("x-content-type-options"), "nosniff")
            parsed_j = json.loads(body_j.decode("utf-8"))
            self.assertEqual(parsed_j["profile_id"], pid_a)

            # 4. GET /profiles/{id}/memory/{item_id}/provenance + cross-profile 404
            st4, res4, _ = _http_json(f"{base_url}/profiles/{pid_a}/memory/{mem_id}/provenance")
            self.assertEqual(st4, 200)
            self.assertTrue(res4["sources"])
            st4_x, _, _ = _http_json(f"{base_url}/profiles/{pid_b}/memory/{mem_id}/provenance")
            self.assertEqual(st4_x, 404)

            # 5. GET /chapters/{id}/provenance + cross-profile 404
            st5, res5, _ = _http_json(f"{base_url}/chapters/{ch_id}/provenance?version=1")
            self.assertEqual(st5, 200)
            self.assertGreater(res5["total_links"], 0)
            self.assertTrue(res5["story_entry_sources"])
            st5_x, _, _ = _http_json(f"{base_url}/chapters/{ch_id}/provenance?profile_id={pid_b}")
            self.assertEqual(st5_x, 404)

            # 6. GET /profiles/{id}/provenance
            st6, res6, _ = _http_json(f"{base_url}/profiles/{pid_a}/provenance")
            self.assertEqual(st6, 200)
            self.assertGreater(res6["transcript_log_count"], 0)
            self.assertGreater(res6["provenance_link_count"], 0)
            self.assertGreater(res6["memory_items_with_provenance"], 0)

            # Pre-migration legacy DB (transcript_log_id IS NULL / no provenance_links rows) fallback resolution
            legacy_pid = str(uuid.uuid4())
            legacy_sid = str(uuid.uuid4())
            legacy_tid = str(uuid.uuid4())
            legacy_mem_id = str(uuid.uuid4())
            legacy_ch_id = str(uuid.uuid4())
            legacy_rev1_id = str(uuid.uuid4())
            legacy_rev2_id = str(uuid.uuid4())
            legacy_se_id = str(uuid.uuid4())
            legacy_ann_id = str(uuid.uuid4())
            now = _utc_now()
            with closing(get_connection(self.cfg.db_path)) as conn:
                with begin_immediate(conn):
                    conn.execute(
                        "INSERT INTO profiles (id, display_name, preferred_language, bio_note, created_at, updated_at) VALUES (?, 'LegacyUser', 'hinglish', '', ?, ?)",
                        (legacy_pid, now, now),
                    )
                    conn.execute(
                        "INSERT INTO settings (profile_id, provider, updated_at) VALUES (?, 'local', ?)",
                        (legacy_pid, now),
                    )
                    conn.execute(
                        "INSERT INTO sessions (id, profile_id, session_number, title, language_mode, status, created_at, updated_at) VALUES (?, ?, 1, 'Legacy S1', 'hinglish', 'active', ?, ?)",
                        (legacy_sid, legacy_pid, now, now),
                    )
                    conn.execute(
                        "INSERT INTO turns (id, session_id, profile_id, turn_index, role, text, script_mode, affect_tag, transcript_status, engine_used, provider, tts_hints_json, created_at) VALUES (?, ?, ?, 0, 'user', 'Purani kahaani', 'hinglish', 'nostalgia_warm', 'none', 'local', 'local', '{}', ?)",
                        (legacy_tid, legacy_sid, legacy_pid, now),
                    )
                    conn.execute(
                        "INSERT INTO memory_items (id, profile_id, item_type, canonical_key, label, last_prompted_session_id, created_at, updated_at) VALUES (?, ?, 'person', 'dada', 'Dada', ?, ?, ?)",
                        (legacy_mem_id, legacy_pid, legacy_sid, now, now),
                    )
                    conn.execute(
                        "INSERT INTO chapters (id, profile_id, slug, title, era, current_version, current_revision_id, created_at, updated_at) VALUES (?, ?, 'bachpan-roots', 'Bachpan', 'bachpan', 2, ?, ?, ?)",
                        (legacy_ch_id, legacy_pid, legacy_rev2_id, now, now),
                    )
                    conn.execute(
                        "INSERT INTO chapter_revisions (id, chapter_id, profile_id, version, parent_revision_id, content, change_summary, engine_used, created_at) VALUES (?, ?, ?, 1, NULL, 'Purani kahaani.', 'init', 'local', ?)",
                        (legacy_rev1_id, legacy_ch_id, legacy_pid, now),
                    )
                    conn.execute(
                        "INSERT INTO chapter_revisions (id, chapter_id, profile_id, version, parent_revision_id, content, change_summary, engine_used, created_at) VALUES (?, ?, ?, 2, ?, 'Purani kahaani aur detail.', 'expand', 'local', ?)",
                        (legacy_rev2_id, legacy_ch_id, legacy_pid, legacy_rev1_id, now),
                    )
                    conn.execute(
                        "INSERT INTO story_entries (id, profile_id, chapter_id, source_turn_id, era, title, narrative_text, search_aliases, created_at, updated_at) VALUES (?, ?, ?, ?, 'bachpan', 'Dada', 'Purani kahaani.', 'dada', ?, ?)",
                        (legacy_se_id, legacy_pid, legacy_ch_id, legacy_tid, now, now),
                    )
                    conn.execute(
                        "INSERT INTO annotations (id, chapter_id, chapter_revision_id, profile_id, start_offset, end_offset, selected_quote, intent, note_text, status, created_at, updated_at) VALUES (?, ?, ?, ?, 0, 6, 'Purani', 'expand', 'Aur detail', 'applied', ?, ?)",
                        (legacy_ann_id, legacy_ch_id, legacy_rev1_id, legacy_pid, now, now),
                    )

            st_lm, res_lm, _ = _http_json(
                f"{base_url}/profiles/{legacy_pid}/memory/{legacy_mem_id}/provenance"
            )
            self.assertEqual(st_lm, 200)
            self.assertEqual(len(res_lm["sources"]), 1)
            self.assertEqual(res_lm["sources"][0]["source_kind"], "legacy_session")
            self.assertIsNone(res_lm["sources"][0]["transcript_log_id"])

            st_lc, res_lc, _ = _http_json(f"{base_url}/chapters/{legacy_ch_id}/provenance")
            self.assertEqual(st_lc, 200)
            self.assertEqual(len(res_lc["revision_sources"]), 1)
            self.assertEqual(res_lc["revision_sources"][0]["annotation_id"], legacy_ann_id)
            self.assertIsNone(res_lc["revision_sources"][0]["transcript_log_id"])
            self.assertEqual(len(res_lc["story_entry_sources"]), 1)
            self.assertEqual(res_lc["story_entry_sources"][0]["turn_id"], legacy_tid)
            self.assertIsNone(res_lc["story_entry_sources"][0]["transcript_log_id"])
            _ = turn_pair


if __name__ == "__main__":
    unittest.main()
