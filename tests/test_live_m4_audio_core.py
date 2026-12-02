"""Real Chrome Playwright tests for M4-web-audio-core (pcm-worklet, live_audio, audio, api)."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import sync_playwright

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _make_pcm16_sine(
    *,
    sample_rate: int = 24000,
    duration_ms: int = 1200,
    freq_hz: float = 330.0,
    amplitude: float = 0.25,
) -> bytes:
    total_samples = int(sample_rate * duration_ms / 1000)
    samples = []
    for i in range(total_samples):
        val = amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)
        pcm = max(-32768, min(32767, int(round(val * 32767))))
        samples.append(pcm)
    return struct.pack(f"<{len(samples)}h", *samples)


class _M4TestHarnessServer:
    """Live FastAPI + Uvicorn HTTP/WS server serving real web/ static assets."""

    def __init__(self) -> None:
        self.received_starts: list[dict[str, Any]] = []
        self.received_json_by_session: dict[str, list[dict[str, Any]]] = {}
        self.received_binary_by_session: dict[str, list[bytes]] = {}
        self.rest_requests: list[dict[str, Any]] = []
        self.ws_connections: dict[str, list[WebSocket]] = {}
        self.auto_stream_audio: bool = False
        self.send_stale_after_bargein: bool = False
        self.loop: asyncio.AbstractEventLoop | None = None

        app = FastAPI()
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> HTMLResponse:
            return HTMLResponse(
                """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>M4 Live Audio Harness</title>
  <link rel="icon" href="data:," />
</head>
<body>
  <button id="unlock-btn" type="button">Unlock</button>
  <script type="module">
    import { createLiveSessionClient, PcmPlayer } from "/static/js/live_audio.js";
    import { createAudioController } from "/static/js/audio.js";
    import { pauseSession, resumeSession, buildLiveWsUrl } from "/static/js/api.js";
    window.__m4 = {
      createLiveSessionClient,
      PcmPlayer,
      createAudioController,
      pauseSession,
      resumeSession,
      buildLiveWsUrl,
    };
  </script>
</body>
</html>"""
            )

        @app.post("/api/v1/sessions/{session_id}/pause")
        async def test_pause(session_id: str, request: Request) -> JSONResponse:
            body = await request.json()
            self.rest_requests.append({"op": "pause", "session_id": session_id, "body": body})
            return JSONResponse({"session_id": session_id, "status": "paused", "echo": body})

        @app.post("/api/v1/sessions/{session_id}/resume")
        async def test_resume(session_id: str, request: Request) -> JSONResponse:
            body = await request.json()
            self.rest_requests.append({"op": "resume", "session_id": session_id, "body": body})
            return JSONResponse({"session_id": session_id, "status": "active", "echo": body})

        @app.websocket("/api/v1/sessions/{session_id}/live")
        async def test_live_ws(websocket: WebSocket, session_id: str) -> None:
            self.loop = asyncio.get_running_loop()
            await websocket.accept()
            self.ws_connections.setdefault(session_id, []).append(websocket)
            json_log = self.received_json_by_session.setdefault(session_id, [])
            bin_log = self.received_binary_by_session.setdefault(session_id, [])
            stream_task: asyncio.Task[None] | None = None
            active_response_id = "resp-greet-1"
            interrupted = asyncio.Event()

            async def stream_pcm_response(response_id: str) -> None:
                await websocket.send_json(
                    {
                        "type": "live.state",
                        "state": "assistant_speaking",
                        "response_id": response_id,
                    }
                )
                pcm = _make_pcm16_sine(sample_rate=24000, duration_ms=1600, amplitude=0.25)
                # Send 20 x 80ms chunks (3840 bytes each) paced every 40ms
                chunk_size = 3840
                for off in range(0, len(pcm), chunk_size):
                    if interrupted.is_set():
                        return
                    chunk = pcm[off : off + chunk_size]
                    await websocket.send_json(
                        {
                            "type": "audio.output.delta",
                            "response_id": response_id,
                            "sample_rate": 24000,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                    await asyncio.sleep(0.04)
                if not interrupted.is_set():
                    await websocket.send_json(
                        {"type": "audio.output.done", "response_id": response_id}
                    )
                    await websocket.send_json({"type": "live.state", "state": "listening"})

            try:
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    if msg.get("bytes") is not None:
                        bin_log.append(bytes(msg["bytes"]))
                    elif msg.get("text") is not None:
                        data = json.loads(msg["text"])
                        json_log.append(data)
                        msg_type = data.get("type")
                        if msg_type == "session.start":
                            self.received_starts.append(data)
                            if session_id.startswith("sess-hold-ready"):
                                continue
                            await websocket.send_json(
                                {
                                    "type": "session.ready",
                                    "session_id": session_id,
                                    "profile_id": data.get("profile_id"),
                                    "provider": data.get("provider") or "local",
                                    "model": data.get("model"),
                                    "interaction_mode": data.get("interaction_mode") or "live_audio",
                                    "language_mode": data.get("language_mode") or "auto",
                                    "status": "active",
                                    "capabilities": data.get("client_capabilities") or {},
                                }
                            )
                            if self.auto_stream_audio:
                                interrupted.clear()
                                stream_task = asyncio.create_task(
                                    stream_pcm_response(active_response_id)
                                )
                        elif msg_type == "barge_in":
                            interrupted.set()
                            if stream_task and not stream_task.done():
                                stream_task.cancel()
                            rid = data.get("response_id") or active_response_id
                            await websocket.send_json(
                                {
                                    "type": "assistant.interrupted",
                                    "response_id": rid,
                                    "reason": data.get("reason") or "barge_in",
                                }
                            )
                            if self.send_stale_after_bargein:
                                stale_pcm = _make_pcm16_sine(
                                    sample_rate=24000, duration_ms=200, amplitude=0.25
                                )
                                await websocket.send_json(
                                    {
                                        "type": "audio.output.delta",
                                        "response_id": rid,
                                        "sample_rate": 24000,
                                        "data": base64.b64encode(stale_pcm).decode("ascii"),
                                    }
                                )
                            await websocket.send_json({"type": "live.state", "state": "listening"})
                        elif msg_type == "ping":
                            await websocket.send_json({"type": "pong", "ts": data.get("ts")})
            except WebSocketDisconnect:
                pass
            finally:
                if stream_task and not stream_task.done():
                    stream_task.cancel()

        self.app = app
        self.srv = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning")
        )
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.base_url = ""

    def __enter__(self) -> _M4TestHarnessServer:
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while not self.srv.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Harness Uvicorn server failed to start.")
            time.sleep(0.02)
        port = self.srv.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *_exc: object) -> None:
        self.srv.should_exit = True
        self.thread.join(timeout=5.0)


def _launch_chrome(playwright):
    return playwright.chromium.launch(
        executable_path="/usr/bin/google-chrome",
        headless=True,
        args=[
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
        ],
    )


class TestM4WebAudioCore(unittest.TestCase):
    @staticmethod
    def _attach_error_listeners(page):
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        return console_errors, page_errors

    def test_worklet_resampler_rates_unlock_and_pcm_player_odd_carry_fade(self) -> None:
        """Verify arbitrary sampleRate worklet resampling (24k/44.1k/48k->16k), sync unlock, odd-byte carry reset, and <100ms fade flush."""
        with _M4TestHarnessServer() as srv:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = browser.new_context(permissions=["microphone"])
                page = context.new_page()
                console_errors, page_errors = self._attach_error_listeners(page)
                try:
                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_function("() => Boolean(window.__m4)")

                    # 1. Verify BiographerPcmProcessor fractional resampler at 24000, 44100, and 48000 Hz
                    resampler_results = page.evaluate(
                        """async () => {
                            const rates = [24000, 44100, 48000];
                            const out = {};
                            for (const sr of rates) {
                                const offline = new OfflineAudioContext(1, sr, sr);
                                await offline.audioWorklet.addModule('/static/js/pcm-worklet.js');
                                const osc = offline.createOscillator();
                                osc.frequency.value = 400;
                                const gain = offline.createGain();
                                gain.gain.value = 0.5;
                                const node = new AudioWorkletNode(offline, 'biographer-pcm-processor');
                                const frames = [];
                                node.port.onmessage = (evt) => {
                                    if (evt.data && evt.data.pcm16) {
                                        frames.push({
                                            bytes: evt.data.pcm16.byteLength,
                                            rms: evt.data.rms,
                                        });
                                    }
                                };
                                osc.connect(gain);
                                gain.connect(node);
                                node.connect(offline.destination);
                                osc.start(0);
                                await offline.startRendering();
                                await new Promise((r) => setTimeout(r, 30));
                                const totalSamples = frames.reduce((acc, f) => acc + f.bytes / 2, 0);
                                const avgRms = frames.reduce((acc, f) => acc + f.rms, 0) / Math.max(1, frames.length);
                                out[sr] = {
                                    frameCount: frames.length,
                                    firstFrameBytes: frames[0] ? frames[0].bytes : 0,
                                    totalSamples,
                                    avgRms,
                                };
                            }
                            return out;
                        }"""
                    )
                    for sr_key in ("24000", "44100", "48000"):
                        info = resampler_results[sr_key]
                        self.assertEqual(info["firstFrameBytes"], 640)
                        self.assertGreaterEqual(info["totalSamples"], 15800)
                        self.assertLessEqual(info["totalSamples"], 16100)
                        self.assertGreater(info["avgRms"], 0.30)

                    # 2. Verify synchronous unlockAudio() inside click handler + PcmPlayer odd-byte carry & fencing & <100ms flush
                    page.evaluate(
                        """() => {
                            const client = window.__m4.createLiveSessionClient();
                            window.__testClient = client;
                            window.__unlockBtn = document.getElementById('unlock-btn');
                            window.__unlockBtn.addEventListener('click', () => {
                                window.__syncUnlockResult = client.unlockAudio();
                            });
                        }"""
                    )
                    page.click("#unlock-btn")
                    sync_unlock = page.evaluate("() => window.__syncUnlockResult")
                    self.assertEqual(sync_unlock["state"], "running")
                    self.assertTrue(sync_unlock["unlocked"])

                    player_result = page.evaluate(
                        """async () => {
                            const ctx = new AudioContext();
                            if (ctx.state === 'suspended') {
                                await ctx.resume();
                            }
                            const player = new window.__m4.PcmPlayer(ctx, { prebufferMs: 40, fadeMs: 12 });

                            // Build 1.2s of 24kHz PCM16 sine wave (57600 bytes) and split on odd byte lengths
                            const sampleRate = 24000;
                            const totalSamples = Math.floor(sampleRate * 1.2);
                            const raw = new Uint8Array(totalSamples * 2);
                            const view = new DataView(raw.buffer);
                            for (let i = 0; i < totalSamples; i += 1) {
                                const s = Math.round(0.25 * Math.sin((2 * Math.PI * 330 * i) / sampleRate) * 32767);
                                view.setInt16(i * 2, s, true);
                            }

                            const toB64 = (u8) => {
                                let bin = '';
                                for (let i = 0; i < u8.length; i += 1) bin += String.fromCharCode(u8[i]);
                                return btoa(bin);
                            };

                            // Odd splits: 1001, 1003, 999... leaving an odd trailing byte on chunk 1, resolved on chunk 2, plus dangling odd byte before flush!
                            const r1a = player.enqueueBase64(toB64(raw.subarray(0, 1001)), 'resp-1', 24000);
                            const r1b = player.enqueueBase64(toB64(raw.subarray(1001, 4000)), 'resp-1', 24000);
                            // Also enqueue trailing 1-byte carry that must be cleared on flush!
                            const r1c = player.enqueueBase64(toB64(raw.subarray(4000, 4001)), 'resp-1', 24000);
                            const activeBeforeFlush = player.activeSources;

                            const t0 = performance.now();
                            player.flush();
                            // Wait 60ms (< 100ms requirement) and check drained
                            await new Promise((r) => setTimeout(r, 60));
                            const elapsedFlushMs = performance.now() - t0;
                            const activeAfterFlush = player.activeSources;

                            // Stale response_id must be dropped
                            const staleAttempt = player.enqueueBase64(toB64(raw.subarray(4001, 8001)), 'resp-1', 24000);
                            const activeAfterStale = player.activeSources;

                            // New response_id must work cleanly with reset 1-byte carry (even bytes -> exact samples)
                            const freshAttempt = player.enqueueBase64(toB64(raw.subarray(0, 3200)), 'resp-2', 24000);
                            const activeAfterFresh = player.activeSources;
                            player.flush({ immediate: true });
                            await ctx.close();

                            return {
                                r1a, r1b, r1c,
                                activeBeforeFlush,
                                activeAfterFlush,
                                elapsedFlushMs,
                                staleAttempt,
                                activeAfterStale,
                                freshAttempt,
                                activeAfterFresh,
                            };
                        }"""
                    )
                    self.assertTrue(player_result["r1a"]["enqueued"])
                    self.assertTrue(player_result["r1b"]["enqueued"])
                    self.assertTrue(player_result["r1c"]["carried"])
                    self.assertGreater(player_result["activeBeforeFlush"], 0)
                    self.assertEqual(player_result["activeAfterFlush"], 0)
                    self.assertLess(player_result["elapsedFlushMs"], 100.0)
                    self.assertTrue(player_result["staleAttempt"]["dropped"])
                    self.assertEqual(player_result["activeAfterStale"], 0)
                    self.assertTrue(player_result["freshAttempt"]["enqueued"])
                    self.assertEqual(player_result["freshAttempt"]["samples"], 1600)
                    self.assertGreater(player_result["activeAfterFresh"], 0)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    browser.close()

    def test_live_vad_bargein_echo_rejection_and_fake_mic_stability(self) -> None:
        """Verify real MediaStream->AudioWorkletNode->VAD barge-in, stale response drop, <80ms fake-click & echo rejection, and Chrome fake mic."""
        with _M4TestHarnessServer() as srv:
            srv.auto_stream_audio = True
            srv.send_stale_after_bargein = True
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = browser.new_context(permissions=["microphone"])
                page = context.new_page()
                console_errors, page_errors = self._attach_error_listeners(page)
                try:
                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_function("() => Boolean(window.__m4)")

                    # Setup client + controllable Web Audio MediaStreamAudioDestinationNode inside click gesture
                    page.evaluate(
                        """() => {
                            window.__events = {
                                ready: [],
                                interrupted: [],
                                state: [],
                            };
                            const client = window.__m4.createLiveSessionClient({
                                onSessionReady: (m) => window.__events.ready.push(m),
                                onAssistantInterrupted: (m) => window.__events.interrupted.push(m),
                                onStateChange: (m) => window.__events.state.push(m),
                            });
                            window.__client = client;
                            document.getElementById('unlock-btn').addEventListener('click', () => {
                                client.unlockAudio();
                                const micCtx = new AudioContext();
                                const osc = micCtx.createOscillator();
                                osc.frequency.value = 380;
                                const gain = micCtx.createGain();
                                gain.gain.value = 0.0;
                                const dest = micCtx.createMediaStreamDestination();
                                osc.connect(gain);
                                gain.connect(dest);
                                // Also pull via zero-gain sink so Chrome processes the mic graph deterministically
                                const sink = micCtx.createGain();
                                sink.gain.value = 0.0;
                                gain.connect(sink);
                                sink.connect(micCtx.destination);
                                osc.start();
                                window.__micSim = { micCtx, gain, dest, osc };
                            });
                        }"""
                    )
                    page.click("#unlock-btn")

                    conn_res = page.evaluate(
                        """async () => {
                            return await window.__client.connect({
                                sessionId: 'sess-vad-1',
                                profileId: 'prof-1',
                                action: 'greeting',
                                mediaStreamOverride: window.__micSim.dest.stream,
                            });
                        }"""
                    )
                    self.assertTrue(conn_res["connected"])
                    self.assertTrue(conn_res["micAvailable"])

                    # Wait until server 24kHz audio is actively playing in PcmPlayer
                    page.wait_for_function(
                        "() => window.__client.getDiagnostics().activeSources > 0",
                        timeout=4000,
                    )

                    # Probe 1: 60ms loud click (<80ms) must NOT trigger barge_in
                    page.evaluate(
                        """async () => {
                            window.__micSim.gain.gain.value = 0.40;
                            await new Promise((r) => setTimeout(r, 60));
                            window.__micSim.gain.gain.value = 0.0;
                            await new Promise((r) => setTimeout(r, 120));
                        }"""
                    )
                    diag_after_click = page.evaluate("() => window.__client.getDiagnostics()")
                    self.assertEqual(diag_after_click["bargeInCount"], 0)
                    self.assertGreater(diag_after_click["activeSources"], 0)

                    # Probe 2: Low-energy echo bleed (gain 0.06 -> RMS ~0.042) for 260ms must NOT trigger barge_in
                    page.evaluate(
                        """async () => {
                            window.__micSim.gain.gain.value = 0.06;
                            await new Promise((r) => setTimeout(r, 260));
                            window.__micSim.gain.gain.value = 0.0;
                            await new Promise((r) => setTimeout(r, 80));
                        }"""
                    )
                    diag_after_echo = page.evaluate("() => window.__client.getDiagnostics()")
                    self.assertEqual(diag_after_echo["bargeInCount"], 0)
                    self.assertEqual(len(srv.received_binary_by_session.get("sess-vad-1", [])), 0)

                    # Probe 3: Real sustained user double-talk speech burst (>= 380ms @ gain 0.35 -> RMS ~0.247)
                    # followed by 550ms silence to trigger input.commit!
                    barge_metrics = page.evaluate(
                        """async () => {
                            window.__micSim.gain.gain.value = 0.35;
                            const startWait = performance.now();
                            // Wait for client-originated barge_in to flush activeSources to 0
                            while (performance.now() - startWait < 1200) {
                                const d = window.__client.getDiagnostics();
                                if (d.bargeInCount >= 1 && d.activeSources === 0) {
                                    break;
                                }
                                await new Promise((r) => setTimeout(r, 15));
                            }
                            const flushElapsedMs = performance.now() - startWait;
                            const afterBarge = window.__client.getDiagnostics();
                            // Continue speaking to exceed 320ms utterance threshold, then go silent for 550ms
                            await new Promise((r) => setTimeout(r, 240));
                            window.__micSim.gain.gain.value = 0.0;
                            await new Promise((r) => setTimeout(r, 580));
                            return {
                                flushElapsedMs,
                                afterBarge,
                                afterCommit: window.__client.getDiagnostics(),
                                interruptedEvents: window.__events.interrupted,
                            };
                        }"""
                    )
                    self.assertEqual(barge_metrics["afterBarge"]["bargeInCount"], 1)
                    self.assertEqual(barge_metrics["afterBarge"]["activeSources"], 0)
                    # Total onset (160ms) + fade/flush (<100ms) well under 400ms
                    self.assertLess(barge_metrics["flushElapsedMs"], 450.0)
                    # Stale audio.output.delta sent by server for resp-greet-1 must be dropped!
                    self.assertEqual(barge_metrics["afterCommit"]["activeSources"], 0)
                    self.assertGreaterEqual(len(barge_metrics["interruptedEvents"]), 1)

                    # Verify server received session.start capabilities, barge_in, 16kHz PCM binary frames, and input.commit
                    self.assertGreaterEqual(len(srv.received_starts), 1)
                    caps = srv.received_starts[-1]["client_capabilities"]
                    self.assertEqual(caps["input_sample_rate"], 16000)
                    self.assertEqual(caps["output_sample_rate"], 24000)
                    self.assertTrue(caps["supports_audio_worklet"])
                    self.assertFalse(caps["has_tts_voices"])

                    json_msgs = srv.received_json_by_session["sess-vad-1"]
                    msg_types = [m["type"] for m in json_msgs]
                    self.assertIn("barge_in", msg_types)
                    self.assertIn("input.commit", msg_types)
                    bin_frames = srv.received_binary_by_session["sess-vad-1"]
                    self.assertGreater(len(bin_frames), 5)
                    self.assertTrue(all(len(f) == 640 for f in bin_frames))

                    # Verify setMuted(true) stops uplink frames without closing WS
                    pre_mute_count = len(srv.received_binary_by_session["sess-vad-1"])
                    page.evaluate(
                        """async () => {
                            window.__client.setMuted(true);
                            window.__micSim.gain.gain.value = 0.4;
                            await new Promise((r) => setTimeout(r, 250));
                            window.__micSim.gain.gain.value = 0.0;
                        }"""
                    )
                    diag_muted = page.evaluate("() => window.__client.getDiagnostics()")
                    self.assertTrue(diag_muted["muted"])
                    self.assertEqual(diag_muted["wsReadyState"], 1)
                    self.assertEqual(
                        len(srv.received_binary_by_session["sess-vad-1"]), pre_mute_count
                    )

                    # Teardown & INV-9 check
                    teardown_diag = page.evaluate(
                        """async () => {
                            window.__client.teardown();
                            const d = window.__client.getDiagnostics();
                            const tracks = window.__micSim.dest.stream.getTracks();
                            await window.__micSim.micCtx.close();
                            return {
                                diag: d,
                                allEnded: tracks.every((t) => t.readyState === 'ended'),
                            };
                        }"""
                    )
                    self.assertEqual(teardown_diag["diag"]["trackCount"], 0)
                    self.assertEqual(teardown_diag["diag"]["activeSources"], 0)
                    self.assertEqual(teardown_diag["diag"]["state"], "idle")
                    self.assertTrue(teardown_diag["allEnded"])

                    # Probe 4: Real Chrome fake-mic getUserMedia (no mediaStreamOverride) stability test
                    fake_mic_diag = page.evaluate(
                        """async () => {
                            const c2 = window.__m4.createLiveSessionClient();
                            c2.unlockAudio();
                            const res = await c2.connect({
                                sessionId: 'sess-fake-mic',
                                profileId: 'prof-1',
                                action: 'greeting',
                            });
                            await new Promise((r) => setTimeout(r, 900));
                            const d = c2.getDiagnostics();
                            c2.teardown();
                            const afterTeardown = c2.getDiagnostics();
                            return { res, d, afterTeardown };
                        }"""
                    )
                    self.assertTrue(fake_mic_diag["res"]["connected"])
                    self.assertTrue(fake_mic_diag["res"]["micAvailable"])
                    self.assertEqual(fake_mic_diag["d"]["bargeInCount"], 0)
                    self.assertEqual(fake_mic_diag["afterTeardown"]["trackCount"], 0)
                    self.assertEqual(fake_mic_diag["afterTeardown"]["activeSources"], 0)
                    fake_json_types = [
                        m["type"] for m in srv.received_json_by_session.get("sess-fake-mic", [])
                    ]
                    self.assertNotIn("barge_in", fake_json_types)
                    self.assertNotIn("input.commit", fake_json_types)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    browser.close()

    def test_mic_denial_fallback_epoch_fencing_audio_and_api_helpers(self) -> None:
        """Verify mic-denial graceful audio-out fallback, connectionEpoch fencing, audio.js voiceschanged, and api.js helpers."""
        with _M4TestHarnessServer() as srv:
            srv.auto_stream_audio = True
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                # Context without microphone permission, plus explicit getUserMedia rejection
                context = browser.new_context()
                page = context.new_page()
                console_errors, page_errors = self._attach_error_listeners(page)
                try:
                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_function("() => Boolean(window.__m4)")

                    # Test mic denial fallback -> WS still connects & plays server 24kHz audio
                    mic_denied_res = page.evaluate(
                        """async () => {
                            navigator.mediaDevices.getUserMedia = async () => {
                                throw new DOMException('Permission denied', 'NotAllowedError');
                            };
                            let micUnavailableCalled = false;
                            const client = window.__m4.createLiveSessionClient({
                                onMicUnavailable: () => { micUnavailableCalled = true; },
                            });
                            const res = await client.connect({
                                sessionId: 'sess-nomic',
                                profileId: 'prof-1',
                                action: 'greeting',
                            });
                            await new Promise((r) => setTimeout(r, 150));
                            const diag = client.getDiagnostics();

                            // Epoch fencing check: connect a new session immediately, ensure epoch increments & old cleans up
                            const res2 = await client.connect({
                                sessionId: 'sess-epoch-2',
                                profileId: 'prof-1',
                                action: 'listen',
                                skipMic: true,
                            });
                            const diag2 = client.getDiagnostics();
                            client.teardown();
                            return { res, micUnavailableCalled, diag, res2, diag2 };
                        }"""
                    )
                    self.assertTrue(mic_denied_res["res"]["connected"])
                    self.assertFalse(mic_denied_res["res"]["micAvailable"])
                    self.assertTrue(mic_denied_res["micUnavailableCalled"])
                    self.assertGreater(mic_denied_res["diag"]["activeSources"], 0)
                    self.assertTrue(mic_denied_res["res2"]["connected"])
                    self.assertGreater(
                        mic_denied_res["diag2"]["connectionEpoch"],
                        mic_denied_res["diag"]["connectionEpoch"],
                    )

                    # Test audio.js voiceschanged & fail-fast headless Chrome speakText + api.js pause/resume/WS URL
                    helper_res = page.evaluate(
                        """async () => {
                            const audioCtrl = window.__m4.createAudioController();
                            const speakResult = audioCtrl.speakText('Namaste');
                            const voicesReady = audioCtrl.hasVoicesReady();
                            let listenerTriggered = false;
                            const unsub = audioCtrl.onVoicesChanged(() => { listenerTriggered = true; });
                            window.speechSynthesis?.dispatchEvent?.(new Event('voiceschanged'));
                            unsub();

                            const wsUrl = window.__m4.buildLiveWsUrl('sess-api-1');
                            const pauseRes = await window.__m4.pauseSession('sess-api-1', {
                                profile_id: 'prof-1',
                                draft_user_text: 'Bachpan mein',
                            });
                            const resumeRes = await window.__m4.resumeSession('sess-api-1', {
                                profile_id: 'prof-1',
                                selected_thread: 'Nani',
                            });
                            return {
                                speakResult,
                                voicesReady,
                                listenerTriggered,
                                wsUrl,
                                pauseRes,
                                resumeRes,
                                hasMethods: [
                                    'isSupported', 'isRecording', 'isSpeechRecognitionSupported',
                                    'startRecording', 'stopRecording', 'speakText',
                                    'hasVoicesReady', 'getVoices', 'onVoicesChanged'
                                ].every((k) => k in audioCtrl),
                            };
                        }"""
                    )
                    self.assertFalse(helper_res["speakResult"])
                    self.assertFalse(helper_res["voicesReady"])
                    self.assertTrue(helper_res["listenerTriggered"])
                    self.assertTrue(helper_res["hasMethods"])
                    self.assertIn("/api/v1/sessions/sess-api-1/live", helper_res["wsUrl"])
                    self.assertNotIn("?", helper_res["wsUrl"])
                    self.assertEqual(helper_res["pauseRes"]["status"], "paused")
                    self.assertEqual(helper_res["resumeRes"]["status"], "active")
                    self.assertEqual(len(srv.rest_requests), 2)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    browser.close()

    def test_script_processor_fallback_send_text_pause_resume(self) -> None:
        """Verify ScriptProcessorNode fallback capture, sendText interrupting active playback, and pause/resume lifecycle."""
        with _M4TestHarnessServer() as srv:
            srv.auto_stream_audio = True
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = browser.new_context(permissions=["microphone"])
                page = context.new_page()
                console_errors, page_errors = self._attach_error_listeners(page)
                try:
                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_function("() => Boolean(window.__m4)")

                    page.evaluate(
                        """() => {
                            if (window.AudioWorklet && window.AudioWorklet.prototype) {
                                window.AudioWorklet.prototype.addModule = async () => {
                                    throw new Error('Worklet disabled for fallback probe');
                                };
                            }
                            const client = window.__m4.createLiveSessionClient();
                            window.__fbClient = client;
                            document.getElementById('unlock-btn').addEventListener('click', () => {
                                client.unlockAudio();
                                const micCtx = new AudioContext();
                                const osc = micCtx.createOscillator();
                                osc.frequency.value = 350;
                                const gain = micCtx.createGain();
                                gain.gain.value = 0.0;
                                const dest = micCtx.createMediaStreamDestination();
                                osc.connect(gain);
                                gain.connect(dest);
                                const sink = micCtx.createGain();
                                sink.gain.value = 0.0;
                                gain.connect(sink);
                                sink.connect(micCtx.destination);
                                osc.start();
                                window.__fbMic = { micCtx, gain, dest };
                            });
                        }"""
                    )
                    page.click("#unlock-btn")

                    res = page.evaluate(
                        """async () => {
                            const conn = await window.__fbClient.connect({
                                sessionId: 'sess-fallback-1',
                                profileId: 'prof-1',
                                action: 'greeting',
                                mediaStreamOverride: window.__fbMic.dest.stream,
                            });
                            return conn;
                        }"""
                    )
                    self.assertTrue(res["connected"])
                    self.assertTrue(res["micAvailable"])

                    page.wait_for_function(
                        "() => window.__fbClient.getDiagnostics().activeSources > 0",
                        timeout=4000,
                    )

                    # sendText while assistant is speaking must interrupt playback immediately and send text.input
                    text_res = page.evaluate(
                        """async () => {
                            const sent = window.__fbClient.sendText('Lucknow ki yaad');
                            await new Promise((r) => setTimeout(r, 80));
                            const d = window.__fbClient.getDiagnostics();
                            return { sent, diag: d };
                        }"""
                    )
                    self.assertTrue(text_res["sent"])
                    self.assertEqual(text_res["diag"]["activeSources"], 0)
                    self.assertEqual(text_res["diag"]["bargeInCount"], 1)

                    # ScriptProcessorNode fallback captures sustained speech -> 640-byte 16kHz PCM frames + input.commit
                    page.evaluate(
                        """async () => {
                            window.__fbMic.gain.gain.value = 0.35;
                            await new Promise((r) => setTimeout(r, 420));
                            window.__fbMic.gain.gain.value = 0.0;
                            await new Promise((r) => setTimeout(r, 560));
                        }"""
                    )
                    bin_frames = srv.received_binary_by_session.get("sess-fallback-1", [])
                    self.assertGreater(len(bin_frames), 5)
                    self.assertTrue(all(len(f) == 640 for f in bin_frames))

                    # Pause & Resume controls
                    pause_resume_res = page.evaluate(
                        """async () => {
                            const pausedOk = window.__fbClient.pause('half sentence');
                            const pausedDiag = window.__fbClient.getDiagnostics();
                            const resumedOk = window.__fbClient.resume('Bachpan');
                            const resumedDiag = window.__fbClient.getDiagnostics();
                            await new Promise((r) => setTimeout(r, 60));
                            window.__fbClient.teardown();
                            await window.__fbMic.micCtx.close();
                            return { pausedOk, pausedDiag, resumedOk, resumedDiag };
                        }"""
                    )
                    self.assertTrue(pause_resume_res["pausedOk"])
                    self.assertEqual(pause_resume_res["pausedDiag"]["state"], "paused")
                    self.assertTrue(pause_resume_res["resumedOk"])
                    self.assertEqual(pause_resume_res["resumedDiag"]["state"], "listening")

                    msg_types = [
                        m["type"] for m in srv.received_json_by_session.get("sess-fallback-1", [])
                    ]
                    self.assertIn("barge_in", msg_types)
                    self.assertIn("text.input", msg_types)
                    self.assertIn("input.commit", msg_types)
                    self.assertIn("session.pause", msg_types)
                    self.assertIn("session.resume", msg_types)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    browser.close()

    def test_reconnect_reused_response_id_preready_teardown_and_async_race(self) -> None:
        """Regression tests for reused response_id across reconnect, pre-ready teardown Promise settlement, and async connect() race."""
        with _M4TestHarnessServer() as srv:
            srv.auto_stream_audio = True
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = browser.new_context(permissions=["microphone"])
                page = context.new_page()
                console_errors, page_errors = self._attach_error_listeners(page)
                try:
                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_function("() => Boolean(window.__m4)")

                    page.evaluate(
                        """() => {
                            const client = window.__m4.createLiveSessionClient();
                            window.__regClient = client;
                            document.getElementById('unlock-btn').addEventListener('click', () => {
                                client.unlockAudio();
                            });
                        }"""
                    )
                    page.click("#unlock-btn")

                    # 1. Reused response_id across reconnect must NOT black out audio
                    reuse_res = page.evaluate(
                        """async () => {
                            const c1 = await window.__regClient.connect({
                                sessionId: 'sess-reuse-1',
                                profileId: 'prof-1',
                                action: 'greeting',
                                skipMic: true,
                            });
                            await new Promise((r) => setTimeout(r, 150));
                            const active1 = window.__regClient.getDiagnostics().activeSources;
                            window.__regClient.interrupt('manual');
                            await new Promise((r) => setTimeout(r, 40));
                            window.__regClient.teardown();

                            // Reconnect on same client instance where server emits the SAME response_id ('resp-greet-1')
                            const c2 = await window.__regClient.connect({
                                sessionId: 'sess-reuse-2',
                                profileId: 'prof-1',
                                action: 'greeting',
                                skipMic: true,
                            });
                            await new Promise((r) => setTimeout(r, 150));
                            const active2 = window.__regClient.getDiagnostics().activeSources;
                            window.__regClient.teardown();
                            return { c1, active1, c2, active2 };
                        }"""
                    )
                    self.assertTrue(reuse_res["c1"]["connected"])
                    self.assertGreater(reuse_res["active1"], 0)
                    self.assertTrue(reuse_res["c2"]["connected"])
                    self.assertGreater(reuse_res["active2"], 0)

                    # 2. Pre-ready teardown() must settle connect() Promise immediately without hanging
                    preready_res = page.evaluate(
                        """async () => {
                            const t0 = performance.now();
                            const pending = window.__regClient.connect({
                                sessionId: 'sess-hold-ready-1',
                                profileId: 'prof-1',
                                skipMic: true,
                                connectTimeoutMs: 5000,
                            });
                            await new Promise((r) => setTimeout(r, 60));
                            window.__regClient.teardown();
                            const res = await pending;
                            const elapsedMs = performance.now() - t0;
                            return { res, elapsedMs };
                        }"""
                    )
                    self.assertFalse(preready_res["res"]["connected"])
                    self.assertTrue(preready_res["res"].get("superseded"))
                    self.assertLess(preready_res["elapsedMs"], 1000.0)

                    # 3. Async connect() race (superseded connect #1 resuming after connect #2 wins) must NOT clobber #2's mic
                    race_res = page.evaluate(
                        """async () => {
                            const origAddModule = window.AudioWorklet.prototype.addModule;
                            let addCallCount = 0;
                            let releaseFirst = null;
                            const firstEntered = new Promise((resFirst) => {
                                window.__markFirstEntered = resFirst;
                            });

                            window.AudioWorklet.prototype.addModule = function(url) {
                                addCallCount += 1;
                                if (addCallCount === 1) {
                                    window.__markFirstEntered();
                                    return new Promise((resolve, reject) => {
                                        releaseFirst = () => origAddModule.call(this, url).then(resolve, reject);
                                    });
                                }
                                return origAddModule.call(this, url);
                            };

                            const makeMic = () => {
                                const ctx = new AudioContext();
                                const osc = ctx.createOscillator();
                                osc.frequency.value = 390;
                                const gain = ctx.createGain();
                                gain.gain.value = 0.0;
                                const dest = ctx.createMediaStreamDestination();
                                osc.connect(gain);
                                gain.connect(dest);
                                const sink = ctx.createGain();
                                sink.gain.value = 0.0;
                                gain.connect(sink);
                                sink.connect(ctx.destination);
                                osc.start();
                                return { ctx, gain, dest };
                            };

                            const mic1 = makeMic();
                            const mic2 = makeMic();

                            const p1 = window.__regClient.connect({
                                sessionId: 'sess-race-1',
                                profileId: 'prof-1',
                                mediaStreamOverride: mic1.dest.stream,
                            });
                            await firstEntered;

                            // Concurrent connect #2 supersedes connect #1 and completes first
                            const res2 = await window.__regClient.connect({
                                sessionId: 'sess-race-2',
                                profileId: 'prof-1',
                                mediaStreamOverride: mic2.dest.stream,
                            });

                            // Release stalled addModule #1 AFTER connect #2 has won!
                            releaseFirst();
                            const res1 = await p1;
                            await new Promise((r) => setTimeout(r, 80));

                            const diagAfterRace = window.__regClient.getDiagnostics();
                            const track1State = mic1.dest.stream.getTracks()[0].readyState;
                            const track2State = mic2.dest.stream.getTracks()[0].readyState;

                            // Prove winning mic2 still streams real 640-byte audio frames to sess-race-2
                            mic2.gain.gain.value = 0.35;
                            await new Promise((r) => setTimeout(r, 380));
                            mic2.gain.gain.value = 0.0;
                            await new Promise((r) => setTimeout(r, 520));

                            window.AudioWorklet.prototype.addModule = origAddModule;
                            window.__regClient.teardown();
                            await mic1.ctx.close();
                            await mic2.ctx.close();

                            return {
                                res1,
                                res2,
                                diagAfterRace,
                                track1State,
                                track2State,
                            };
                        }"""
                    )
                    self.assertFalse(race_res["res1"]["connected"])
                    self.assertTrue(race_res["res1"].get("superseded"))
                    self.assertTrue(race_res["res2"]["connected"])
                    self.assertTrue(race_res["res2"]["micAvailable"])
                    self.assertEqual(race_res["diagAfterRace"]["sessionId"], "sess-race-2")
                    self.assertEqual(race_res["diagAfterRace"]["trackCount"], 1)
                    self.assertEqual(race_res["diagAfterRace"]["wsReadyState"], 1)
                    self.assertEqual(race_res["track1State"], "ended")
                    self.assertEqual(race_res["track2State"], "live")
                    race2_bins = srv.received_binary_by_session.get("sess-race-2", [])
                    self.assertGreater(len(race2_bins), 5)
                    self.assertTrue(all(len(f) == 640 for f in race2_bins))

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    browser.close()


if __name__ == "__main__":
    unittest.main()
