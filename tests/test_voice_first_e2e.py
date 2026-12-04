"""Chrome 158 Playwright E2E suite for voice-first Voice Orb stage, async Web Speech, & progression."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn
from playwright.sync_api import sync_playwright

from app.config import AppConfig
from app.main import create_app
from app.services.mock_seed import seed_demo_personas
from app.services.quality_eval import evaluate_quality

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


class _LiveUvicornServer:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.app = create_app(config)
        self.srv = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning")
        )
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.base_url = ""

    def __enter__(self) -> "_LiveUvicornServer":
        self.thread.start()
        deadline = time.monotonic() + 12.0
        while not self.srv.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Uvicorn server failed to start within 12s.")
            time.sleep(0.02)
        port = self.srv.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *_exc: object) -> None:
        self.srv.should_exit = True
        self.thread.join(timeout=6.0)


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=12.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, (json.loads(raw) if raw else None)


def _build_async_speech_init_script(*, initial_voices: list[dict[str, Any]], chunk_delay_ms: int = 420) -> str:
    voices_json = json.dumps(initial_voices)
    return f"""
(() => {{
  let mockVoices = {voices_json};
  const listeners = new Set();
  const pendingTimers = new Set();
  let isSpeaking = false;

  window.__speechProbe = {{
    spoken: [],
    cancelled: 0,
    resumed: 0,
    primed: 0,
    hangMode: false,
    chunkDelayMs: {int(chunk_delay_ms)},
  }};

  class MockSpeechSynthesisUtterance {{
    constructor(text = '') {{
      this.text = String(text);
      this.lang = 'en-US';
      this.rate = 1;
      this.pitch = 1;
      this.voice = null;
      this.onend = null;
      this.onerror = null;
    }}
  }}

  const synth = {{
    get speaking() {{
      return isSpeaking;
    }},
    get paused() {{
      return false;
    }},
    get pending() {{
      return pendingTimers.size > 0;
    }},
    getVoices() {{
      return mockVoices.slice();
    }},
    addEventListener(type, cb) {{
      if (type === 'voiceschanged' && typeof cb === 'function') {{
        listeners.add(cb);
      }}
    }},
    removeEventListener(type, cb) {{
      if (type === 'voiceschanged') {{
        listeners.delete(cb);
      }}
    }},
    resume() {{
      window.__speechProbe.resumed += 1;
    }},
    cancel() {{
      window.__speechProbe.cancelled += 1;
      for (const tid of pendingTimers) {{
        clearTimeout(tid);
      }}
      pendingTimers.clear();
      isSpeaking = false;
    }},
    speak(utterance) {{
      window.__speechProbe.spoken.push({{
        text: utterance.text,
        lang: utterance.lang,
        voiceName: utterance.voice ? utterance.voice.name : null,
        ts: performance.now(),
      }});
      isSpeaking = true;
      if (window.__speechProbe.hangMode) {{
        // Dedicated hung-utterance stall-watchdog probe: onend intentionally never fires
        return;
      }}
      const delay = Math.max(350, Number(window.__speechProbe.chunkDelayMs || 420));
      const tid = setTimeout(() => {{
        pendingTimers.delete(tid);
        isSpeaking = pendingTimers.size > 0;
        if (typeof utterance.onend === 'function') {{
          utterance.onend({{ type: 'end', utterance }});
        }}
      }}, delay);
      pendingTimers.add(tid);
    }},
  }};

  window.__testSetSpeechVoices = (nextVoices) => {{
    mockVoices = Array.isArray(nextVoices) ? nextVoices.slice() : [];
    for (const cb of Array.from(listeners)) {{
      try {{
        cb({{ type: 'voiceschanged' }});
      }} catch {{
        // Ignore listener errors
      }}
    }}
  }};

  Object.defineProperty(window, 'SpeechSynthesisUtterance', {{
    configurable: true,
    writable: true,
    value: MockSpeechSynthesisUtterance,
  }});
  Object.defineProperty(window, 'speechSynthesis', {{
    configurable: true,
    get() {{
      return synth;
    }},
  }});
}})();
"""


class TestVoiceFirstE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="biographer_voice_first_")
        self.root = Path(self._tmpdir.name)
        self.config = AppConfig(
            db_path=self.root / "voice_first.db",
            media_dir=self.root / "media",
            transcript_dir=self.root / "transcripts",
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    @staticmethod
    def _attach_observers(page):
        console_errors: list[str] = []
        page_errors: list[str] = []
        server_5xx: list[str] = []
        ws_sent: list[dict[str, Any]] = []
        ws_recv: list[dict[str, Any]] = []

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

    def test_voice_orb_stage_type_details_spatial_and_0voice_parity(self) -> None:
        """AC-1 + AC-2(0-voice) + INV-3/4/5/7: Voice Orb centerpiece, collapsed Type-Instead, 0-voice silent PCM + notice, feedTop < 460px, 375x812 A++, reduced-motion."""
        with _LiveUvicornServer(self.config) as srv:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        permissions=["microphone"],
                    )
                    page = context.new_page()
                    console_errors, page_errors, server_5xx, ws_sent, ws_recv = (
                        self._attach_observers(page)
                    )

                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # 0-session landing checks (INV-3, AC-1)
                    landing = page.evaluate(
                        """() => {
                            const orb = document.getElementById('live-orb-btn');
                            const ring = orb?.querySelector('.voice-orb-ring');
                            const core = orb?.querySelector('.voice-orb-core');
                            const details = document.getElementById('interview-type-details');
                            const summary = document.getElementById('interview-type-summary');
                            const notice = document.getElementById('live-tts-notice');
                            const hint = document.getElementById('live-stage-hint');
                            const disabledVisible = Array.from(document.querySelectorAll('button')).filter(b => {
                                const r = b.getBoundingClientRect();
                                return r.width > 0 && r.height > 0 && b.disabled;
                            }).map(b => b.id || b.textContent.trim());
                            const orbRect = orb?.getBoundingClientRect();
                            const sumRect = summary?.getBoundingClientRect();
                            return {
                                hasOrb: Boolean(orb),
                                orbDisabled: Boolean(orb?.disabled),
                                hasRing: Boolean(ring),
                                hasCore: Boolean(core),
                                orbWidth: orbRect ? Math.round(orbRect.width) : 0,
                                orbHeight: orbRect ? Math.round(orbRect.height) : 0,
                                detailsOpen: Boolean(details?.open),
                                summaryH: sumRect ? sumRect.height : 0,
                                noticeHidden: Boolean(notice?.classList.contains('hidden')),
                                hintText: hint?.textContent?.trim() || '',
                                disabledVisible,
                            };
                        }"""
                    )
                    self.assertTrue(landing["hasOrb"])
                    self.assertFalse(landing["orbDisabled"])
                    self.assertTrue(landing["hasRing"])
                    self.assertTrue(landing["hasCore"])
                    self.assertEqual(landing["orbWidth"], 84)
                    self.assertEqual(landing["orbHeight"], 84)
                    self.assertFalse(landing["detailsOpen"])
                    self.assertGreaterEqual(landing["summaryH"], 48.0)
                    self.assertTrue(landing["noticeHidden"])
                    self.assertTrue(len(landing["hintText"]) > 0)
                    self.assertEqual(landing["disabledVisible"], [])

                    # #interview-type-summary contrast >= 4.5 (prefer >= 7.0)
                    summary_contrast = page.evaluate(
                        """() => {
                            const el = document.getElementById('interview-type-summary');
                            function parseColor(str) {
                                const m = str.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                                return m ? { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] } : null;
                            }
                            function blend(fg, bg) {
                                const a = fg.a;
                                return { r: fg.r * a + bg.r * (1 - a), g: fg.g * a + bg.g * (1 - a), b: fg.b * a + bg.b * (1 - a), a: 1 };
                            }
                            function effectiveBg(node) {
                                const stack = [];
                                let cur = node;
                                while (cur) {
                                    const c = parseColor(getComputedStyle(cur).backgroundColor);
                                    if (c && c.a > 0) stack.unshift(c);
                                    cur = cur.parentElement;
                                }
                                let out = { r: 247, g: 244, b: 238, a: 1 };
                                for (const layer of stack) out = blend(layer, out);
                                return out;
                            }
                            function lum(c) {
                                const ch = [c.r, c.g, c.b].map(v => {
                                    const s = v / 255;
                                    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                                });
                                return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
                            }
                            const bg = effectiveBg(el);
                            const fg = parseColor(getComputedStyle(el).color);
                            const l1 = lum(fg), l2 = lum(bg);
                            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                        }"""
                    )
                    self.assertGreaterEqual(summary_contrast, 7.0)

                    # 1-tap #live-orb-btn starts Session 1, unlocks audio, emits all-zero PCM, shows #live-tts-notice, keeps feedTop < 460px
                    page.click("#live-orb-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening' && window.__biographerLiveDiag?.().activeSources === 0",
                        timeout=12000,
                    )

                    # Verify all-zero 0x00 silent PCM16 timing frames emitted in 0-voice headless Chrome
                    deltas = [m for m in ws_recv if m.get("type") == "audio.output.delta"]
                    self.assertGreaterEqual(len(deltas), 8)
                    total_pcm_bytes = 0
                    for d in deltas:
                        raw = base64.b64decode(d["data"])
                        total_pcm_bytes += len(raw)
                        self.assertEqual(raw, b"\x00" * len(raw))
                    self.assertGreaterEqual(total_pcm_bytes, 38400)

                    # Verify #live-tts-notice visible & <= 40px, and #transcript-feed top < 460px WITH notice visible
                    spatial_with_notice = page.evaluate(
                        """() => {
                            const notice = document.getElementById('live-tts-notice');
                            const feed = document.getElementById('transcript-feed');
                            const nr = notice.getBoundingClientRect();
                            const fr = feed.getBoundingClientRect();
                            return {
                                noticeHidden: notice.classList.contains('hidden'),
                                noticeHeight: nr.height,
                                feedTop: fr.top,
                                detailsOpen: document.getElementById('interview-type-details').open,
                            };
                        }"""
                    )
                    self.assertFalse(spatial_with_notice["noticeHidden"])
                    self.assertLessEqual(spatial_with_notice["noticeHeight"], 40.5)
                    self.assertLess(spatial_with_notice["feedTop"], 460.0)
                    self.assertFalse(spatial_with_notice["detailsOpen"])

                    # Mute / unmute via #live-orb-btn while listening
                    page.click("#live-orb-btn")
                    self.assertTrue(page.evaluate("() => window.__biographerLiveDiag().muted"))
                    self.assertIn("unmute", (page.get_attribute("#live-orb-btn", "aria-label") or "").lower())
                    page.click("#live-orb-btn")
                    self.assertFalse(page.evaluate("() => window.__biographerLiveDiag().muted"))

                    # Open #interview-type-details, submit Turn 1, verify syncLiveUi() NEVER collapses open drawer mid-typing
                    page.click("#interview-type-summary")
                    self.assertTrue(page.evaluate("() => document.getElementById('interview-type-details').open"))
                    page.fill("#interview-input", "Bachpan mein Lucknow mein Nani ke ghar aam khate the")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )

                    # Type unsaved draft -> trigger syncLiveUi() via mute & applyI18n() -> drawer stays open & draft intact
                    page.fill("#interview-input", "Unsaved voice-first draft")
                    page.click("#live-orb-btn")  # mute triggers syncLiveUi()
                    page.select_option("#ui-language-select", "hi")
                    self.assertTrue(page.evaluate("() => document.getElementById('interview-type-details').open"))
                    self.assertEqual(page.input_value("#interview-input"), "Unsaved voice-first draft")
                    page.select_option("#ui-language-select", "en")

                    # Pause with draft -> reload -> loadSession() + renderPauseRecapCard() auto-opens #interview-type-details
                    page.click("#live-pause-btn")
                    page.wait_for_selector("#pause-recap-card:not(.hidden)", timeout=10000)
                    page.reload(wait_until="networkidle")
                    page.wait_for_selector("#pause-recap-card:not(.hidden)", timeout=10000)
                    self.assertTrue(page.evaluate("() => document.getElementById('interview-type-details').open"))
                    self.assertIn("Unsaved voice-first draft", page.input_value("#interview-input"))

                    # Resume via #live-orb-btn while paused
                    page.click("#live-orb-btn")
                    page.wait_for_function(
                        "() => document.getElementById('pause-recap-card')?.classList.contains('hidden') && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=12000,
                    )

                    # Clear draft, switch to text_fallback -> #live-tts-notice hides & #interview-type-details auto-opens
                    page.fill("#interview-input", "")
                    page.click("#live-mode-toggle")
                    page.wait_for_function(
                        "() => document.getElementById('live-voice-stage')?.dataset.liveState === 'text_fallback'",
                        timeout=10000,
                    )
                    self.assertTrue(page.evaluate("() => document.getElementById('live-tts-notice').classList.contains('hidden')"))
                    self.assertTrue(page.evaluate("() => document.getElementById('interview-type-details').open"))

                    # Tap #live-orb-btn in text_fallback when turns.length > 1:
                    # toggles back to live_audio, collapses empty #interview-type-details, connects with action="listen" + speak_recap_turn_id (no Turn 0 dup!)
                    turns_before = page.locator("#transcript-feed .turn-bubble").count()
                    sent_count_before = len(ws_sent)
                    page.click("#live-orb-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=12000,
                    )
                    self.assertFalse(page.evaluate("() => document.getElementById('interview-type-details').open"))
                    start_frames = [
                        m for m in ws_sent[sent_count_before:] if m.get("type") == "session.start"
                    ]
                    self.assertEqual(len(start_frames), 1)
                    self.assertEqual(start_frames[0].get("action"), "listen")
                    self.assertTrue(bool(start_frames[0].get("speak_recap_turn_id")))
                    self.assertEqual(page.locator("#transcript-feed .turn-bubble").count(), turns_before)

                    # Create Session 2 via + New Session -> switch back to Session 1 -> loadSession() resets closed,
                    # and reload on idle Session 1 reconnects via #live-orb-btn with action="listen" (turns > 1) vs Session 2 (turns <= 1) -> action="greeting"
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 2 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=12000,
                    )
                    page.reload(wait_until="networkidle")
                    page.wait_for_selector("#session-select option[data-session-number='2']", state="attached")
                    # Idle active Session 2 (turns.length <= 1) -> Orb tap sends action="greeting"
                    sent_idx = len(ws_sent)
                    page.click("#live-orb-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=12000,
                    )
                    s2_start = [m for m in ws_sent[sent_idx:] if m.get("type") == "session.start"]
                    self.assertEqual(s2_start[0].get("action"), "greeting")

                    # Real 0-voice Book Listen fail-fast (INV-4)
                    page.click('.tab-btn[data-tab="book"]')
                    page.click("#compile-book-btn")
                    page.wait_for_selector("#book-listen-btn", timeout=10000)
                    page.click("#book-listen-btn")
                    page.wait_for_timeout(120)
                    self.assertEqual(page.get_attribute("#book-listen-btn", "aria-pressed"), "false")

                    # Mobile 375x812 A++ (xlarge): 0px overflow with #interview-type-details closed AND open, 72x72 orb, >=48px summary
                    page.click('.tab-btn[data-tab="interview"]')
                    page.set_viewport_size({"width": 375, "height": 812})
                    page.click("#text-scale-xlarge")
                    for is_open in (False, True):
                        page.evaluate(
                            f"() => {{ document.getElementById('interview-type-details').open = {'true' if is_open else 'false'}; }}"
                        )
                        page.wait_for_timeout(80)
                        mob = page.evaluate(
                            """() => {
                                const orb = document.getElementById('live-orb-btn').getBoundingClientRect();
                                const sum = document.getElementById('interview-type-summary').getBoundingClientRect();
                                return {
                                    scrollW: document.documentElement.scrollWidth,
                                    innerW: window.innerWidth,
                                    orbW: Math.round(orb.width),
                                    orbH: Math.round(orb.height),
                                    sumH: sum.height,
                                };
                            }"""
                        )
                        self.assertLessEqual(mob["scrollW"], mob["innerW"], f"375x812 A++ overflow (open={is_open}): {mob}")
                        self.assertEqual(mob["orbW"], 72)
                        self.assertEqual(mob["orbH"], 72)
                        self.assertGreaterEqual(mob["sumH"], 48.0)

                    # prefers-reduced-motion: reduce check on .voice-orb-btn, .voice-orb-core, .voice-orb-ring, .live-vu-fill
                    page.emulate_media(reduced_motion="reduce")
                    motion = page.evaluate(
                        """() => ['.voice-orb-btn', '.voice-orb-core', '.voice-orb-ring', '.live-vu-fill'].map(sel => {
                            const cs = getComputedStyle(document.querySelector(sel));
                            return { sel, anim: cs.animationName, trans: cs.transitionDuration };
                        })"""
                    )
                    for item in motion:
                        self.assertEqual(item["anim"], "none", item)
                        self.assertEqual(item["trans"], "0s", item)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_async_web_speech_chunking_barge_in_voiceschanged_and_stall_watchdog(self) -> None:
        """AC-2: Async >=350ms/chunk Web Speech holds speaking past server listening, mid-chunk barge-in cancels chunk 2, voiceschanged recovers cleanly, & hung utterance recovers via watchdog."""
        with _LiveUvicornServer(self.config) as srv:
            # Part A + B + D: Initial voices present -> async >=350ms/chunk speech, mid-chunk barge_in, & stall watchdog
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context_a = None
                try:
                    context_a = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        permissions=["microphone"],
                    )
                    page = context_a.new_page()
                    page.add_init_script(
                        _build_async_speech_init_script(
                            initial_voices=[
                                {"name": "Google हिन्दी", "lang": "hi-IN", "localService": True, "default": True}
                            ],
                            chunk_delay_ms=420,
                        )
                    )
                    console_errors, page_errors, server_5xx, ws_sent, ws_recv = (
                        self._attach_observers(page)
                    )

                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Tap #live-orb-btn -> greeting speaks asynchronously (>=420ms) while server quickly sends live.state("listening")
                    page.click("#live-orb-btn")
                    page.wait_for_function(
                        "() => (window.__speechProbe?.spoken?.length || 0) >= 1",
                        timeout=8000,
                    )
                    # Wait briefly until server has already sent live.state("listening"), while chunk timer (>=420ms) is still running
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if any(
                            m.get("type") == "live.state" and m.get("state") == "listening"
                            for m in ws_recv
                        ):
                            break
                        page.wait_for_timeout(20)

                    # Even AFTER server sent live.state("listening"), client MUST hold greeting_and_chatting/assistant_speaking with ttsPlaybackActive === true
                    mid_diag = page.evaluate("() => window.__biographerLiveDiag()")
                    self.assertTrue(mid_diag["ttsPlaybackActive"], f"Expected ttsPlaybackActive true past server listening: {mid_diag}")
                    self.assertIn(mid_diag["state"], ("greeting_and_chatting", "assistant_speaking"))

                    # Once async chunk onend fires, client transitions cleanly to listening
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening' && window.__biographerLiveDiag?.().ttsPlaybackActive === false",
                        timeout=6000,
                    )

                    # Part B: Mid-chunk barge_in before chunk 2 on a multi-chunk response (>180 chars)
                    page.click("#interview-type-summary")
                    page.fill(
                        "#interview-input",
                        "1994 mein Lucknow mein Nani ke ghar garmiyon mein sab bacche aam ke bagiche mein khelte the aur shaam ko chhat par kahaniyan sunte the",
                    )
                    spoken_before_turn = page.evaluate("() => window.__speechProbe.spoken.length")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        f"() => (window.__speechProbe?.spoken?.length || 0) > {spoken_before_turn} && window.__biographerLiveDiag?.().ttsPlaybackActive === true",
                        timeout=6000,
                    )
                    # Cancel mid-chunk 1 (at ~100ms, well before 420ms chunk 1 completes)
                    page.wait_for_timeout(100)
                    page.click("#live-orb-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().ttsPlaybackActive === false && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=4000,
                    )
                    page.wait_for_timeout(600)
                    spoken_after_cancel = page.evaluate("() => window.__speechProbe.spoken.length")
                    self.assertEqual(
                        spoken_after_cancel,
                        spoken_before_turn + 1,
                        "Chunk 2 must NOT speak after mid-chunk barge-in cancellation!",
                    )
                    self.assertTrue(any(m.get("type") == "barge_in" for m in ws_sent))

                    # Part D: Dedicated hung-utterance stall-watchdog probe (onend never fires)
                    page.evaluate("() => { window.__speechProbe.hangMode = true; }")
                    cancelled_before_hang = page.evaluate("() => window.__speechProbe.cancelled")
                    resumed_before_hang = page.evaluate("() => window.__speechProbe.resumed")
                    page.fill("#interview-input", "Diwali ki shaam ghar par diye jalaye")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().ttsPlaybackActive === true",
                        timeout=5000,
                    )
                    # Real per-chunk stall watchdog is Math.max(8000, len*180) ms -> recovers cleanly to listening
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().ttsPlaybackActive === false && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=30000,
                    )
                    probe_after_stall = page.evaluate("() => window.__speechProbe")
                    self.assertGreater(probe_after_stall["resumed"], resumed_before_hang)
                    self.assertGreater(probe_after_stall["cancelled"], cancelled_before_hang)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context_a is not None:
                        context_a.close()
                    browser.close()

            # Part C: voiceschanged dynamic recovery (0 voices initially -> voices arrive mid-session & mid-playback)
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context_b = None
                try:
                    context_b = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        permissions=["microphone"],
                    )
                    page_b = context_b.new_page()
                    page_b.add_init_script(
                        _build_async_speech_init_script(initial_voices=[], chunk_delay_ms=400)
                    )
                    console_errors_b, page_errors_b, server_5xx_b, ws_sent_b, ws_recv_b = (
                        self._attach_observers(page_b)
                    )
                    page_b.goto(srv.base_url, wait_until="networkidle")
                    page_b.wait_for_selector("#profile-select option", state="attached")

                    page_b.click("#live-orb-btn")
                    page_b.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening' && window.__biographerLiveDiag?.().activeSources === 0",
                        timeout=12000,
                    )
                    # Notice visible while 0 voices
                    self.assertFalse(
                        page_b.evaluate("() => document.getElementById('live-tts-notice').classList.contains('hidden')")
                    )

                    # Trigger a turn and fire voiceschanged mid-playback so we verify BOTH session.config(has_tts_voices=true),
                    # notice disappearing, AND audio.output.done still completing for the active burst!
                    page_b.click("#interview-type-summary")
                    page_b.fill("#interview-input", "Lucknow mein Nani ke ghar ki yaadein")
                    done_before = len([m for m in ws_recv_b if m.get("type") == "audio.output.done"])
                    deltas_before = len([m for m in ws_recv_b if m.get("type") == "audio.output.delta"])
                    page_b.click("#interview-send-btn")
                    deadline_start = time.monotonic() + 6.0
                    while time.monotonic() < deadline_start:
                        if len([m for m in ws_recv_b if m.get("type") == "audio.output.delta"]) > deltas_before:
                            break
                        page_b.wait_for_timeout(20)
                    page_b.wait_for_function(
                        "() => (window.__biographerLiveDiag?.().activeSources || 0) > 0",
                        timeout=6000,
                    )
                    page_b.evaluate(
                        """() => window.__testSetSpeechVoices([
                            { name: 'Google हिन्दी', lang: 'hi-IN', localService: true, default: true }
                        ])"""
                    )
                    page_b.wait_for_function(
                        "() => document.getElementById('live-tts-notice')?.classList.contains('hidden') === true",
                        timeout=5000,
                    )
                    # Wait for audio.output.done for the active burst
                    deadline = time.monotonic() + 6.0
                    while time.monotonic() < deadline:
                        done_now = [m for m in ws_recv_b if m.get("type") == "audio.output.done"]
                        configured_now = [
                            m for m in ws_recv_b
                            if m.get("type") == "session.configured" and m.get("has_tts_voices") is True
                        ]
                        if len(done_now) > done_before and configured_now:
                            break
                        page_b.wait_for_timeout(40)

                    self.assertTrue(
                        any(
                            m.get("type") == "session.config" and m.get("has_tts_voices") is True
                            for m in ws_sent_b
                        )
                    )
                    self.assertTrue(
                        any(
                            m.get("type") == "session.configured" and m.get("has_tts_voices") is True
                            for m in ws_recv_b
                        )
                    )
                    self.assertGreater(
                        len([m for m in ws_recv_b if m.get("type") == "audio.output.done"]),
                        done_before,
                    )

                    self.assertEqual(console_errors_b, [])
                    self.assertEqual(page_errors_b, [])
                    self.assertEqual(server_5xx_b, [])
                finally:
                    if context_b is not None:
                        context_b.close()
                    browser.close()

    def test_session1_intro_arc_session2_progression_and_quality_eval(self) -> None:
        """AC-3 + AC-4 + AC-5: Session 1 intro/focus arc, Session 2+ unexplored-era progression in Chrome, & evaluate_quality(run_browser_audit=True)==1.0."""
        with _LiveUvicornServer(self.config) as srv:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        permissions=["microphone"],
                    )
                    page = context.new_page()
                    console_errors, page_errors, server_5xx, _ws_sent, _ws_recv = (
                        self._attach_observers(page)
                    )
                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Create fresh English profile for crisp arc verification
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Asha Kapoor")
                    page.select_option("#new-profile-lang", "english")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Asha Kapoor')"
                    )

                    # Start Session 1 via Voice Orb
                    page.click("#live-orb-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=12000,
                    )
                    s1_greeting = page.locator("#transcript-feed .turn-bubble.role-assistant .turn-text").first.inner_text()
                    s1_hook = page.locator("#session-opening-hook").inner_text()
                    self.assertIn("welcome", s1_greeting.lower())
                    self.assertIn("welcome", s1_hook.lower())

                    # Session 1 Turn 1 with concrete anchor -> preserves {focus} while guiding to family/household
                    page.click("#interview-type-summary")
                    page.fill("#interview-input", "I grew up in Shimla during my childhood")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )
                    t1_reply = page.locator("#transcript-feed .turn-bubble.role-assistant .turn-text").nth(1).inner_text()
                    self.assertTrue("shimla" in t1_reply.lower() or "childhood" in t1_reply.lower())
                    self.assertIn("family", t1_reply.lower())

                    # Session 2 -> non-introductory hook & unexplored-era bridging
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 2 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=12000,
                    )
                    s2_hook = page.locator("#session-opening-hook").inner_text()
                    s2_goal = page.locator("#session-goal-text").inner_text()
                    self.assertNotEqual(s2_hook, s1_hook)
                    self.assertNotIn("welcome to your life story", s2_hook.lower())
                    self.assertTrue(
                        any(w in (s2_hook + " " + s2_goal).lower() for w in ("youth", "career", "family", "shimla", "childhood"))
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

        # Full evaluate_quality(..., run_browser_audit=True) == 1.0 on clean seeded + English DB
        q_root = self.root / "q_eval_voice_first"
        q_cfg = AppConfig(
            db_path=q_root / "q.db",
            media_dir=q_root / "media",
            transcript_dir=q_root / "transcripts",
        )
        seed_demo_personas(q_cfg)
        with _LiveUvicornServer(q_cfg) as q_srv:
            q_api = f"{q_srv.base_url}/api/v1"
            st_p, q_en = _http_json(
                f"{q_api}/profiles",
                method="POST",
                payload={"display_name": "Eleanor Kapoor", "preferred_language": "english"},
            )
            self.assertEqual(st_p, 201)
            st_s, q_sess = _http_json(
                f"{q_api}/profiles/{q_en['id']}/sessions",
                method="POST",
                payload={"language_mode": "english"},
            )
            self.assertEqual(st_s, 201)
            st_t, _ = _http_json(
                f"{q_api}/sessions/{q_sess['id']}/turns",
                method="POST",
                payload={
                    "user_text": "My childhood home in Shimla had a sunlit garden where my grandmother planted roses.",
                    "language_mode": "english",
                },
            )
            self.assertEqual(st_t, 201)
            st_b, _ = _http_json(
                f"{q_api}/profiles/{q_en['id']}/book/compile",
                method="POST",
                payload={},
            )
            self.assertEqual(st_b, 200)

        report = evaluate_quality(q_cfg, run_browser_audit=True)
        self.assertEqual(report["overall_score"], 1.0, report["details"])
        for metric_name, score in report["metrics"].items():
            self.assertEqual(score, 1.0, f"{metric_name}={score}: {report['details'].get(metric_name)}")


if __name__ == "__main__":
    unittest.main()
