"""Real Uvicorn WebSocket, barge-in fencing, IDOR, WAV capture, and cloud relay tests for M3-live-session."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Iterable
from contextlib import contextmanager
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
from app.main import create_app
from app.schemas.api import BiographerAppError, MemoryItemCreate


def _make_pcm16_samples(duration_ms: int = 400, sample_rate: int = 16000, amp: int = 4000) -> bytes:
    num_samples = int(sample_rate * duration_ms / 1000)
    # Generate a simple 300Hz triangle/step wave (valid 16-bit signed LE mono PCM)
    samples = bytearray()
    for idx in range(num_samples):
        val = amp if (idx // 26) % 2 == 0 else -amp
        samples.extend(struct.pack("<h", val))
    return bytes(samples)


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any] | None]:
    data = None
    req_headers: dict[str, str] = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, (json.loads(raw) if raw else None)


def _http_bytes(url: str) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, headers, resp.read()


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


class _RealWsTestClient:
    """Real TCP + wsproto WebSocket test client for live Uvicorn integration tests."""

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
        self.close_reason: str | None = None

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
                if rejected_status is not None:
                    break
                raise OSError("Server closed before WS accept.")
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
                raise RuntimeError(
                    f"WS rejected HTTP {rejected_status}: {b''.join(reject_chunks).decode('utf-8', errors='replace')}"
                )

        return cls(reader, writer, ws_conn, initial_events)

    async def send_json(self, payload: dict[str, Any]) -> None:
        frame = self._ws.send(TextMessage(data=json.dumps(payload)))
        self._writer.write(frame)
        await self._writer.drain()

    async def send_raw_text(self, text: str) -> None:
        frame = self._ws.send(TextMessage(data=text))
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
                    self.close_reason = ev.reason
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
                raise TimeoutError("Timed out waiting for WS server event.")
            chunk = await asyncio.wait_for(self._reader.read(65536), timeout=remaining)
            if not chunk:
                self.closed = True
                return None
            self._ws.receive_data(chunk)
            self._events.extend(self._ws.events())

    async def recv_until(
        self,
        predicate,
        *,
        timeout: float = 6.0,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for WS condition; got types={[m.get('type') for m in collected]}"
                )
            msg = await self.recv_event(timeout=remaining)
            if msg is None:
                return collected
            collected.append(msg)
            if predicate(msg, collected):
                return collected

    async def wait_for_close(self, timeout: float = 5.0) -> tuple[int | None, list[dict[str, Any]]]:
        msgs: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not self.closed:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for WS close.")
            msg = await self.recv_event(timeout=remaining)
            if msg is None:
                break
            msgs.append(msg)
        return self.close_code, msgs

    async def close(self) -> None:
        if not self.closed:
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


class _QueueUpstreamConnection:
    """Thread-safe cross-loop LiveUpstreamConnection boundary spy."""

    def __init__(self, initial_frames: list[dict[str, Any]] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._sent_cv = threading.Condition(self._lock)
        self._pending: list[dict[str, Any] | BaseException | None] = list(
            initial_frames or []
        )
        self._upstream_loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[dict[str, Any] | BaseException | None] | None = None
        self.closed = False

    def push(self, frame: dict[str, Any] | BaseException | None) -> None:
        with self._lock:
            if (
                self._queue is not None
                and self._upstream_loop is not None
                and not self._upstream_loop.is_closed()
            ):
                self._upstream_loop.call_soon_threadsafe(self._queue.put_nowait, frame)
            else:
                self._pending.append(frame)

    def _wait_sent_sync(self, predicate, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._sent_cv:
            while not any(predicate(item) for item in self.sent):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._sent_cv.wait(timeout=remaining)
            return True

    async def wait_sent(self, predicate, timeout: float = 2.0) -> None:
        ok = await asyncio.to_thread(self._wait_sent_sync, predicate, timeout)
        if not ok:
            raise TimeoutError("Timed out waiting for upstream spy sent frame.")

    async def send_json(self, payload: dict[str, Any]) -> None:
        with self._sent_cv:
            self.sent.append(payload)
            self._sent_cv.notify_all()

    async def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        with self._lock:
            if self._queue is None:
                self._upstream_loop = asyncio.get_running_loop()
                self._queue = asyncio.Queue()
                while self._pending:
                    self._queue.put_nowait(self._pending.pop(0))
            queue = self._queue
        if timeout is not None:
            nxt = await asyncio.wait_for(queue.get(), timeout=timeout)
        else:
            nxt = await queue.get()
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True
        self.push(None)


class _SpyUpstreamTransport:
    """Boundary spy strictly replacing outbound external TLS/WSS provider transport."""

    def __init__(
        self,
        conn: _QueueUpstreamConnection | None = None,
        *,
        connect_error: BaseException | None = None,
    ) -> None:
        self.conn = conn or _QueueUpstreamConnection()
        self.connect_error = connect_error
        self.calls: list[dict[str, Any]] = []

    async def connect(
        self,
        url: str,
        *,
        headers: dict[str, str],
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
        extra_secrets: Iterable[str] = (),
    ) -> _QueueUpstreamConnection:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "connect_timeout": connect_timeout,
                "idle_timeout": idle_timeout,
                "extra_secrets": tuple(extra_secrets),
            }
        )
        if self.connect_error is not None:
            raise self.connect_error
        return self.conn


class _CapturingLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


class TestLiveM3Session(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = AppConfig(
            db_path=root / "test.db",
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
        display_name: str = "Asha",
        preferred_language: str = "hinglish",
    ) -> tuple[str, str]:
        st, prof = _http_json(
            f"{base}/profiles",
            method="POST",
            payload={
                "display_name": display_name,
                "preferred_language": preferred_language,
            },
        )
        assert st == 201 and prof is not None
        pid = prof["id"]
        st, sess = _http_json(
            f"{base}/profiles/{pid}/sessions",
            method="POST",
            payload={},
        )
        assert st == 201 and sess is not None
        return pid, sess["id"]

    async def test_local_greeting_pcm_stream_barge_in_fencing_and_text_turn(self) -> None:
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
                self.assertIsNotNone(ready)
                self.assertEqual(ready["type"], "session.ready")
                self.assertEqual(ready["provider"], "local")
                self.assertEqual(ready["interaction_mode"], "live_audio")
                self.assertEqual(ready["status"], "active")

                # Collect full greeting audio stream (must be >= 800ms across >= 4 chunks)
                greeting_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                speak_ev = next(m for m in greeting_msgs if m["type"] == "assistant.speak")
                greet_rid = speak_ev["response_id"]
                deltas = [m for m in greeting_msgs if m["type"] == "audio.output.delta"]
                self.assertGreaterEqual(len(deltas), 4)
                total_pcm_bytes = sum(len(base64.b64decode(d["data"])) for d in deltas)
                # 24kHz * 2 bytes/sample = 48000 bytes/sec => >= 800ms = >= 38400 bytes
                self.assertGreaterEqual(total_pcm_bytes, 38400)
                self.assertTrue(all(d["response_id"] == greet_rid for d in deltas))
                self.assertTrue(all(d["sample_rate"] == 24000 for d in deltas))
                self.assertIn("audio.output.done", [m["type"] for m in greeting_msgs])

                # INV-5: Turn 0 greeting must NOT be duplicated in SQLite
                _, det0 = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(len(det0["turns"]), 1)
                self.assertEqual(det0["turns"][0]["turn_index"], 0)

                # Ping -> Pong sanity
                await ws.send_json({"type": "ping", "ts": 12345})
                pong = await ws.recv_event()
                self.assertEqual(pong, {"type": "pong", "ts": 12345})

                # Submit text turn and barge in mid-stream after 2 audio chunks
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "1988 mein Lucknow ke purane ghar ki bahut yaad aati hai.",
                    }
                )
                pre_barge = await ws.recv_until(
                    lambda _m, collected: sum(
                        1 for x in collected if x.get("type") == "audio.output.delta"
                    )
                    >= 2,
                    timeout=5.0,
                )
                first_delta = next(x for x in pre_barge if x["type"] == "audio.output.delta")
                rid_1 = first_delta["response_id"]
                self.assertNotEqual(rid_1, greet_rid)

                await ws.send_json(
                    {
                        "type": "barge_in",
                        "response_id": rid_1,
                        "reason": "vad_double_talk",
                    }
                )
                barge_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                interrupted_idx = next(
                    i
                    for i, m in enumerate(barge_msgs)
                    if m.get("type") == "assistant.interrupted"
                )
                interrupted_ev = barge_msgs[interrupted_idx]
                self.assertEqual(interrupted_ev["response_id"], rid_1)
                # INV-7: Zero audio chunks for rid_1 may follow assistant.interrupted
                late_chunks_after = [
                    m
                    for m in barge_msgs[interrupted_idx + 1 :]
                    if m.get("type") in ("audio.output.delta", "audio.output.done")
                    and m.get("response_id") == rid_1
                ]
                self.assertEqual(late_chunks_after, [])

                # Interrupted non-empty local assistant turn is committed with interrupted=True
                committed_ev = next(
                    m for m in barge_msgs if m.get("type") == "turn.committed"
                )
                self.assertTrue(
                    committed_ev["turn_pair"]["assistant_turn"]["tts_hints"].get(
                        "interrupted"
                    )
                )

                # Interrupting turn completes cleanly with fresh response_id
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "1992 mein Pune college hostel mein naye dost mile.",
                    }
                )
                turn2_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                turn2_commit = next(
                    m for m in turn2_msgs if m.get("type") == "turn.committed"
                )
                turn2_deltas = [
                    m for m in turn2_msgs if m.get("type") == "audio.output.delta"
                ]
                self.assertGreaterEqual(len(turn2_deltas), 4)
                self.assertNotEqual(turn2_deltas[0]["response_id"], rid_1)
                self.assertEqual(turn2_commit["turn_pair"]["assistant_turn"]["turn_index"], 4)

                # Verify contiguous turns & extracted memories
                _, det_final = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(
                    [t["turn_index"] for t in det_final["turns"]],
                    [0, 1, 2, 3, 4],
                )
                _, mems = await asyncio.to_thread(_http_json, f"{base}/profiles/{pid}/memory")
                keys = {m["canonical_key"] for m in mems["items"]}
                self.assertTrue(any("lucknow" in k for k in keys))
                self.assertTrue(any("pune" in k for k in keys))
            finally:
                await ws.close()

    async def test_local_audio_wav_capture_short_noise_ignore_and_inv8_honest_transcript(self) -> None:
        with _running_server(self.cfg) as (port, base, _app):
            pid, sid = await asyncio.to_thread(self._create_profile_and_session, base)
            ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "listen",
                        "client_capabilities": {"has_tts_voices": True},
                    }
                )
                ready = await ws.recv_event()
                self.assertEqual(ready["type"], "session.ready")
                st_ev = await ws.recv_event()
                self.assertEqual(st_ev, {"type": "live.state", "state": "listening"})

                # 1. Transient < 320ms noise (100ms = 3200 bytes) must be ignored cleanly
                await ws.send_bytes(_make_pcm16_samples(duration_ms=100))
                await ws.send_json({"type": "input.commit"})
                await ws.send_json({"type": "ping", "ts": 1})
                pong = await ws.recv_event()
                self.assertEqual(pong, {"type": "pong", "ts": 1})

                _, det_after_noise = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(len(det_after_noise["turns"]), 1)

                # 2. Sustained 400ms PCM16 across odd-byte splits WITHOUT caption -> INV-8 transcript_status='none'
                pcm_400 = _make_pcm16_samples(duration_ms=400)
                await ws.send_bytes(pcm_400[:3001])
                await ws.send_bytes(pcm_400[3001:])
                await ws.send_json({"type": "input.commit"})

                msgs_audio_only = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                committed1 = next(
                    m for m in msgs_audio_only if m.get("type") == "turn.committed"
                )
                u1 = committed1["turn_pair"]["user_turn"]
                self.assertEqual(u1["text"], "")
                self.assertEqual(u1["transcript_status"], "none")
                self.assertIsNotNone(u1["audio_id"])

                # Verify stored WAV file via HTTP stream (INV-4 RIFF/WAVE)
                st_wav, wav_headers, wav_bytes = await asyncio.to_thread(
                    _http_bytes, f"{base}/audio/{u1['audio_id']}"
                )
                self.assertEqual(st_wav, 200)
                self.assertEqual(wav_headers["content-type"], "audio/wav")
                self.assertEqual(wav_bytes[:4], b"RIFF")
                self.assertEqual(wav_bytes[8:12], b"WAVE")
                self.assertEqual(len(wav_bytes), 44 + len(pcm_400))

                # 3. Sustained 360ms PCM16 WITH real user.transcript caption -> browser_caption + memories
                await ws.send_bytes(_make_pcm16_samples(duration_ms=360))
                await ws.send_json(
                    {
                        "type": "user.transcript",
                        "text": "Nani ki kheer aur Dilli ki baarish",
                        "is_final": True,
                    }
                )
                await ws.send_json({"type": "input.commit"})
                msgs_captioned = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                committed2 = next(
                    m for m in msgs_captioned if m.get("type") == "turn.committed"
                )
                u2 = committed2["turn_pair"]["user_turn"]
                self.assertEqual(u2["transcript_status"], "browser_caption")
                self.assertIn("Nani", u2["text"])
                self.assertIsNotNone(u2["audio_id"])
                _, mems = await asyncio.to_thread(_http_json, f"{base}/profiles/{pid}/memory")
                self.assertTrue(any("nani" in m["canonical_key"] for m in mems["items"]))
            finally:
                await ws.close()

    async def test_security_query_secret_4401_idor_4404_anthropic_missing_key_and_scrub(self) -> None:
        log_cap = _CapturingLogHandler()
        for lname in ("app.services.live_session", "uvicorn.error"):
            logging.getLogger(lname).addHandler(log_cap)

        try:
            with _running_server(self.cfg) as (port, base, app):
                pid_a, sid_a = await asyncio.to_thread(
                    self._create_profile_and_session, base, display_name="ProfileA"
                )
                st_b, prof_b = await asyncio.to_thread(
                    _http_json,
                    f"{base}/profiles",
                    method="POST",
                    payload={"display_name": "ProfileB", "preferred_language": "hinglish"},
                )
                self.assertEqual(st_b, 201)
                pid_b = prof_b["id"]

                # 1. Query-string secrets must be rejected post-accept with 4401 & never logged (INV-3)
                q_secret = "AIzaSyForbiddenQuerySecret9876"
                for qparam in (f"key={q_secret}", "API_KEY=plainsecret999", "token=toksecret123"):
                    ws = await _RealWsTestClient.connect(
                        port, f"/api/v1/sessions/{sid_a}/live?{qparam}"
                    )
                    code, msgs = await ws.wait_for_close()
                    await ws.close()
                    self.assertEqual(code, 4401)
                    self.assertEqual(msgs[0]["type"], "error")
                    self.assertEqual(msgs[0]["code"], "WS_QUERY_SECRET_FORBIDDEN")
                joined_logs = "\n".join(log_cap.records)
                self.assertNotIn(q_secret, joined_logs)
                self.assertNotIn("plainsecret999", joined_logs)

                # 2. Pre-session.start binary frame -> 4401 SESSION_START_REQUIRED (INV-2)
                ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_a}/live")
                await ws.send_bytes(b"\x00\x01\x02\x03")
                code, msgs = await ws.wait_for_close()
                await ws.close()
                self.assertEqual(code, 4401)
                self.assertEqual(msgs[0]["code"], "SESSION_START_REQUIRED")

                # 3. Pre-session.start non-start JSON frame -> 4401 SESSION_START_REQUIRED (INV-2)
                ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_a}/live")
                await ws.send_json({"type": "ping", "ts": 99})
                code, msgs = await ws.wait_for_close()
                await ws.close()
                self.assertEqual(code, 4401)
                self.assertEqual(msgs[0]["code"], "SESSION_START_REQUIRED")

                # 4. Cross-profile IDOR profile_id & missing session_id -> 4404 SESSION_NOT_FOUND (INV-2)
                ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_a}/live")
                await ws.send_json({"type": "session.start", "profile_id": pid_b})
                code, msgs = await ws.wait_for_close()
                await ws.close()
                self.assertEqual(code, 4404)
                self.assertEqual(msgs[0]["code"], "SESSION_NOT_FOUND")

                ws = await _RealWsTestClient.connect(port, "/api/v1/sessions/nonexistent-sid/live")
                await ws.send_json({"type": "session.start", "profile_id": pid_a})
                code, msgs = await ws.wait_for_close()
                await ws.close()
                self.assertEqual(code, 4404)
                self.assertEqual(msgs[0]["code"], "SESSION_NOT_FOUND")

                # 5. Anthropic live -> explicit UNSUPPORTED_LIVE_PROVIDER (INV-8)
                ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_a}/live")
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid_a,
                        "provider": "anthropic",
                        "ephemeral_api_key": "sk-ant-test-unused-1234",
                    }
                )
                code, msgs = await ws.wait_for_close()
                await ws.close()
                self.assertEqual(code, 4422)
                self.assertEqual(msgs[0]["code"], "UNSUPPORTED_LIVE_PROVIDER")

                # 6. Missing API key & masked hint '****1234' ignored -> LLM_AUTH_ERROR (INV-8)
                for bad_key in (None, "****1234"):
                    ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_a}/live")
                    payload: dict[str, Any] = {
                        "type": "session.start",
                        "profile_id": pid_a,
                        "provider": "gemini",
                    }
                    if bad_key is not None:
                        payload["ephemeral_api_key"] = bad_key
                    await ws.send_json(payload)
                    code, msgs = await ws.wait_for_close()
                    await ws.close()
                    self.assertEqual(code, 4401)
                    self.assertEqual(msgs[0]["code"], "LLM_AUTH_ERROR")

                # 7. Secret scrubbing on error: both stored.api_key and ephemeral_api_key scrubbed
                stored_secret = "stored-nonprefixed-secret-alpha"
                ephem_secret = "ephem-nonprefixed-secret-beta"
                st_set, _ = await asyncio.to_thread(
                    _http_json,
                    f"{base}/profiles/{pid_a}/settings",
                    method="PUT",
                    payload={"provider": "openai", "api_key": stored_secret},
                )
                self.assertEqual(st_set, 200)

                spy_err_transport = _SpyUpstreamTransport(
                    connect_error=BiographerAppError(
                        502,
                        "LLM_UPSTREAM_ERROR",
                        f"Boom leaked {stored_secret} and {ephem_secret}",
                    )
                )
                app.state.container.live_session.transport = spy_err_transport

                ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_a}/live")
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid_a,
                        "provider": "openai",
                        "ephemeral_api_key": ephem_secret,
                    }
                )
                code, msgs = await ws.wait_for_close()
                await ws.close()
                self.assertEqual(code, 1011)
                self.assertEqual(msgs[0]["code"], "LLM_UPSTREAM_ERROR")
                self.assertNotIn(stored_secret, msgs[0]["message"])
                self.assertNotIn(ephem_secret, msgs[0]["message"])
                self.assertIn("[REDACTED]", msgs[0]["message"])
        finally:
            for lname in ("app.services.live_session", "uvicorn.error"):
                logging.getLogger(lname).removeHandler(log_cap)

    async def test_gemini_live_relay_inv6_archived_exclusion_priming_and_barge_in_fencing(self) -> None:
        with _running_server(self.cfg) as (port, base, app):
            pid, sid = await asyncio.to_thread(
                self._create_profile_and_session, base, preferred_language="hinglish"
            )
            memory_svc = app.state.container.memory
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="place",
                    label="Lucknow",
                    status="active",
                ),
            )
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="theme",
                    label="Hospital Stay",
                    status="deferred",
                ),
            )
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="theme",
                    label="Old Exam",
                    status="resolved",
                ),
            )
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="theme",
                    label="Purani Naukri",
                    status="archived",
                ),
            )
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="theme",
                    label="पुरानी नौकरी का तनाव",
                    status="archived",
                ),
            )
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="person",
                    label="Dada Ji",
                    emotional_valence="tender_grief",
                    status="active",
                ),
            )

            conn = _QueueUpstreamConnection(initial_frames=[{"setupComplete": {}}])
            spy = _SpyUpstreamTransport(conn)
            app.state.container.live_session.transport = spy

            ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "greeting",
                        "provider": "gemini",
                        "ephemeral_api_key": "AIzaSyGeminiRelayKey9999",
                        "client_capabilities": {"has_tts_voices": True},
                    }
                )
                ready = await ws.recv_event()
                self.assertEqual(ready["type"], "session.ready")
                self.assertEqual(ready["provider"], "gemini")

                # Verify header auth (no ?key= in URL) and INV-6 archived/deferred/resolved exclusion
                self.assertEqual(len(spy.calls), 1)
                self.assertNotIn("key=", spy.calls[0]["url"])
                self.assertEqual(
                    spy.calls[0]["headers"].get("x-goog-api-key"),
                    "AIzaSyGeminiRelayKey9999",
                )
                setup_msg = conn.sent[0]["setup"]
                sys_text = setup_msg["systemInstruction"]["parts"][0]["text"]
                self.assertIn("respectful 'aap'", sys_text)
                self.assertIn("grief or loss", sys_text)
                self.assertIn("Hospital Stay", sys_text)
                self.assertIn("Old Exam", sys_text)
                self.assertIn("Purani Naukri", sys_text)
                self.assertIn("पुरानी नौकरी का तनाव", sys_text)
                self.assertIn("deferred, resolved, or archived", sys_text)
                # Ensure archived topics do not appear in Known profile memories section
                known_line = next(
                    ln for ln in sys_text.splitlines() if ln.startswith("Known profile memories:")
                )
                self.assertIn("place: Lucknow", known_line)
                self.assertIn("person: Dada Ji", known_line)
                self.assertNotIn("Purani Naukri", known_line)
                self.assertNotIn("पुरानी नौकरी", known_line)
                self.assertNotIn("Hospital Stay", known_line)

                # Wait for greeting playback completion & verify non-generating priming (turnComplete=False)
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                priming_frames = [f for f in conn.sent if "clientContent" in f]
                self.assertEqual(len(priming_frames), 1)
                self.assertFalse(priming_frames[0]["clientContent"]["turnComplete"])

                # Send uplink 16kHz PCM16 audio -> verify Gemini realtimeInput.audio
                await ws.send_bytes(_make_pcm16_samples(duration_ms=80))
                await conn.wait_sent(lambda f: "realtimeInput" in f, timeout=2.0)
                audio_frames = [f for f in conn.sent if "realtimeInput" in f]
                self.assertGreaterEqual(len(audio_frames), 1)
                self.assertEqual(
                    audio_frames[0]["realtimeInput"]["audio"]["mimeType"],
                    "audio/pcm;rate=16000",
                )

                # Upstream emits audio + partial assistant transcript + user transcript
                pcm_chunk_b64 = base64.b64encode(b"\x01\x00" * 480).decode("ascii")
                conn.push(
                    {
                        "serverContent": {
                            "inputTranscription": {"text": "College ke din"},
                            "outputTranscription": {"text": "Aapke college ke din "},
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": pcm_chunk_b64,
                                        }
                                    }
                                ]
                            },
                        }
                    }
                )
                streamed = await ws.recv_until(
                    lambda m, _all: m.get("type") == "assistant.transcript.delta",
                    timeout=3.0,
                )
                rid_g1 = next(
                    m["response_id"]
                    for m in streamed
                    if m.get("type") == "audio.output.delta"
                )

                # Barge-in interrupts rid_g1 and commits partial non-empty assistant turn
                await ws.send_json({"type": "barge_in", "response_id": rid_g1})
                barge_res = await ws.recv_until(
                    lambda m, _all: m.get("type") == "turn.committed",
                    timeout=3.0,
                )
                self.assertTrue(
                    any(
                        m.get("type") == "assistant.interrupted"
                        and m.get("response_id") == rid_g1
                        for m in barge_res
                    )
                )
                commit1 = next(m for m in barge_res if m.get("type") == "turn.committed")
                self.assertTrue(
                    commit1["turn_pair"]["assistant_turn"]["tts_hints"].get("interrupted")
                )
                self.assertEqual(commit1["turn_pair"]["user_turn"]["text"], "College ke din")
                self.assertEqual(
                    commit1["turn_pair"]["user_turn"]["transcript_status"], "transcribed"
                )

                # Stale audio chunk arriving BEFORE upstream interrupted must be DROPPED (INV-7)
                stale_b64 = base64.b64encode(b"\x22\x22" * 240).decode("ascii")
                conn.push(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": stale_b64,
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                conn.push({"serverContent": {"interrupted": True}})
                await ws.send_json({"type": "ping", "ts": 77})
                after_stale = await ws.recv_until(
                    lambda m, _all: m.get("type") == "pong", timeout=3.0
                )
                self.assertFalse(
                    any(
                        m.get("type") == "audio.output.delta"
                        and m.get("data") == stale_b64
                        for m in after_stale
                    )
                )

                # Test 0-assistant-word barge-in: user transcript carried forward without empty commit (INV-5)
                conn.push({"serverContent": {"inputTranscription": {"text": "Dilli mein "}}})
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "user.transcript.delta", timeout=3.0
                )
                conn.push(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": pcm_chunk_b64,
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "audio.output.delta", timeout=3.0
                )
                await ws.send_json({"type": "barge_in"})
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "assistant.interrupted", timeout=3.0
                )
                conn.push({"serverContent": {"interrupted": True}})
                conn.push(
                    {
                        "serverContent": {
                            "inputTranscription": {"text": "meri padhai hui"},
                            "outputTranscription": {"text": "Dilli mein aapki padhai kaisi rahi?"},
                            "turnComplete": True,
                        }
                    }
                )
                turn2_events = await ws.recv_until(
                    lambda m, _all: m.get("type") == "turn.committed", timeout=3.0
                )
                commit2 = next(m for m in turn2_events if m.get("type") == "turn.committed")
                self.assertIn("Dilli mein", commit2["turn_pair"]["user_turn"]["text"])
                self.assertIn("meri padhai hui", commit2["turn_pair"]["user_turn"]["text"])
                self.assertEqual(
                    commit2["turn_pair"]["assistant_turn"]["text"],
                    "Dilli mein aapki padhai kaisi rahi?",
                )
            finally:
                await ws.close()

    async def test_openai_realtime_relay_cancel_guard_ga_beta_and_inv8_transcripts(self) -> None:
        with _running_server(self.cfg) as (port, base, app):
            pid, sid = await asyncio.to_thread(self._create_profile_and_session, base)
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
                        "ephemeral_api_key": "sk-openai-relay-test-8888",
                    }
                )
                ready = await ws.recv_event()
                self.assertEqual(ready["type"], "session.ready")
                self.assertEqual(ready["provider"], "openai")
                listening = await ws.recv_event()
                self.assertEqual(listening, {"type": "live.state", "state": "listening"})

                # Verify Authorization Bearer & gpt-4o-mini-transcribe config
                self.assertEqual(
                    spy.calls[0]["headers"].get("Authorization"),
                    "Bearer sk-openai-relay-test-8888",
                )
                sess_upd = conn.sent[0]
                self.assertEqual(sess_upd["type"], "session.update")
                self.assertEqual(
                    sess_upd["session"]["audio"]["input"]["transcription"],
                    {"model": "gpt-4o-mini-transcribe"},
                )

                # Barge-in when NO response is active must NOT emit response.cancel
                await ws.send_json({"type": "barge_in"})
                await ws.send_json({"type": "ping", "ts": 10})
                await ws.recv_until(lambda m, _all: m.get("type") == "pong", timeout=3.0)
                self.assertFalse(
                    any(f.get("type") == "response.cancel" for f in conn.sent)
                )

                # Send 16kHz PCM16 -> verify 24kHz resampled input_audio_buffer.append
                pcm_16k = _make_pcm16_samples(duration_ms=40)  # 640 samples = 1280 bytes
                await ws.send_bytes(pcm_16k)
                await conn.wait_sent(
                    lambda f: f.get("type") == "input_audio_buffer.append",
                    timeout=2.0,
                )
                append_ev = next(
                    f for f in conn.sent if f.get("type") == "input_audio_buffer.append"
                )
                resampled_bytes = base64.b64decode(append_ev["audio"])
                self.assertEqual(len(resampled_bytes), 960 * 2)  # 40ms @ 24kHz = 960 samples

                # Active OpenAI response -> barge_in sends response.cancel & drops stale delta & ignores benign error
                audio_24k_b64 = base64.b64encode(b"\x05\x00" * 480).decode("ascii")
                conn.push({"type": "response.created", "response": {"id": "oai_r1"}})
                conn.push({"type": "response.output_audio.delta", "delta": audio_24k_b64})
                conn.push(
                    {"type": "response.output_audio_transcript.delta", "delta": "Namaste ji, "}
                )
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "assistant.transcript.delta",
                    timeout=3.0,
                )

                await ws.send_json({"type": "barge_in", "response_id": "oai_r1"})
                barge_out = await ws.recv_until(
                    lambda m, _all: m.get("type") == "turn.committed", timeout=3.0
                )
                self.assertTrue(
                    any(
                        m.get("type") == "assistant.interrupted"
                        and m.get("response_id") == "oai_r1"
                        for m in barge_out
                    )
                )
                cancel_msgs = [f for f in conn.sent if f.get("type") == "response.cancel"]
                self.assertEqual(len(cancel_msgs), 1)

                # Push stale audio + benign response_cancel_not_active + cancelled response.done
                stale_b64 = base64.b64encode(b"\x7f\x00" * 240).decode("ascii")
                conn.push({"type": "response.output_audio.delta", "delta": stale_b64})
                conn.push(
                    {
                        "type": "error",
                        "error": {
                            "code": "response_cancel_not_active",
                            "message": "no active response",
                        },
                    }
                )
                conn.push(
                    {
                        "type": "response.done",
                        "response": {"id": "oai_r1", "status": "cancelled"},
                    }
                )
                await ws.send_json({"type": "ping", "ts": 11})
                after_cancel = await ws.recv_until(
                    lambda m, _all: m.get("type") == "pong", timeout=3.0
                )
                self.assertFalse(any(m.get("type") == "error" for m in after_cancel))
                self.assertFalse(
                    any(
                        m.get("type") == "audio.output.delta"
                        and m.get("data") == stale_b64
                        for m in after_cancel
                    )
                )

                # Next response: empty user transcript -> INV-8 transcript_status='none'
                conn.push(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "transcript": "",
                    }
                )
                conn.push({"type": "response.created", "response": {"id": "oai_r2"}})
                conn.push({"type": "response.audio.delta", "delta": audio_24k_b64})
                conn.push(
                    {
                        "type": "response.audio_transcript.done",
                        "transcript": "Aapka sandesh suna, kripya aage batayein.",
                    }
                )
                conn.push(
                    {
                        "type": "response.done",
                        "response": {"id": "oai_r2", "status": "completed"},
                    }
                )
                r2_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "turn.committed", timeout=3.0
                )
                r2_commit = next(m for m in r2_msgs if m.get("type") == "turn.committed")
                self.assertEqual(r2_commit["turn_pair"]["user_turn"]["text"], "")
                self.assertEqual(
                    r2_commit["turn_pair"]["user_turn"]["transcript_status"], "none"
                )

                # Third response: real transcribed speech -> MemoryService extracted
                conn.push(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "transcript": "1995 mein Shimla gaye the",
                    }
                )
                conn.push({"type": "response.created", "response": {"id": "oai_r3"}})
                conn.push(
                    {
                        "type": "response.output_audio_transcript.done",
                        "transcript": "Shimla ka safar bahut khoobsurat raha hoga, aap wahan kiske saath gaye the?",
                    }
                )
                conn.push(
                    {
                        "type": "response.done",
                        "response": {"id": "oai_r3", "status": "completed"},
                    }
                )
                r3_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "turn.committed", timeout=3.0
                )
                r3_commit = next(m for m in r3_msgs if m.get("type") == "turn.committed")
                self.assertEqual(
                    r3_commit["turn_pair"]["user_turn"]["transcript_status"],
                    "transcribed",
                )
                self.assertTrue(
                    any(
                        "shimla" in m["canonical_key"]
                        for m in r3_commit["turn_pair"]["extracted_memories"]
                    )
                )
            finally:
                await ws.close()

    async def test_pause_resume_external_notify_paused_connect_and_recap_priming(self) -> None:
        with _running_server(self.cfg) as (port, base, app):
            pid, sid = await asyncio.to_thread(self._create_profile_and_session, base)

            # 1. Start local WS, trigger playback, then fire REST POST /pause -> active WS stops & receives session.paused
            ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "listen",
                        "client_capabilities": {"has_tts_voices": False},
                    }
                )
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=3.0,
                )

                await ws.send_json(
                    {"type": "text.input", "text": "Bachpan mein Jaipur mein patang udate the."}
                )
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "audio.output.delta", timeout=3.0
                )

                st_p, _ = await asyncio.to_thread(
                    _http_json,
                    f"{base}/sessions/{sid}/pause",
                    method="POST",
                    payload={"profile_id": pid},
                )
                self.assertEqual(st_p, 200)
                paused_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "paused",
                    timeout=3.0,
                )
                self.assertTrue(
                    any(m.get("type") == "session.paused" for m in paused_msgs)
                )

                # Turn input while paused must fail with SESSION_PAUSED and write zero turns
                _, det_paused = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                turns_while_paused = len(det_paused["turns"])

                await ws.send_json({"type": "text.input", "text": "Should fail while paused"})
                err_ev = await ws.recv_event(timeout=3.0)
                self.assertEqual(err_ev["type"], "error")
                self.assertEqual(err_ev["code"], "SESSION_PAUSED")

                _, det_still_paused = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(len(det_still_paused["turns"]), turns_while_paused)
            finally:
                await ws.close()

            # 2. Connecting to a paused session with action="greeting" emits paused without inserting turns,
            #    and WS session.resume transitions paused->active and speaks the single recap turn
            ws2 = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws2.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "greeting",
                        "client_capabilities": {"has_tts_voices": False},
                    }
                )
                ready2 = await ws2.recv_event()
                self.assertEqual(ready2["status"], "paused")
                state2 = await ws2.recv_event()
                self.assertEqual(state2, {"type": "live.state", "state": "paused"})

                await ws2.send_json({"type": "session.resume", "profile_id": pid})
                resumed_msgs = await ws2.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                resumed_ev = next(
                    m for m in resumed_msgs if m.get("type") == "session.resumed"
                )
                self.assertTrue(resumed_ev["was_paused"])
                recap_turn = resumed_ev["resume_turn"]
                self.assertIsNotNone(recap_turn)
                deltas = [m for m in resumed_msgs if m.get("type") == "audio.output.delta"]
                self.assertGreaterEqual(len(deltas), 4)

                # Pause via WS with draft_user_text, then REST /resume + speak_recap_turn_id over Gemini spy
                await ws2.send_json(
                    {
                        "type": "session.pause",
                        "profile_id": pid,
                        "draft_user_text": "Aur shaam ko chhat par chai peete the",
                    }
                )
                p2_msgs = await ws2.recv_until(
                    lambda m, _all: m.get("type") == "session.paused", timeout=3.0
                )
                self.assertEqual(
                    p2_msgs[-1]["thread_snapshot"]["draft_user_text"],
                    "Aur shaam ko chhat par chai peete the",
                )
            finally:
                await ws2.close()

            st_res, rest_res = await asyncio.to_thread(
                _http_json,
                f"{base}/sessions/{sid}/resume",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st_res, 200)
            self.assertTrue(rest_res["was_paused"])
            recap_id = rest_res["resume_turn"]["id"]

            _, det_before_ws_recap = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
            turn_count_before = len(det_before_ws_recap["turns"])

            g_conn = _QueueUpstreamConnection(initial_frames=[{"setupComplete": {}}])
            g_spy = _SpyUpstreamTransport(g_conn)
            app.state.container.live_session.transport = g_spy

            ws3 = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws3.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "resume",
                        "speak_recap_turn_id": recap_id,
                        "provider": "gemini",
                        "ephemeral_api_key": "AIzaSyGeminiResumePrime99",
                        "client_capabilities": {"has_tts_voices": False},
                    }
                )
                recap_msgs = await ws3.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                speak_recap = next(
                    m for m in recap_msgs if m.get("type") == "assistant.speak"
                )
                self.assertEqual(speak_recap["turn_id"], recap_id)
                self.assertEqual(speak_recap["text"], rest_res["resume_turn"]["text"])
                self.assertGreaterEqual(
                    sum(1 for m in recap_msgs if m.get("type") == "audio.output.delta"),
                    4,
                )
                # Verify cloud priming used turnComplete=False and ZERO duplicate turns were created
                prime = [f for f in g_conn.sent if "clientContent" in f]
                self.assertEqual(len(prime), 1)
                self.assertFalse(prime[0]["clientContent"]["turnComplete"])

                _, det_after_ws_recap = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(len(det_after_ws_recap["turns"]), turn_count_before)
            finally:
                await ws3.close()

            # 3. Verify OpenAI speak_recap_turn_id priming (create_response=False) and mid-stream error scrub
            o_conn = _QueueUpstreamConnection(initial_frames=[{"type": "session.created"}])
            o_spy = _SpyUpstreamTransport(o_conn)
            app.state.container.live_session.transport = o_spy

            ws4 = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws4.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "resume",
                        "speak_recap_turn_id": recap_id,
                        "provider": "openai",
                        "ephemeral_api_key": "openai-midstream-secret-xyz",
                        "client_capabilities": {"has_tts_voices": True},
                    }
                )
                await ws4.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                oai_items = [
                    f for f in o_conn.sent if f.get("type") == "conversation.item.create"
                ]
                self.assertEqual(len(oai_items), 1)
                self.assertFalse(
                    any(f.get("type") == "response.create" for f in o_conn.sent)
                )

                # Simulate fatal upstream error containing ephemeral secret -> redacted & closed cleanly
                o_conn.push(
                    RuntimeError("upstream failure leaking openai-midstream-secret-xyz")
                )
                code4, msgs4 = await ws4.wait_for_close(timeout=5.0)
                self.assertEqual(code4, 1011)
                err4 = next(m for m in msgs4 if m.get("type") == "error")
                self.assertEqual(err4["code"], "LLM_UPSTREAM_ERROR")
                self.assertNotIn("openai-midstream-secret-xyz", err4["message"])
                self.assertIn("[REDACTED]", err4["message"])
            finally:
                await ws4.close()

            # 4. Direct session.start(action="resume") while session is paused auto-resumes once
            st_p4, _ = await asyncio.to_thread(
                _http_json,
                f"{base}/sessions/{sid}/pause",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st_p4, 200)
            ws5 = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws5.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "resume",
                        "provider": "local",
                        "client_capabilities": {"has_tts_voices": True},
                    }
                )
                auto_res_msgs = await ws5.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                resumed5 = next(
                    m for m in auto_res_msgs if m.get("type") == "session.resumed"
                )
                self.assertTrue(resumed5["was_paused"])
                self.assertIsNotNone(resumed5["resume_turn"])
                speak5 = next(
                    m for m in auto_res_msgs if m.get("type") == "assistant.speak"
                )
                self.assertEqual(speak5["turn_id"], resumed5["resume_turn"]["id"])
            finally:
                await ws5.close()

    async def test_regression_inv7_stale_barge_in_response_id_and_pause_race(self) -> None:
        with _running_server(self.cfg) as (port, base, app):
            pid, sid = await asyncio.to_thread(self._create_profile_and_session, base)

            # 1. INV-7 stale barge_in response_id fencing in Local mode:
            #    stale already-cancelled rid_1 AND superseded greet_rid must NOT interrupt active rid_2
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
                greet_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                greet_rid = next(
                    m["response_id"]
                    for m in greet_msgs
                    if m.get("type") == "assistant.speak"
                )

                # Turn 1 interrupted with explicit rid_1
                await ws.send_json(
                    {"type": "text.input", "text": "1985 mein Agra ke kisse."}
                )
                t1_pre = await ws.recv_until(
                    lambda _m, acc: sum(
                        1 for x in acc if x.get("type") == "audio.output.delta"
                    )
                    >= 2,
                    timeout=5.0,
                )
                rid_1 = next(
                    m["response_id"]
                    for m in t1_pre
                    if m.get("type") == "audio.output.delta"
                )
                await ws.send_json({"type": "barge_in", "response_id": rid_1})
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )

                # Turn 2 starts (rid_2); send STALE barge_in(rid_1) AND STALE barge_in(greet_rid) mid-stream
                await ws.send_json(
                    {"type": "text.input", "text": "1990 mein Jaipur ke bazaar."}
                )
                t2_pre = await ws.recv_until(
                    lambda _m, acc: sum(
                        1 for x in acc if x.get("type") == "audio.output.delta"
                    )
                    >= 2,
                    timeout=5.0,
                )
                rid_2 = next(
                    m["response_id"]
                    for m in t2_pre
                    if m.get("type") == "audio.output.delta"
                )
                self.assertNotIn(rid_2, (rid_1, greet_rid))

                await ws.send_json({"type": "barge_in", "response_id": rid_1})
                await ws.send_json({"type": "barge_in", "response_id": greet_rid})

                t2_rest = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                t2_all = t2_pre + t2_rest
                self.assertFalse(
                    any(m.get("type") == "assistant.interrupted" for m in t2_all)
                )
                self.assertTrue(
                    any(
                        m.get("type") == "audio.output.done"
                        and m.get("response_id") == rid_2
                        for m in t2_all
                    )
                )
                t2_commit = next(
                    m for m in t2_all if m.get("type") == "turn.committed"
                )
                self.assertFalse(
                    bool(
                        t2_commit["turn_pair"]["assistant_turn"]["tts_hints"].get(
                            "interrupted"
                        )
                    )
                )

                # 2. Paused LiveUserTranscriptPayload must be ignored and not leak into resumed audio turn
                await ws.send_json({"type": "session.pause", "profile_id": pid})
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "paused",
                    timeout=3.0,
                )
                await ws.send_json(
                    {
                        "type": "user.transcript",
                        "text": "Paused caption that must be ignored",
                        "is_final": True,
                    }
                )
                await ws.send_json({"type": "session.resume", "profile_id": pid})
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                await ws.send_bytes(_make_pcm16_samples(duration_ms=400))
                await ws.send_json({"type": "input.commit"})
                resumed_audio_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                resumed_commit = next(
                    m for m in resumed_audio_msgs if m.get("type") == "turn.committed"
                )
                self.assertEqual(resumed_commit["turn_pair"]["user_turn"]["text"], "")
                self.assertEqual(
                    resumed_commit["turn_pair"]["user_turn"]["transcript_status"],
                    "none",
                )

                # 3. Concurrent POST /pause firing while _prepare_local_turn_reply_sync runs in asyncio.to_thread
                _, det_before_race = await asyncio.to_thread(
                    _http_json, f"{base}/sessions/{sid}"
                )
                turns_before_race = len(det_before_race["turns"])

                live_svc = app.state.container.live_session
                orig_prepare = live_svc._prepare_local_turn_reply_sync
                pause_once = {"fired": False}

                def _pause_during_to_thread(**kwargs: Any) -> dict[str, Any]:
                    result = orig_prepare(**kwargs)
                    if not pause_once["fired"]:
                        pause_once["fired"] = True
                        st_r, _ = _http_json(
                            f"{base}/sessions/{sid}/pause",
                            method="POST",
                            payload={"profile_id": pid},
                        )
                        assert st_r == 200
                    return result

                live_svc._prepare_local_turn_reply_sync = _pause_during_to_thread  # type: ignore[method-assign]
                try:
                    await ws.send_json(
                        {
                            "type": "text.input",
                            "text": "Race turn that must not emit playback after pause",
                        }
                    )
                    race_msgs = await ws.recv_until(
                        lambda m, _all: m.get("type") == "live.state"
                        and m.get("state") == "paused",
                        timeout=5.0,
                    )
                finally:
                    live_svc._prepare_local_turn_reply_sync = orig_prepare  # type: ignore[method-assign]

                self.assertTrue(pause_once["fired"])
                self.assertTrue(
                    any(m.get("type") == "session.paused" for m in race_msgs)
                )
                self.assertFalse(
                    any(
                        m.get("type")
                        in (
                            "assistant.speak",
                            "assistant.transcript.done",
                            "audio.output.delta",
                            "turn.committed",
                        )
                        or (
                            m.get("type") == "live.state"
                            and m.get("state") == "assistant_speaking"
                        )
                        for m in race_msgs
                    )
                )
                _, det_after_race = await asyncio.to_thread(
                    _http_json, f"{base}/sessions/{sid}"
                )
                self.assertEqual(len(det_after_race["turns"]), turns_before_race)
            finally:
                await ws.close()

            # 4. INV-7 stale barge_in response_id fencing in Cloud (OpenAI) mode
            st_res, _ = await asyncio.to_thread(
                _http_json,
                f"{base}/sessions/{sid}/resume",
                method="POST",
                payload={"profile_id": pid},
            )
            self.assertEqual(st_res, 200)
            o_conn = _QueueUpstreamConnection(initial_frames=[{"type": "session.created"}])
            o_spy = _SpyUpstreamTransport(o_conn)
            app.state.container.live_session.transport = o_spy

            ws_c = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws_c.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "listen",
                        "provider": "openai",
                        "ephemeral_api_key": "sk-openai-stale-fence-999",
                    }
                )
                await ws_c.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )

                o_conn.push({"type": "response.created", "response": {"id": "oai_stale_1"}})
                o_conn.push(
                    {
                        "type": "response.output_audio.delta",
                        "delta": base64.b64encode(b"\x01\x00" * 240).decode("ascii"),
                    }
                )
                await ws_c.recv_until(
                    lambda m, _all: m.get("type") == "audio.output.delta",
                    timeout=3.0,
                )
                await ws_c.send_json({"type": "barge_in", "response_id": "oai_stale_1"})
                await ws_c.recv_until(
                    lambda m, _all: m.get("type") == "assistant.interrupted",
                    timeout=3.0,
                )
                o_conn.push(
                    {
                        "type": "response.done",
                        "response": {"id": "oai_stale_1", "status": "cancelled"},
                    }
                )

                # Start newer response oai_active_2, then send STALE barge_in(oai_stale_1)
                o_conn.push({"type": "response.created", "response": {"id": "oai_active_2"}})
                o_conn.push(
                    {
                        "type": "response.output_audio_transcript.delta",
                        "delta": "Nayi baat ",
                    }
                )
                await ws_c.recv_until(
                    lambda m, _all: m.get("type") == "assistant.transcript.delta"
                    and m.get("response_id") == "oai_active_2",
                    timeout=3.0,
                )
                cancel_count_before = sum(
                    1 for f in o_conn.sent if f.get("type") == "response.cancel"
                )
                await ws_c.send_json({"type": "barge_in", "response_id": "oai_stale_1"})
                o_conn.push(
                    {
                        "type": "response.output_audio_transcript.done",
                        "transcript": "Nayi baat suniye.",
                    }
                )
                o_conn.push(
                    {
                        "type": "response.done",
                        "response": {"id": "oai_active_2", "status": "completed"},
                    }
                )
                c2_msgs = await ws_c.recv_until(
                    lambda m, _all: m.get("type") == "turn.committed",
                    timeout=3.0,
                )
                cancel_count_after = sum(
                    1 for f in o_conn.sent if f.get("type") == "response.cancel"
                )
                self.assertEqual(cancel_count_after, cancel_count_before)
                self.assertFalse(
                    any(m.get("type") == "assistant.interrupted" for m in c2_msgs)
                )
                c2_commit = next(m for m in c2_msgs if m.get("type") == "turn.committed")
                self.assertFalse(
                    bool(
                        c2_commit["turn_pair"]["assistant_turn"]["tts_hints"].get(
                            "interrupted"
                        )
                    )
                )
            finally:
                await ws_c.close()

    async def test_live_system_instructions_all_language_modes_no_keyerror(self) -> None:
        with _running_server(self.cfg) as (_port, base, app):
            pid, sid = await asyncio.to_thread(self._create_profile_and_session, base)
            memory_svc = app.state.container.memory
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(item_type="place", label="Lucknow", status="active"),
            )
            memory_svc.create_memory(
                pid,
                MemoryItemCreate(
                    item_type="theme", label="Deferred Topic", status="deferred"
                ),
            )
            detail = await asyncio.to_thread(
                app.state.container.biographer.get_session_detail, sid
            )
            memories = await asyncio.to_thread(memory_svc.list_memories, pid)
            live_svc = app.state.container.live_session

            expected_markers = {
                "english": "English",
                "hinglish": "Romanized Hinglish",
                "hindi": "Devanagari Hindi",
                "auto": "Match the user's language and script smoothly",
            }
            for mode, marker in expected_markers.items():
                instr = live_svc._build_live_system_instructions(
                    session=detail.session,
                    requested_lang=mode,  # type: ignore[arg-type]
                    memories=memories,
                    turns=detail.turns,
                )
                self.assertIn(marker, instr)
                self.assertIn("Deferred Topic", instr)
                known_line = next(
                    ln
                    for ln in instr.splitlines()
                    if ln.startswith("Known profile memories:")
                )
                self.assertIn("Lucknow", known_line)
                self.assertNotIn("Deferred Topic", known_line)

    async def test_local_adaptive_english_hindi_hinglish_homograph_grief_and_audio_only(self) -> None:
        with _running_server(self.cfg) as (port, base, _app):
            # Default profile & session should start in hinglish
            st_p, prof = await asyncio.to_thread(
                _http_json,
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Kamala"},
            )
            self.assertEqual(st_p, 201)
            self.assertEqual(prof["preferred_language"], "hinglish")
            pid = prof["id"]
            st_s, sess = await asyncio.to_thread(
                _http_json,
                f"{base}/profiles/{pid}/sessions",
                method="POST",
                payload={},
            )
            self.assertEqual(st_s, 201)
            self.assertEqual(sess["language_mode"], "hinglish")
            sid = sess["id"]

            ws = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid}/live")
            try:
                await ws.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid,
                        "action": "listen",
                        "client_capabilities": {"has_tts_voices": True},
                    }
                )
                ready = await ws.recv_event()
                self.assertEqual(ready["type"], "session.ready")
                self.assertEqual(ready["language_mode"], "hinglish")
                await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=3.0,
                )

                # 1. English turn with homographs ("main", "the", "of", "where", "Lucknow") in default hinglish session
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "The main gate of our Lucknow home where my grandmother lived",
                    }
                )
                en_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                en_speak = next(m for m in en_msgs if m.get("type") == "assistant.speak")
                en_text = en_speak["text"]
                alpha_chars = [ch for ch in en_text if ch.isalpha()]
                latin_chars = [ch for ch in alpha_chars if "a" <= ch.lower() <= "z"]
                self.assertGreaterEqual(len(latin_chars) / max(1, len(alpha_chars)), 0.85)
                en_tokens = {tok.lower() for tok in re.findall(r"[A-Za-z]+", en_text)}
                self.assertFalse(
                    en_tokens & {"mein", "hai", "aap", "aapka", "baare", "yaad", "kya", "kaisa"}
                )
                self.assertEqual(en_speak["tts_hints"]["lang"], "en-US")

                # 2. Switch mid-session by typing Devanagari Hindi (no language_mode field)
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "बचपन में लखनऊ में नानी के घर आम खाते थे और आँगन में खेलते थे।",
                    }
                )
                hi_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                hi_speak = next(m for m in hi_msgs if m.get("type") == "assistant.speak")
                self.assertTrue(re.search(r"[\u0900-\u097F]", hi_speak["text"]))
                self.assertEqual(hi_speak["tts_hints"]["lang"], "hi-IN")

                # 3. Switch back to Hinglish in the same session
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "1988 mein Lucknow ke purane ghar ki bahut yaad aati hai.",
                    }
                )
                hg_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                hg_speak = next(m for m in hg_msgs if m.get("type") == "assistant.speak")
                hg_tokens = {tok.lower() for tok in re.findall(r"[A-Za-z]+", hg_speak["text"])}
                self.assertTrue(
                    hg_tokens & {"aap", "aapki", "aapke", "mein", "yaad", "hai", "ki", "ke"}
                )
                self.assertEqual(hg_speak["tts_hints"]["lang"], "en-IN")

                # 4. session.config -> "english" updates SQLite sessions.language_mode & carries across subsequent turns
                await ws.send_json({"type": "session.config", "language_mode": "english"})
                cfg_ev = await ws.recv_event(timeout=3.0)
                self.assertEqual(
                    cfg_ev,
                    {
                        "type": "session.configured",
                        "session_id": sid,
                        "language_mode": "english",
                        "provider": "local",
                    },
                )
                _, det_cfg = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(det_cfg["session"]["language_mode"], "english")

                # Short ambiguous input WITHOUT language_mode inherits earlier session.config("english")
                await ws.send_json({"type": "text.input", "text": "Yes, 1998 in Delhi"})
                ambig_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                ambig_speak = next(m for m in ambig_msgs if m.get("type") == "assistant.speak")
                self.assertEqual(ambig_speak["tts_hints"]["lang"], "en-US")
                ambig_tokens = {tok.lower() for tok in re.findall(r"[A-Za-z]+", ambig_speak["text"])}
                self.assertFalse(ambig_tokens & {"mein", "hai", "aap", "baare", "yaad"})

                # Audio-only input.commit WITHOUT language_mode carries "english" and never fabricates transcript
                await ws.send_bytes(_make_pcm16_samples(duration_ms=400))
                await ws.send_json({"type": "input.commit"})
                audio_en_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                audio_en_speak = next(
                    m for m in audio_en_msgs if m.get("type") == "assistant.speak"
                )
                self.assertEqual(audio_en_speak["tts_hints"]["lang"], "en-US")
                audio_en_commit = next(
                    m for m in audio_en_msgs if m.get("type") == "turn.committed"
                )
                self.assertEqual(audio_en_commit["turn_pair"]["user_turn"]["text"], "")
                self.assertEqual(
                    audio_en_commit["turn_pair"]["user_turn"]["transcript_status"], "none"
                )

                # English grief input must emit zero '!' and zero celebratory phrasing
                await ws.send_json(
                    {
                        "type": "text.input",
                        "text": "My grandmother passed away last winter in deep sorrow",
                    }
                )
                grief_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                grief_speak = next(
                    m for m in grief_msgs if m.get("type") == "assistant.speak"
                )
                self.assertEqual(grief_speak["tts_hints"]["lang"], "en-US")
                self.assertLess(grief_speak["tts_hints"]["rate"], 1.0)
                self.assertNotIn("!", grief_speak["text"])
                for bad_word in ("congratulations", "celebrate", "hurray", "wonderful"):
                    self.assertNotIn(bad_word, grief_speak["text"].lower())

                # 5. input.commit with language_mode="hindi" updates SQLite & persists to next turn
                await ws.send_bytes(_make_pcm16_samples(duration_ms=360))
                await ws.send_json(
                    {
                        "type": "input.commit",
                        "transcript_hint": "माँ के हाथ की खीर बहुत याद आती है",
                        "language_mode": "hindi",
                    }
                )
                commit_hi_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                commit_hi_speak = next(
                    m for m in commit_hi_msgs if m.get("type") == "assistant.speak"
                )
                self.assertEqual(commit_hi_speak["tts_hints"]["lang"], "hi-IN")
                self.assertTrue(re.search(r"[\u0900-\u097F]", commit_hi_speak["text"]))
                _, det_hi = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid}")
                self.assertEqual(det_hi["session"]["language_mode"], "hindi")

                # Subsequent ambiguous turn without language_mode stays Hindi
                await ws.send_json({"type": "text.input", "text": "Yes, 1998 in Delhi"})
                stay_hi_msgs = await ws.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                stay_hi_speak = next(
                    m for m in stay_hi_msgs if m.get("type") == "assistant.speak"
                )
                self.assertEqual(stay_hi_speak["tts_hints"]["lang"], "hi-IN")
            finally:
                await ws.close()

    async def test_session_config_preserves_active_playback_and_syncs_openai_and_gemini(self) -> None:
        with _running_server(self.cfg) as (port, base, app):
            # 1. Local active playback must NOT be interrupted or dropped by session.config
            pid_l, sid_l = await asyncio.to_thread(
                self._create_profile_and_session, base, display_name="LocalConfig"
            )
            ws_l = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_l}/live")
            try:
                await ws_l.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid_l,
                        "action": "listen",
                        "client_capabilities": {"has_tts_voices": False},
                    }
                )
                await ws_l.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=3.0,
                )
                await ws_l.send_json(
                    {
                        "type": "text.input",
                        "text": "1985 mein Lucknow ke ghar ki shaam yaad hai.",
                    }
                )
                pre_cfg = await ws_l.recv_until(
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

                await ws_l.send_json({"type": "session.config", "language_mode": "english"})
                post_cfg = await ws_l.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=5.0,
                )
                all_cfg = pre_cfg + post_cfg
                self.assertFalse(
                    any(m.get("type") == "assistant.interrupted" for m in all_cfg)
                )
                self.assertTrue(
                    any(
                        m.get("type") == "session.configured"
                        and m.get("language_mode") == "english"
                        for m in post_cfg
                    )
                )
                self.assertTrue(
                    any(
                        m.get("type") == "audio.output.done"
                        and m.get("response_id") == active_rid
                        for m in post_cfg
                    )
                )
                self.assertTrue(
                    any(m.get("type") == "turn.committed" for m in post_cfg)
                )
            finally:
                await ws_l.close()

            # 2. OpenAIRealtimeAdapter spy: session.config & input.commit(language_mode) send session.update
            pid_o, sid_o = await asyncio.to_thread(
                self._create_profile_and_session, base, display_name="OpenAIConfig"
            )
            o_secret = "sk-openai-config-secret-777"
            o_conn = _QueueUpstreamConnection(initial_frames=[{"type": "session.created"}])
            app.state.container.live_session.transport = _SpyUpstreamTransport(o_conn)
            ws_o = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_o}/live")
            try:
                await ws_o.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid_o,
                        "action": "listen",
                        "provider": "openai",
                        "ephemeral_api_key": o_secret,
                    }
                )
                await ws_o.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=3.0,
                )

                await ws_o.send_json({"type": "session.config", "language_mode": "english"})
                cfg_o = await ws_o.recv_event(timeout=3.0)
                self.assertEqual(cfg_o["type"], "session.configured")
                self.assertEqual(cfg_o["language_mode"], "english")
                self.assertNotIn(o_secret, json.dumps(cfg_o))

                updates_after_cfg = [
                    f for f in o_conn.sent if f.get("type") == "session.update"
                ]
                self.assertEqual(len(updates_after_cfg), 2)
                self.assertIn(
                    "English",
                    updates_after_cfg[1]["session"]["instructions"],
                )
                _, det_o = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid_o}")
                self.assertEqual(det_o["session"]["language_mode"], "english")

                # input.commit with language_mode="hindi" also triggers OpenAI session.update
                await ws_o.send_json(
                    {
                        "type": "input.commit",
                        "transcript_hint": "नमस्ते",
                        "language_mode": "hindi",
                    }
                )
                await ws_o.send_json({"type": "ping", "ts": 42})
                await ws_o.recv_until(lambda m, _all: m.get("type") == "pong", timeout=3.0)
                updates_after_commit = [
                    f for f in o_conn.sent if f.get("type") == "session.update"
                ]
                self.assertEqual(len(updates_after_commit), 3)
                self.assertIn(
                    "Devanagari Hindi",
                    updates_after_commit[2]["session"]["instructions"],
                )
                _, det_o2 = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid_o}")
                self.assertEqual(det_o2["session"]["language_mode"], "hindi")
            finally:
                await ws_o.close()

            # 3. GeminiLiveAdapter spy: session.config & input.commit(language_mode) send turnComplete=False priming
            pid_g, sid_g = await asyncio.to_thread(
                self._create_profile_and_session, base, display_name="GeminiConfig"
            )
            app.state.container.memory.create_memory(
                pid_g,
                MemoryItemCreate(
                    item_type="theme",
                    label="Old Litigation",
                    status="deferred",
                ),
            )
            g_secret = "AIzaGeminiConfigSecret888"
            g_conn = _QueueUpstreamConnection(initial_frames=[{"setupComplete": {}}])
            app.state.container.live_session.transport = _SpyUpstreamTransport(g_conn)
            ws_g = await _RealWsTestClient.connect(port, f"/api/v1/sessions/{sid_g}/live")
            try:
                await ws_g.send_json(
                    {
                        "type": "session.start",
                        "profile_id": pid_g,
                        "action": "listen",
                        "provider": "gemini",
                        "ephemeral_api_key": g_secret,
                    }
                )
                await ws_g.recv_until(
                    lambda m, _all: m.get("type") == "live.state"
                    and m.get("state") == "listening",
                    timeout=3.0,
                )

                await ws_g.send_json({"type": "session.config", "language_mode": "english"})
                cfg_g = await ws_g.recv_event(timeout=3.0)
                self.assertEqual(cfg_g["type"], "session.configured")
                self.assertEqual(cfg_g["language_mode"], "english")
                self.assertNotIn(g_secret, json.dumps(cfg_g))

                primes = [f for f in g_conn.sent if "clientContent" in f]
                self.assertEqual(len(primes), 1)
                self.assertFalse(primes[0]["clientContent"]["turnComplete"])
                prime_text = primes[0]["clientContent"]["turns"][0]["parts"][0]["text"]
                self.assertIn("english", prime_text)
                self.assertIn("Respond in warm, natural, empathetic English", prime_text)
                self.assertIn("Old Litigation", prime_text)
                self.assertIn("DO NOT bring up", prime_text)
                self.assertNotIn(g_secret, prime_text)

                _, det_g = await asyncio.to_thread(_http_json, f"{base}/sessions/{sid_g}")
                self.assertEqual(det_g["session"]["language_mode"], "english")

                await ws_g.send_json(
                    {
                        "type": "input.commit",
                        "transcript_hint": "Bachpan ke din",
                        "language_mode": "hinglish",
                    }
                )
                await ws_g.send_json({"type": "ping", "ts": 99})
                await ws_g.recv_until(lambda m, _all: m.get("type") == "pong", timeout=3.0)
                primes2 = [f for f in g_conn.sent if "clientContent" in f]
                self.assertEqual(len(primes2), 2)
                self.assertFalse(primes2[1]["clientContent"]["turnComplete"])
                prime_text2 = primes2[1]["clientContent"]["turns"][0]["parts"][0]["text"]
                self.assertIn("hinglish", prime_text2)
                self.assertIn("Romanized Hinglish", prime_text2)
            finally:
                await ws_g.close()


if __name__ == "__main__":
    unittest.main()
