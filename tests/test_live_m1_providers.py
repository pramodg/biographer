"""Unit, loopback-socket, and transport-spy tests for M1-live-providers."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import unittest
from array import array
from collections.abc import Iterable
from typing import Any

import wsproto
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    Pong,
    RejectConnection,
    RejectData,
    Request,
    TextMessage,
)

from app.config import ALLOWED_PROVIDER_HOSTS, AppConfig
from app.schemas.api import BiographerAppError
from app.services.live_providers import (
    MAX_WS_MESSAGE_BYTES,
    DefaultLiveUpstreamTransport,
    GeminiLiveAdapter,
    OpenAIRealtimeAdapter,
    PcmResampler,
    WsprotoUpstreamConnection,
    create_live_provider_adapter,
)


class _SpyConnection:
    """In-memory connection spy for adapter unit tests at the LiveUpstreamTransport boundary."""

    def __init__(self, incoming: list[dict[str, Any] | None] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: list[dict[str, Any] | None] = list(incoming or [])
        self.closed = False
        self.close_calls: list[tuple[int, str]] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)

    async def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        _ = timeout
        if not self.incoming:
            return None
        nxt = self.incoming.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_calls.append((code, reason))


class _SpyTransport:
    """Boundary spy strictly replacing outbound cloud WSS transport."""

    def __init__(self, conn: _SpyConnection) -> None:
        self.conn = conn
        self.calls: list[dict[str, Any]] = []

    async def connect(
        self,
        url: str,
        *,
        headers: dict[str, str],
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
        extra_secrets: Iterable[str] = (),
    ) -> _SpyConnection:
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


def _pcm16_from_samples(samples: list[int]) -> bytes:
    arr = array("h", samples)
    return arr.tobytes()


def _samples_from_pcm16(data: bytes) -> list[int]:
    arr = array("h")
    arr.frombytes(data)
    return list(arr)


class TestPcmResampler(unittest.TestCase):
    def test_stateful_16k_to_24k_chunk_continuity_and_odd_byte_carry(self) -> None:
        # Linear ramp from 0 to 15990 (1600 samples = 100ms at 16kHz)
        src_samples = [int(12000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(1600)]
        raw_bytes = _pcm16_from_samples(src_samples)

        mono = PcmResampler(16000, 24000)
        expected_full = mono.resample_pcm16_chunk(raw_bytes)
        self.assertEqual(len(expected_full), 1600 * 3 // 2 * 2)

        # Feed in 20ms chunks (640 bytes each) and verify exact 960 bytes/chunk + bit-exact continuity
        chunked = PcmResampler(16000, 24000)
        chunk_outputs: list[bytes] = []
        for offset in range(0, len(raw_bytes), 640):
            out = chunked.resample_pcm16_chunk(raw_bytes[offset : offset + 640])
            self.assertEqual(len(out), 960)
            chunk_outputs.append(out)
        self.assertEqual(b"".join(chunk_outputs), expected_full)

        # Feed across arbitrary odd-byte boundaries (1, 3, 637, 641, ...)
        odd_resampler = PcmResampler(16000, 24000)
        splits = [1, 3, 637, 641, 17, 501]
        idx = 0
        split_idx = 0
        odd_outputs: list[bytes] = []
        while idx < len(raw_bytes):
            step = splits[split_idx % len(splits)]
            split_idx += 1
            odd_outputs.append(odd_resampler.resample_pcm16_chunk(raw_bytes[idx : idx + step]))
            idx += step
        self.assertEqual(b"".join(odd_outputs), expected_full)

        # Reset clears carry state so re-running matches fresh resampler
        odd_resampler.reset()
        self.assertEqual(odd_resampler.resample_pcm16_chunk(raw_bytes), expected_full)

    def test_same_rate_and_downsample_and_clamping(self) -> None:
        same = PcmResampler(16000, 16000)
        raw = _pcm16_from_samples([-32768, -100, 0, 100, 32767])
        p1 = same.resample_pcm16_chunk(raw[:3])
        p2 = same.resample_pcm16_chunk(raw[3:])
        self.assertEqual(p1 + p2, raw)

        down = PcmResampler(24000, 16000)
        down_in = _pcm16_from_samples([0, 300, 600, 900, 1200, 1500])
        down_out = down.resample_pcm16_chunk(down_in)
        self.assertEqual(len(down_out), 4 * 2)
        self.assertEqual(_samples_from_pcm16(down_out)[0], 150)


class TestWsprotoLoopbackSocket(unittest.IsolatedAsyncioTestCase):
    async def test_fragmented_text_interleaved_ping_pong_coalesced_frames_and_close(self) -> None:
        received_headers: dict[str, str] = {}
        received_client_msgs: list[str] = []
        pong_received = asyncio.Event()
        pong_payloads: list[bytes] = []

        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            srv = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
            accepted = False
            client_frags: list[str] = []
            try:
                while True:
                    data = await reader.read(65536)
                    if not data:
                        break
                    srv.receive_data(data)
                    for ev in srv.events():
                        if isinstance(ev, Request):
                            for k, v in ev.extra_headers:
                                received_headers[k.decode("ascii").lower()] = v.decode("ascii")
                            # Coalesce AcceptConnection and an immediate first TextMessage in one write
                            acc = srv.send(AcceptConnection())
                            first_msg = srv.send(
                                TextMessage(data=json.dumps({"seq": 0, "hello": "world"}))
                            )
                            writer.write(acc + first_msg)
                            await writer.drain()
                            accepted = True
                        elif isinstance(ev, TextMessage):
                            client_frags.append(ev.data)
                            if ev.message_finished:
                                msg_text = "".join(client_frags)
                                client_frags.clear()
                                received_client_msgs.append(msg_text)
                                parsed = json.loads(msg_text)
                                if parsed.get("cmd") == "send_fragmented_with_ping":
                                    # Send fragmented TextMessage with an interleaved Ping frame
                                    f1 = srv.send(
                                        TextMessage(
                                            data='{"part1": "namaste", ',
                                            frame_finished=True,
                                            message_finished=False,
                                        )
                                    )
                                    ping_f = srv.send(Ping(payload=b"hb-1"))
                                    f2 = srv.send(
                                        TextMessage(
                                            data='"part2": "ji"}',
                                            frame_finished=True,
                                            message_finished=True,
                                        )
                                    )
                                    writer.write(f1)
                                    await writer.drain()
                                    await asyncio.sleep(0.01)
                                    writer.write(ping_f)
                                    await writer.drain()
                                    await asyncio.sleep(0.01)
                                    writer.write(f2)
                                    await writer.drain()
                                elif parsed.get("cmd") == "send_two_and_close":
                                    m1 = srv.send(TextMessage(data='{"seq": 2}'))
                                    m2 = srv.send(TextMessage(data='{"seq": 3}'))
                                    cls_f = srv.send(CloseConnection(code=1000, reason="done"))
                                    writer.write(m1 + m2 + cls_f)
                                    await writer.drain()
                        elif isinstance(ev, Pong):
                            pong_payloads.append(bytes(ev.payload))
                            pong_received.set()
                        elif isinstance(ev, CloseConnection):
                            break
                    if not accepted:
                        continue
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def loopback_opener(host: str, port_arg: int, ssl: Any = None):
            _ = (host, port_arg, ssl)
            return await asyncio.open_connection("127.0.0.1", port)

        try:
            self.assertNotIn("127.0.0.1", ALLOWED_PROVIDER_HOSTS)
            transport = DefaultLiveUpstreamTransport(stream_opener=loopback_opener)
            conn = await transport.connect(
                "wss://api.openai.com/v1/realtime?model=gpt-realtime",
                headers={"Authorization": "Bearer sk-loopback-secret-9999"},
                connect_timeout=3.0,
                idle_timeout=3.0,
                extra_secrets=("sk-loopback-secret-9999",),
            )
            self.assertEqual(
                received_headers.get("authorization"),
                "Bearer sk-loopback-secret-9999",
            )

            # Message 0 arrived coalesced with AcceptConnection
            msg0 = await conn.recv_json()
            self.assertEqual(msg0, {"seq": 0, "hello": "world"})

            # Ask server to send fragmented TextMessage interrupted by Ping
            await conn.send_json({"cmd": "send_fragmented_with_ping"})
            frag_msg = await conn.recv_json()
            self.assertEqual(frag_msg, {"part1": "namaste", "part2": "ji"})
            await asyncio.wait_for(pong_received.wait(), timeout=2.0)
            self.assertEqual(pong_payloads, [b"hb-1"])

            # Ask server to coalesce two messages + CloseConnection
            await conn.send_json({"cmd": "send_two_and_close"})
            self.assertEqual(await conn.recv_json(), {"seq": 2})
            self.assertEqual(await conn.recv_json(), {"seq": 3})
            self.assertIsNone(await conn.recv_json())
            await conn.close()
            self.assertEqual(len(received_client_msgs), 2)
        finally:
            server.close()
            await server.wait_closed()

    async def test_reject_401_scrubs_extra_secrets_and_oversized_4mib_rejected(self) -> None:
        secret = "my-custom-live-secret-key-8844"

        async def reject_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            srv = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
            try:
                data = await reader.read(65536)
                srv.receive_data(data)
                for ev in srv.events():
                    if isinstance(ev, Request):
                        body = f"Invalid credential {secret} and Bearer sk-abcdef1234567890".encode()
                        rej = srv.send(
                            RejectConnection(
                                status_code=401,
                                headers=[(b"content-type", b"text/plain")],
                                has_body=True,
                            )
                        )
                        part1 = srv.send(RejectData(data=body[:20], body_finished=False))
                        part2 = srv.send(RejectData(data=body[20:], body_finished=True))
                        writer.write(rej)
                        await writer.drain()
                        writer.write(part1)
                        await writer.drain()
                        await asyncio.sleep(0.01)
                        writer.write(part2)
                        await writer.drain()
                        return
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(reject_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def opener(host: str, port_arg: int, ssl: Any = None):
            _ = (host, port_arg, ssl)
            return await asyncio.open_connection("127.0.0.1", port)

        try:
            transport = DefaultLiveUpstreamTransport(stream_opener=opener)
            with self.assertRaises(BiographerAppError) as ctx:
                await transport.connect(
                    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
                    headers={"x-goog-api-key": secret},
                    connect_timeout=3.0,
                    extra_secrets=(secret,),
                )
            self.assertEqual(ctx.exception.status_code, 401)
            self.assertEqual(ctx.exception.code, "LLM_AUTH_ERROR")
            self.assertNotIn(secret, ctx.exception.message)
            self.assertNotIn("sk-abcdef1234567890", ctx.exception.message)
            self.assertIn("[REDACTED]", ctx.exception.message)
        finally:
            server.close()
            await server.wait_closed()

        # Oversized (> 4 MiB) fragmented TextMessage rejection
        async def big_frame_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            srv = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
            try:
                data = await reader.read(65536)
                srv.receive_data(data)
                for ev in srv.events():
                    if isinstance(ev, Request):
                        writer.write(srv.send(AcceptConnection()))
                        await writer.drain()
                        half = "a" * (MAX_WS_MESSAGE_BYTES // 2 + 1024)
                        writer.write(
                            srv.send(
                                TextMessage(
                                    data=half,
                                    frame_finished=True,
                                    message_finished=False,
                                )
                            )
                        )
                        writer.write(
                            srv.send(
                                TextMessage(
                                    data=half,
                                    frame_finished=True,
                                    message_finished=True,
                                )
                            )
                        )
                        await writer.drain()
                        return
            finally:
                writer.close()
                await writer.wait_closed()

        big_srv = await asyncio.start_server(big_frame_handler, "127.0.0.1", 0)
        big_port = big_srv.sockets[0].getsockname()[1]

        async def big_opener(host: str, port_arg: int, ssl: Any = None):
            _ = (host, port_arg, ssl)
            return await asyncio.open_connection("127.0.0.1", big_port)

        try:
            conn = await WsprotoUpstreamConnection.connect(
                "wss://api.openai.com/v1/realtime?model=gpt-realtime",
                headers={"Authorization": "Bearer sk-bigtest1234567890"},
                stream_opener=big_opener,
                idle_timeout=3.0,
            )
            with self.assertRaises(BiographerAppError) as big_ctx:
                await conn.recv_json()
            self.assertEqual(big_ctx.exception.status_code, 502)
            self.assertEqual(big_ctx.exception.code, "LLM_UPSTREAM_ERROR")
            self.assertIn("4 MiB", big_ctx.exception.message)
        finally:
            big_srv.close()
            await big_srv.wait_closed()

    async def test_timeouts_binary_json_and_concurrent_writes(self) -> None:
        async def slow_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            srv = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
            try:
                data = await reader.read(65536)
                srv.receive_data(data)
                for ev in srv.events():
                    if isinstance(ev, Request):
                        writer.write(srv.send(AcceptConnection()))
                        # Send UTF-8 JSON inside BytesMessage
                        payload_b = json.dumps({"ok": True}).encode("utf-8")
                        writer.write(srv.send(BytesMessage(data=payload_b)))
                        await writer.drain()
                        await asyncio.sleep(0.4)
                        return
            finally:
                writer.close()
                await writer.wait_closed()

        srv = await asyncio.start_server(slow_handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]

        async def opener(host: str, port_arg: int, ssl: Any = None):
            _ = (host, port_arg, ssl)
            return await asyncio.open_connection("127.0.0.1", port)

        try:
            conn = await WsprotoUpstreamConnection.connect(
                "wss://api.openai.com/v1/realtime?model=gpt-realtime",
                headers={"Authorization": "Bearer sk-timeout-secret-1234"},
                stream_opener=opener,
                connect_timeout=2.0,
                idle_timeout=0.08,
                extra_secrets=("sk-timeout-secret-1234",),
            )
            # First recv gets BytesMessage JSON
            self.assertEqual(await conn.recv_json(), {"ok": True})
            # Concurrent send_json calls under write lock succeed
            await asyncio.gather(
                conn.send_json({"i": 1}),
                conn.send_json({"i": 2}),
                conn.send_json({"i": 3}),
            )
            # Second recv hits idle_timeout
            with self.assertRaises(BiographerAppError) as ctx:
                await conn.recv_json()
            self.assertEqual(ctx.exception.status_code, 502)
            self.assertEqual(ctx.exception.code, "LLM_UPSTREAM_ERROR")
            await conn.close()
        finally:
            srv.close()
            await srv.wait_closed()


class TestLiveProviderAdapters(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.config = AppConfig()

    async def test_gemini_adapter_setup_voice_priming_and_normalization(self) -> None:
        secret = "AIzaGeminiLiveSecretTest123456"
        spy_conn = _SpyConnection(incoming=[{"setupComplete": {}}])
        spy_transport = _SpyTransport(spy_conn)
        adapter = GeminiLiveAdapter(spy_transport, self.config)

        conn = await adapter.open_session(
            api_key=secret,
            model="gemini-2.5-flash-native-audio-preview-12-2025",
            system_instruction="Always speak politely using aap.",
            voice="Aoede",
        )
        self.assertIs(conn, spy_conn)
        self.assertEqual(len(spy_transport.calls), 1)
        call = spy_transport.calls[0]
        self.assertEqual(
            call["url"],
            "wss://generativelanguage.googleapis.com"
            "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
        )
        self.assertNotIn("key=", call["url"])
        self.assertEqual(call["headers"], {"x-goog-api-key": secret})

        setup_msg = spy_conn.sent[0]["setup"]
        self.assertEqual(
            setup_msg["model"],
            "models/gemini-2.5-flash-native-audio-preview-12-2025",
        )
        self.assertEqual(
            setup_msg["generationConfig"]["responseModalities"], ["AUDIO"]
        )
        self.assertEqual(
            setup_msg["generationConfig"]["speechConfig"]["voiceConfig"][
                "prebuiltVoiceConfig"
            ]["voiceName"],
            "Aoede",
        )
        self.assertEqual(setup_msg["inputAudioTranscription"], {})
        self.assertEqual(setup_msg["outputAudioTranscription"], {})
        self.assertEqual(
            setup_msg["systemInstruction"]["parts"][0]["text"],
            "Always speak politely using aap.",
        )

        # Audio send & non-generating resume priming (turnComplete=False)
        pcm = _pcm16_from_samples([100, 200, -100, -200])
        await adapter.send_audio(conn, pcm)
        self.assertEqual(
            spy_conn.sent[1]["realtimeInput"]["audio"]["mimeType"],
            "audio/pcm;rate=16000",
        )
        self.assertEqual(
            base64.b64decode(spy_conn.sent[1]["realtimeInput"]["audio"]["data"]),
            pcm,
        )

        await adapter.send_text(conn, "Recap context", turn_complete=False)
        self.assertEqual(spy_conn.sent[2]["clientContent"]["turnComplete"], False)
        await adapter.send_text(conn, "User speaks", turn_complete=True)
        self.assertEqual(spy_conn.sent[3]["clientContent"]["turnComplete"], True)

        # Normalize Gemini events (skips thought parts, maps audio, transcripts, interrupted, turnComplete)
        raw = {
            "serverContent": {
                "interrupted": True,
                "modelTurn": {
                    "parts": [
                        {"thought": True, "text": "internal thought"},
                        {
                            "inlineData": {
                                "mimeType": "audio/pcm;rate=24000",
                                "data": base64.b64encode(b"\x01\x02").decode("ascii"),
                            }
                        },
                    ]
                },
                "inputTranscription": {"text": "Haan Nani ki yaad"},
                "outputTranscription": {"text": "Zaroor, bataiye"},
                "turnComplete": True,
            }
        }
        normalized = adapter.normalize_event(raw)
        types = [e["type"] for e in normalized]
        self.assertEqual(
            types,
            [
                "interrupted",
                "audio.delta",
                "user.transcript.delta",
                "assistant.transcript.delta",
                "turn.complete",
            ],
        )
        self.assertEqual(normalized[1]["sample_rate"], 24000)

        # Error normalization scrubs secret
        err_ev = adapter.normalize_event(
            {"error": {"code": 401, "message": f"Bad key {secret}"}}
        )
        self.assertEqual(err_ev[0]["code"], "LLM_AUTH_ERROR")
        self.assertNotIn(secret, err_ev[0]["message"])

    async def test_gemini_setup_timeout_and_error_closes_conn(self) -> None:
        secret = "AIzaTimeoutSecret123456"
        cfg = AppConfig(live_setup_timeout_seconds=0.05)
        spy_conn = _SpyConnection(incoming=[TimeoutError("slow setup")])
        adapter = GeminiLiveAdapter(_SpyTransport(spy_conn), cfg)
        with self.assertRaises(BiographerAppError) as ctx:
            await adapter.open_session(api_key=secret)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertTrue(spy_conn.closed)

    async def test_openai_adapter_resampling_cancel_guard_priming_and_ga_beta_events(self) -> None:
        secret = "sk-OpenAIRealtimeTestSecret123456"
        spy_conn = _SpyConnection()
        spy_transport = _SpyTransport(spy_conn)
        adapter = OpenAIRealtimeAdapter(spy_transport, self.config)

        conn = await adapter.open_session(
            api_key=secret,
            model="gpt-realtime",
            instructions="Warm respectful Hindi biographer.",
        )
        self.assertEqual(
            spy_transport.calls[0]["url"],
            "wss://api.openai.com/v1/realtime?model=gpt-realtime",
        )
        self.assertEqual(
            spy_transport.calls[0]["headers"],
            {"Authorization": f"Bearer {secret}"},
        )
        session_update = spy_conn.sent[0]
        self.assertEqual(session_update["type"], "session.update")
        sess = session_update["session"]
        self.assertEqual(sess["type"], "realtime")
        self.assertEqual(sess["output_modalities"], ["audio"])
        self.assertEqual(
            sess["audio"]["input"]["transcription"],
            {"model": "gpt-4o-mini-transcribe"},
        )
        self.assertEqual(
            sess["audio"]["input"]["turn_detection"],
            {"type": "server_vad", "create_response": True, "interrupt_response": True},
        )
        self.assertEqual(sess["audio"]["output"]["voice"], "marin")
        self.assertFalse(adapter.response_active)

        # cancel_response before active response MUST be a no-op
        await adapter.cancel_response(conn)
        self.assertEqual(len(spy_conn.sent), 1)

        # 16kHz -> 24kHz stateful resample on send_audio
        pcm_16k = _pcm16_from_samples([i * 10 for i in range(320)])
        await adapter.send_audio(conn, pcm_16k)
        append_msg = spy_conn.sent[1]
        self.assertEqual(append_msg["type"], "input_audio_buffer.append")
        decoded_24k = base64.b64decode(append_msg["audio"])
        self.assertEqual(len(decoded_24k), 480 * 2)

        # Resume priming: create_response=False sends conversation.item.create only
        await adapter.send_text(conn, "Previous context", create_response=False)
        self.assertEqual(spy_conn.sent[2]["type"], "conversation.item.create")
        self.assertEqual(len(spy_conn.sent), 3)

        # Active turn: create_response=True sends conversation.item.create + response.create
        await adapter.send_text(conn, "Tell me about Lucknow", create_response=True)
        self.assertEqual(spy_conn.sent[3]["type"], "conversation.item.create")
        self.assertEqual(spy_conn.sent[4], {"type": "response.create"})

        # GA response.created activates response_active
        self.assertEqual(
            adapter.normalize_event(
                {"type": "response.created", "response": {"id": "resp_1"}}
            ),
            [{"type": "response.created", "response_id": "resp_1"}],
        )
        self.assertTrue(adapter.response_active)

        # Cancel sends response.cancel once, second cancel is no-op
        await adapter.cancel_response(conn)
        await adapter.cancel_response(conn)
        self.assertEqual(spy_conn.sent[5], {"type": "response.cancel"})
        self.assertEqual(len(spy_conn.sent), 6)
        self.assertFalse(adapter.response_active)

        # Beta response.audio.delta also marks response_active=True
        beta_audio = adapter.normalize_event(
            {"type": "response.audio.delta", "delta": "AAAA"}
        )
        self.assertEqual(
            beta_audio,
            [{"type": "audio.delta", "data": "AAAA", "sample_rate": 24000}],
        )
        self.assertTrue(adapter.response_active)

        # GA output_audio, transcripts, speech_started, and response.done
        self.assertEqual(
            adapter.normalize_event(
                {"type": "response.output_audio.delta", "delta": "BBBB"}
            ),
            [{"type": "audio.delta", "data": "BBBB", "sample_rate": 24000}],
        )
        self.assertEqual(
            adapter.normalize_event(
                {"type": "response.output_audio_transcript.delta", "delta": "Ji "}
            ),
            [{"type": "assistant.transcript.delta", "text": "Ji "}],
        )
        self.assertEqual(
            adapter.normalize_event(
                {"type": "response.audio_transcript.delta", "delta": "bataiye"}
            ),
            [{"type": "assistant.transcript.delta", "text": "bataiye"}],
        )
        self.assertEqual(
            adapter.normalize_event(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "transcript": "Lucknow mein",
                }
            ),
            [{"type": "user.transcript.done", "text": "Lucknow mein"}],
        )
        self.assertEqual(
            adapter.normalize_event({"type": "input_audio_buffer.speech_started"}),
            [{"type": "speech.started"}],
        )
        self.assertEqual(
            adapter.normalize_event(
                {"type": "response.done", "response": {"status": "completed"}}
            ),
            [{"type": "turn.complete", "status": "completed"}],
        )
        self.assertFalse(adapter.response_active)

        # Benign response_cancel_not_active suppressed; real errors scrubbed
        self.assertEqual(
            adapter.normalize_event(
                {
                    "type": "error",
                    "error": {
                        "code": "response_cancel_not_active",
                        "message": "No active response",
                    },
                }
            ),
            [],
        )
        real_err = adapter.normalize_event(
            {
                "type": "error",
                "error": {
                    "code": "invalid_api_key",
                    "message": f"Rejected key {secret}",
                },
            }
        )
        self.assertEqual(real_err[0]["code"], "LLM_AUTH_ERROR")
        self.assertNotIn(secret, real_err[0]["message"])

    async def test_security_ssrf_crlf_key_and_unsupported_anthropic(self) -> None:
        spy_transport = _SpyTransport(_SpyConnection())
        with self.assertRaises(BiographerAppError) as anth_ctx:
            create_live_provider_adapter("anthropic", spy_transport, self.config)
        self.assertEqual(anth_ctx.exception.status_code, 422)
        self.assertEqual(anth_ctx.exception.code, "UNSUPPORTED_LIVE_PROVIDER")

        gemini = GeminiLiveAdapter(spy_transport, self.config)
        openai = OpenAIRealtimeAdapter(spy_transport, self.config)

        for bad_key in ("", "   ", "sk-line1\r\nInjected: bad", "non-ascii-\u0928"):
            with self.assertRaises(BiographerAppError) as key_ctx:
                await openai.open_session(api_key=bad_key)
            self.assertEqual(key_ctx.exception.status_code, 401)
            self.assertEqual(key_ctx.exception.code, "LLM_AUTH_ERROR")

        bad_urls = [
            "ws://api.openai.com/v1/realtime",
            "https://api.openai.com/v1/realtime",
            "wss://127.0.0.1/v1/realtime",
            "wss://evil.example.com/v1/realtime",
            "wss://api.openai.com:8443/v1/realtime",
            "wss://user:pass@api.openai.com/v1/realtime",
            "wss://api.openai.com/v1/realtime?key=sk-leak1234567890",
            "wss://api.openai.com/v1/evil",
        ]
        for bad_url in bad_urls:
            with self.assertRaises(BiographerAppError) as url_ctx:
                await openai.open_session(
                    api_key="sk-validkey1234567890",
                    base_url=bad_url,
                )
            self.assertEqual(url_ctx.exception.status_code, 422)
            self.assertEqual(url_ctx.exception.code, "INVALID_PROVIDER_URL")
            self.assertNotIn("sk-validkey1234567890", url_ctx.exception.message)

        with self.assertRaises(BiographerAppError) as g_url_ctx:
            await gemini.open_session(
                api_key="AIzaValidKey1234567890",
                base_url="wss://generativelanguage.googleapis.com/ws/evil?key=AIzaValidKey1234567890",
            )
        self.assertEqual(g_url_ctx.exception.status_code, 422)
        self.assertEqual(g_url_ctx.exception.code, "INVALID_PROVIDER_URL")
        self.assertNotIn("AIzaValidKey1234567890", g_url_ctx.exception.message)

        # DefaultLiveUpstreamTransport rejects non-allowlisted / loopback hosts directly
        default_transport = DefaultLiveUpstreamTransport()
        with self.assertRaises(BiographerAppError) as dt_ctx:
            await default_transport.connect(
                "wss://127.0.0.1/v1/realtime",
                headers={"Authorization": "Bearer sk-secret1234567890"},
            )
        self.assertEqual(dt_ctx.exception.status_code, 422)
        self.assertEqual(dt_ctx.exception.code, "INVALID_PROVIDER_URL")

    async def test_openai_update_instructions_and_gemini_non_turn_complete_language_priming(self) -> None:
        o_conn = _SpyConnection()
        openai = OpenAIRealtimeAdapter(_SpyTransport(o_conn), self.config)
        await openai.open_session(
            api_key="sk-OpenAIUpdateTest123456",
            instructions="Initial Hinglish instructions.",
        )
        self.assertEqual(len(o_conn.sent), 1)

        # update_instructions emits session.update with updated instructions
        await openai.update_instructions(o_conn, "Respond in warm, natural, empathetic English.")
        self.assertEqual(len(o_conn.sent), 2)
        self.assertEqual(
            o_conn.sent[1],
            {
                "type": "session.update",
                "session": {
                    "instructions": "Respond in warm, natural, empathetic English.",
                },
            },
        )

        # Empty/whitespace or closed connection are safe no-ops
        await openai.update_instructions(o_conn, "   ")
        self.assertEqual(len(o_conn.sent), 2)
        await o_conn.close()
        await openai.update_instructions(o_conn, "Should not send when closed")
        self.assertEqual(len(o_conn.sent), 2)

        # Gemini non-turn-complete priming works for adaptive language updates and guards closed/whitespace
        g_conn = _SpyConnection(incoming=[{"setupComplete": {}}])
        gemini = GeminiLiveAdapter(_SpyTransport(g_conn), self.config)
        await gemini.open_session(
            api_key="AIzaGeminiPrimingTest123456",
            system_instruction="Initial Hinglish instructions.",
        )
        await gemini.send_text(
            g_conn,
            "[Language preference updated to 'english'. Respond in English.]",
            turn_complete=False,
        )
        self.assertEqual(len(g_conn.sent), 2)
        self.assertEqual(g_conn.sent[1]["clientContent"]["turnComplete"], False)
        self.assertIn(
            "english",
            g_conn.sent[1]["clientContent"]["turns"][0]["parts"][0]["text"],
        )
        await gemini.send_text(g_conn, "   ", turn_complete=False)
        self.assertEqual(len(g_conn.sent), 2)
        await g_conn.close()
        await gemini.send_text(g_conn, "Closed priming", turn_complete=False)
        self.assertEqual(len(g_conn.sent), 2)


if __name__ == "__main__":
    unittest.main()
