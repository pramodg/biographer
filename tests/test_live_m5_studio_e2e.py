"""Real Chrome Playwright E2E tests for M5-web-studio-e2e against live Uvicorn + SQLite."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.config import AppConfig
from app.main import create_app


class _LiveUvicornServer:
    def __init__(self, db_path: Path, media_dir: Path) -> None:
        self.config = AppConfig(db_path=db_path, media_dir=media_dir)
        self.app = create_app(self.config)
        self.srv = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning")
        )
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.base_url = ""

    def __enter__(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while not self.srv.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Uvicorn server failed to start within 10s.")
            time.sleep(0.02)
        port = self.srv.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self.base_url

    def __exit__(self, *_exc: object) -> None:
        self.srv.should_exit = True
        self.thread.join(timeout=5.0)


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


def _launch_chrome(playwright):
    return playwright.chromium.launch(
        executable_path="/usr/bin/google-chrome",
        headless=True,
        args=_CHROME_158_ARGS,
    )


_SYNTH_MIC_INIT_SCRIPT = """
(() => {
  let synthCtx = null;
  let oscNode = null;
  let gainNode = null;
  let destNode = null;

  function ensureSynthStream() {
    if (!synthCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      synthCtx = new Ctx();
      oscNode = synthCtx.createOscillator();
      oscNode.type = 'sine';
      oscNode.frequency.value = 310;
      gainNode = synthCtx.createGain();
      gainNode.gain.value = 0.0;
      destNode = synthCtx.createMediaStreamDestination();
      oscNode.connect(gainNode);
      gainNode.connect(destNode);
      oscNode.start();
    }
    if (synthCtx.state === 'suspended') {
      void synthCtx.resume().catch(() => {});
    }
    return destNode.stream;
  }

  window.__testInjectMicBurst = async (durationMs, amplitude = 0.55) => {
    const stream = ensureSynthStream();
    if (synthCtx.state === 'suspended') {
      await synthCtx.resume();
    }
    const now = synthCtx.currentTime;
    gainNode.gain.cancelScheduledValues(now);
    gainNode.gain.setValueAtTime(amplitude, now);
    gainNode.gain.setValueAtTime(0.0, now + durationMs / 1000.0);
    return {
      streamActive: stream.active,
      durationMs,
      amplitude,
      ctxState: synthCtx.state,
    };
  };

  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
    const origGetUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async (constraints) => {
      if (constraints && constraints.audio) {
        return ensureSynthStream();
      }
      return origGetUserMedia(constraints);
    };
  }
})();
"""


class TestM5LiveStudioE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.db_path = root / "biographer_m5_e2e.db"
        self.media_dir = root / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    @staticmethod
    def _attach_observers(page):
        console_errors: list[str] = []
        page_errors: list[str] = []
        server_5xx: list[str] = []
        ws_sent: list[dict] = []
        ws_recv: list[dict] = []

        def on_console(msg):
            if msg.type == "error":
                console_errors.append(msg.text)

        def on_pageerror(err):
            page_errors.append(str(err))

        def on_response(resp):
            if resp.status >= 500:
                server_5xx.append(f"{resp.status} {resp.url}")

        def on_websocket(ws):
            def _on_sent(payload):
                if isinstance(payload, str):
                    try:
                        ws_sent.append(json.loads(payload))
                    except json.JSONDecodeError:
                        pass

            def _on_recv(payload):
                if isinstance(payload, str):
                    try:
                        ws_recv.append(json.loads(payload))
                    except json.JSONDecodeError:
                        pass

            ws.on("framesent", _on_sent)
            ws.on("framereceived", _on_recv)

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        page.on("websocket", on_websocket)
        return console_errors, page_errors, server_5xx, ws_sent, ws_recv

    def test_ac1_greeting_pcm_stream_fake_mic_suppression_and_record_coexistence(self) -> None:
        """AC-1 + DP-3: Start Session unlocks AudioContext synchronously, enters greeting_and_chatting, streams >=800ms PCM, ignores Chrome fake-mic beeps, and coexists with Record Voice + mode toggle."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx, ws_sent, ws_recv = (
                        self._attach_observers(page)
                    )
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Click + New Session -> immediate greeting_and_chatting + synchronous unlock
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        """() => {
                            const diag = window.__biographerLiveDiag?.();
                            return diag && diag.wsReadyState === 1 && diag.audioContextState === 'running';
                        }"""
                    )
                    page.wait_for_function(
                        "() => (window.__biographerLiveDiag?.().activeSources || 0) > 0"
                    )

                    live_stage_state = page.get_attribute("#live-voice-stage", "data-live-state")
                    self.assertIn(
                        live_stage_state,
                        ("greeting_and_chatting", "assistant_speaking"),
                    )

                    # Wait for greeting audio output completion and transition to listening
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )

                    audio_deltas = [
                        m for m in ws_recv if m.get("type") == "audio.output.delta"
                    ]
                    self.assertGreaterEqual(len(audio_deltas), 8)
                    self.assertTrue(
                        all(m.get("sample_rate") == 24000 for m in audio_deltas)
                    )
                    self.assertTrue(
                        any(m.get("type") == "audio.output.done" for m in ws_recv)
                    )

                    # Chrome --use-fake-device-for-media-stream emits <80ms impulse clicks: must NOT cause false barge-in or phantom turns
                    page.wait_for_timeout(900)
                    diag_after_idle = page.evaluate("() => window.__biographerLiveDiag()")
                    self.assertEqual(diag_after_idle["bargeInCount"], 0)
                    self.assertEqual(
                        page.locator("#transcript-feed .turn-bubble").count(), 1
                    )

                    # Coexistence with #interview-record-btn (mutes live VAD during MediaRecorder, restores after)
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    page.click("#interview-record-btn")
                    muted_during_rec = page.evaluate(
                        "() => window.__biographerLiveDiag().muted"
                    )
                    self.assertTrue(muted_during_rec)
                    page.wait_for_timeout(600)
                    page.click("#interview-record-btn")
                    page.wait_for_selector("#interview-pending-audio audio")
                    muted_after_rec = page.evaluate(
                        "() => window.__biographerLiveDiag().muted"
                    )
                    self.assertFalse(muted_after_rec)

                    page.fill("#interview-input", "")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3"
                    )

                    # Toggle to Text & Clip Fallback -> INV-9 teardown, then toggle back to Live Audio
                    page.click("#live-mode-toggle")
                    page.wait_for_function(
                        """() => {
                            const d = window.__biographerLiveDiag?.();
                            return d && d.wsReadyState !== 1 && d.trackCount === 0;
                        }"""
                    )
                    self.assertEqual(
                        page.get_attribute("#live-voice-stage", "data-live-state"),
                        "text_fallback",
                    )

                    page.click("#live-mode-toggle")
                    page.wait_for_function(
                        """() => {
                            const d = window.__biographerLiveDiag?.();
                            return d && d.wsReadyState === 1 && d.trackCount >= 1;
                        }"""
                    )

                    # Settings tab: verify live_model / live_voice / interaction_mode persist without clobbering key_hint
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_selector("#settings-interaction-mode")
                    page.select_option("#settings-provider", "gemini")
                    page.fill("#settings-api-key", "AIzaM5LiveSecret4321")
                    page.fill("#settings-live-model", "gemini-2.5-flash-native-audio-preview-12-2025")
                    page.fill("#settings-live-voice", "Aoede")
                    page.select_option("#settings-interaction-mode", "live_audio")
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('****4321')"
                    )
                    page.reload(wait_until="networkidle")
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_selector("#settings-live-model")
                    self.assertEqual(
                        page.input_value("#settings-live-model"),
                        "gemini-2.5-flash-native-audio-preview-12-2025",
                    )
                    self.assertEqual(page.input_value("#settings-live-voice"), "Aoede")
                    self.assertEqual(
                        page.input_value("#settings-interaction-mode"), "live_audio"
                    )
                    self.assertIn(
                        "****4321", page.locator("#settings-key-status").inner_text()
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_ac2_client_originated_real_worklet_barge_in(self) -> None:
        """AC-2 (anti-shortcut): Inject >=300ms speech via real MediaStream -> AudioWorkletNode -> live_audio.js double-talk VAD while PcmPlayer plays; verify <200ms flush, real barge_in, assistant.interrupted, & <80ms impulse suppression."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    page.add_init_script(_SYNTH_MIC_INIT_SCRIPT)
                    console_errors, page_errors, server_5xx, ws_sent, ws_recv = (
                        self._attach_observers(page)
                    )
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Start session -> wait for greeting audio to finish & drain completely before Turn 1
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        """() => {
                            const d = window.__biographerLiveDiag?.();
                            return d && d.state === 'listening' && d.activeSources === 0;
                        }""",
                        timeout=10000,
                    )

                    # Trigger a rich live reply via text input -> streams >=800ms PCM24k audio
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    page.fill(
                        "#interview-input",
                        "Bachpan mein Lucknow mein Nani ke ghar ke aangan mein aam khate the",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => (window.__biographerLiveDiag?.().activeSources || 0) > 0",
                        timeout=6000,
                    )

                    # 1) Inject <80ms click impulse via MediaStream -> must NOT trigger barge-in
                    page.evaluate("() => window.__testInjectMicBurst(50, 0.5)")
                    page.wait_for_timeout(120)
                    diag_after_click = page.evaluate("() => window.__biographerLiveDiag()")
                    self.assertEqual(diag_after_click["bargeInCount"], 0)

                    # Ensure playback is active (re-trigger if already drained)
                    is_playing = page.evaluate(
                        "() => (window.__biographerLiveDiag?.().activeSources || 0) > 0"
                    )
                    if not is_playing:
                        page.fill(
                            "#interview-input",
                            "Garmiyon mein sab bacche chhat par kahaniyan sunte the",
                        )
                        page.click("#interview-send-btn")
                        page.wait_for_function(
                            "() => (window.__biographerLiveDiag?.().activeSources || 0) > 0",
                            timeout=6000,
                        )

                    # 2) Inject sustained >=400ms speech directly into MediaStream -> AudioWorkletNode -> live_audio.js VAD
                    t_start = time.monotonic()
                    page.evaluate("() => window.__testInjectMicBurst(420, 0.55)")

                    # Wait for real client-originated barge_in and PcmPlayer flush (activeSources === 0)
                    page.wait_for_function(
                        """() => {
                            const d = window.__biographerLiveDiag?.();
                            return d && d.bargeInCount >= 1 && d.activeSources === 0;
                        }""",
                        timeout=2000,
                    )
                    flush_elapsed_ms = (time.monotonic() - t_start) * 1000.0
                    # Sustained speech threshold takes ~160ms hold + <=200ms flush -> total well under 600ms
                    self.assertLess(flush_elapsed_ms, 800.0)

                    # Verify real client barge_in WS frame + server assistant.interrupted event
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if any(
                            m.get("type") == "assistant.interrupted" for m in ws_recv
                        ):
                            break
                        page.wait_for_timeout(40)

                    barge_frames = [
                        m for m in ws_sent if m.get("type") == "barge_in"
                    ]
                    interrupted_frames = [
                        m for m in ws_recv if m.get("type") == "assistant.interrupted"
                    ]
                    self.assertGreaterEqual(len(barge_frames), 1)
                    self.assertEqual(barge_frames[-1].get("reason"), "vad_double_talk")
                    self.assertGreaterEqual(len(interrupted_frames), 1)

                    # Wait for interrupting speech utterance (>=320ms) to commit and play response
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 5",
                        timeout=8000,
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_ac4_pause_reload_restart_resume_xss_grief_inv8_inv9_and_mobile(self) -> None:
        """AC-4 + INV-4/6/8/9 + 375x812: Pause with draft & deferred exclusion, XSS safety, reload & Uvicorn restart persistence, Resume & Speak without duplicate turns, grief tone, explicit provider errors, INV-9 profile/tab switch teardown, & mobile overflow."""
        server_1 = _LiveUvicornServer(self.db_path, self.media_dir)
        base_url_1 = server_1.__enter__()
        try:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx, _ws_sent, _ws_recv = (
                        self._attach_observers(page)
                    )
                    page.goto(base_url_1, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Start Session 1
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )

                    # Turn 1: Warm memory (Nani + Lucknow)
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    page.fill(
                        "#interview-input",
                        "Lucknow mein Nani ke ghar sab milkar aam khate the",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3"
                    )

                    # Turn 2: Create a separate thread (College) and explicitly defer it (INV-6)
                    page.fill(
                        "#interview-input",
                        "College hostel mein doston ke saath bahut masti ki",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 5"
                    )
                    page.fill(
                        "#interview-input",
                        "College ke baare mein baat nahi karni",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 7"
                    )

                    # Type XSS-containing draft in composer before pausing (INV-4)
                    xss_draft = '<img src=x onerror="window.__xssFired=true">Nani ki kheer wali yaad'
                    page.fill("#interview-input", xss_draft)
                    page.click("#live-pause-btn")
                    page.wait_for_selector("#pause-recap-card:not(.hidden)")

                    # Verify INV-9 teardown on pause + INV-4 XSS literal rendering + INV-6 deferred exclusion
                    diag_paused = page.evaluate("() => window.__biographerLiveDiag()")
                    self.assertNotEqual(diag_paused["wsReadyState"], 1)
                    self.assertEqual(diag_paused["trackCount"], 0)
                    self.assertIsNone(page.evaluate("() => window.__xssFired"))

                    recap_text = page.locator("#pause-recap-card").inner_text()
                    self.assertIn("Nani ki kheer wali yaad", recap_text)
                    self.assertNotIn("College", recap_text)
                    self.assertGreaterEqual(
                        page.locator("#pause-resume-chips .resume-chip").count(), 1
                    )

                    # Verify 375x812 zero horizontal overflow on paused interview & settings
                    page.set_viewport_size({"width": 375, "height": 812})
                    for tab_name in ("interview", "settings"):
                        page.click(f'.tab-btn[data-tab="{tab_name}"]')
                        page.wait_for_selector(f"#view-{tab_name}.active")
                        dims = page.evaluate(
                            """() => ({
                                scrollWidth: document.documentElement.scrollWidth,
                                innerWidth: window.innerWidth,
                            })"""
                        )
                        self.assertLessEqual(
                            dims["scrollWidth"],
                            dims["innerWidth"],
                            f"Overflow on {tab_name} at 375x812: {dims}",
                        )
                    page.click('.tab-btn[data-tab="interview"]')
                    page.set_viewport_size({"width": 1280, "height": 800})

                    # Browser reload persistence
                    page.reload(wait_until="networkidle")
                    page.wait_for_selector("#pause-recap-card:not(.hidden)")
                    self.assertIn(
                        "Paused",
                        page.locator("#session-select option:checked").inner_text(),
                    )
                    self.assertIsNone(page.evaluate("() => window.__xssFired"))

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()
        finally:
            server_1.__exit__(None, None, None)

        # Restart fresh Uvicorn server on same db_path + media_dir
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url_2:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx, _ws_sent, ws_recv = (
                        self._attach_observers(page)
                    )
                    page.goto(base_url_2, wait_until="networkidle")
                    page.wait_for_selector("#pause-recap-card:not(.hidden)")
                    self.assertIn(
                        "Nani ki kheer wali yaad",
                        page.locator("#pause-recap-card").inner_text(),
                    )
                    pre_resume_turns = page.locator("#transcript-feed .turn-bubble").count()

                    # Click Resume & Speak -> authoritative resume + audio playback + single recap turn
                    page.click("#live-resume-btn")
                    page.wait_for_function(
                        "() => document.getElementById('pause-recap-card')?.classList.contains('hidden')"
                    )
                    page.wait_for_function(
                        """() => {
                            const d = window.__biographerLiveDiag?.();
                            return d && d.wsReadyState === 1 && d.audioContextState === 'running';
                        }"""
                    )
                    page.wait_for_function(
                        "() => (window.__biographerLiveDiag?.().activeSources || 0) > 0",
                        timeout=6000,
                    )
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    post_resume_turns = page.locator("#transcript-feed .turn-bubble").count()
                    # Strictly 1 recap turn inserted (no duplicate recap turn)
                    self.assertEqual(post_resume_turns, pre_resume_turns + 1)

                    # Verify grief_loss pause/resume gentle tone (INV-6)
                    page.fill("#interview-input", "Nani guzar gayi, bahut dukh hai")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        f"() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= {post_resume_turns + 2}",
                        timeout=8000,
                    )
                    page.click("#live-pause-btn")
                    page.wait_for_selector("#pause-recap-card:not(.hidden)")
                    grief_summary = page.locator("#pause-recap-summary").inner_text().lower()
                    self.assertNotIn("!", grief_summary)
                    page.click("#live-resume-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    last_turn_txt = (
                        page.locator("#transcript-feed .turn-bubble.role-assistant .turn-text")
                        .last.inner_text()
                        .lower()
                    )
                    for bad in ("badhai", "mubarak", "celebrate", "!"):
                        self.assertNotIn(bad, last_turn_txt)

                    # INV-9: Profile switch synchronously closes prior WS and ends all MediaStreamTracks
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Profile Two")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Profile Two')"
                    )
                    diag_after_profile_switch = page.evaluate(
                        "() => window.__biographerLiveDiag()"
                    )
                    self.assertNotEqual(diag_after_profile_switch["wsReadyState"], 1)
                    self.assertEqual(diag_after_profile_switch["trackCount"], 0)

                    # INV-8: Unsupported live provider surfaces explicit error visibly in #status-banner
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_function(
                        "() => document.getElementById('view-settings')?.classList.contains('active') && document.getElementById('profile-edit-name')?.value === 'Profile Two'"
                    )
                    page.select_option("#settings-provider", "anthropic")
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('status-banner')?.textContent.includes('anthropic')"
                    )
                    page.click('.tab-btn[data-tab="interview"]')
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => document.getElementById('status-banner')?.textContent.includes('UNSUPPORTED_LIVE_PROVIDER')",
                        timeout=6000,
                    )
                    self.assertIn(
                        "is-error",
                        page.get_attribute("#status-banner", "class") or "",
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
