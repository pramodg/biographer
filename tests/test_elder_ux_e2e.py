"""Live Chrome Playwright E2E suite for AC-3 (frontend gaps) & AC-4 (elder UX audit)."""

from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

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


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, (json.loads(raw) if raw else None)


# Browser instrumentation init script strictly at the media/SpeechRecognition boundary:
# - Tracks every acquired MediaStreamTrack to verify zero leaked tracks (INV-9)
# - Allows controllable getUserMedia latency to test slow-getUserMedia abort guard
# - Observes SpeechRecognition.lang assignments without blocking native behavior
_MEDIA_PROBE_INIT_SCRIPT = """
(() => {
  const trackedTracks = [];
  window.__slowGumDelayMs = 0;
  window.__observedSpeechLangs = [];

  window.__trackedMediaSummary = () => ({
    totalTracks: trackedTracks.length,
    activeTrackCount: trackedTracks.filter((t) => t.readyState === 'live').length,
    states: trackedTracks.map((t) => t.readyState),
  });

  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
    const origGum = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async (constraints) => {
      const delay = Number(window.__slowGumDelayMs || 0);
      if (delay > 0) {
        await new Promise((resolve) => setTimeout(resolve, delay));
      }
      const stream = await origGum(constraints);
      for (const track of stream.getTracks()) {
        trackedTracks.push(track);
      }
      return stream;
    };
  }

  const NativeSpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (NativeSpeechRec) {
    class ObservedSpeechRecognition extends NativeSpeechRec {
      start() {
        window.__observedSpeechLangs.push(this.lang);
        return super.start();
      }
    }
    if (window.SpeechRecognition) {
      window.SpeechRecognition = ObservedSpeechRecognition;
    }
    if (window.webkitSpeechRecognition) {
      window.webkitSpeechRecognition = ObservedSpeechRecognition;
    }
  } else {
    class FallbackObservedSpeechRecognition {
      constructor() {
        this.lang = 'en-US';
        this.interimResults = false;
        this.continuous = false;
      }
      start() {
        window.__observedSpeechLangs.push(this.lang);
      }
      stop() {}
      abort() {}
    }
    window.webkitSpeechRecognition = FallbackObservedSpeechRecognition;
  }
})();
"""


class TestElderUxE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.db_path = root / "elder_ux_e2e.db"
        self.media_dir = root / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    @staticmethod
    def _attach_observers(page):
        console_errors: list[str] = []
        page_errors: list[str] = []
        server_5xx: list[str] = []
        settings_puts: list[dict[str, Any]] = []

        def on_console(msg):
            if msg.type == "error":
                console_errors.append(msg.text)

        def on_pageerror(err):
            page_errors.append(str(err))

        def on_response(resp):
            if resp.status >= 500:
                server_5xx.append(f"{resp.status} {resp.url}")

        def on_request(req):
            if req.method == "PUT" and "/settings" in req.url:
                settings_puts.append({"url": req.url, "body": req.post_data})

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        page.on("request", on_request)
        return console_errors, page_errors, server_5xx, settings_puts

    def test_ac3_a_bidirectional_mediarecorder_teardown_and_slow_gum_abort(self) -> None:
        """AC-3(a) + INV-9: Bidirectional Interview<->Book MediaRecorder teardown and slow-getUserMedia abort guard stop all tracks cleanly."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    page.add_init_script(_MEDIA_PROBE_INIT_SCRIPT)
                    console_errors, page_errors, server_5xx, _puts = self._attach_observers(page)
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Start session & switch to text_fallback so MediaRecorder clip tracks are isolated clearly
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )

                    # 1. Interview -> Book teardown while MediaRecorder is active
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    page.click("#interview-record-btn")
                    page.wait_for_function(
                        "() => document.getElementById('interview-record-btn')?.classList.contains('btn-recording')"
                    )
                    pre_switch = page.evaluate("() => window.__trackedMediaSummary()")
                    self.assertGreaterEqual(pre_switch["activeTrackCount"], 1)

                    page.click('.tab-btn[data-tab="book"]')
                    page.wait_for_selector("#view-book.active")
                    post_iv_to_book = page.evaluate("() => window.__trackedMediaSummary()")
                    self.assertEqual(post_iv_to_book["activeTrackCount"], 0)
                    self.assertFalse(
                        page.evaluate(
                            "() => document.getElementById('interview-record-btn')?.classList.contains('btn-recording')"
                        )
                    )

                    # Submit a turn so Book compiles a chapter with #annotation-record-btn
                    page.click('.tab-btn[data-tab="interview"]')
                    page.wait_for_selector("#view-interview.active")
                    page.fill("#interview-input", "Bachpan mein Lucknow mein Nani ke ghar aam khate the.")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )

                    page.click('.tab-btn[data-tab="book"]')
                    page.click("#compile-book-btn")
                    page.wait_for_selector("#annotation-record-btn")

                    # 2. Book -> Interview teardown while Book MediaRecorder is active
                    page.click("#annotation-record-btn")
                    page.wait_for_function(
                        "() => document.getElementById('annotation-record-btn')?.classList.contains('btn-recording')"
                    )
                    pre_book_switch = page.evaluate("() => window.__trackedMediaSummary()")
                    self.assertGreaterEqual(pre_book_switch["activeTrackCount"], 1)

                    page.click('.tab-btn[data-tab="interview"]')
                    page.wait_for_selector("#view-interview.active")
                    post_book_to_iv = page.evaluate("() => window.__trackedMediaSummary()")
                    self.assertEqual(post_book_to_iv["activeTrackCount"], 0)
                    self.assertFalse(
                        page.evaluate(
                            "() => document.getElementById('annotation-record-btn')?.classList.contains('btn-recording')"
                        )
                    )

                    # 3. Slow getUserMedia abort guard: click Record on Book, switch away before getUserMedia resolves
                    page.click('.tab-btn[data-tab="book"]')
                    page.wait_for_selector("#annotation-record-btn")
                    before_slow = page.evaluate("() => window.__trackedMediaSummary().totalTracks")
                    page.evaluate("() => { window.__slowGumDelayMs = 300; }")
                    page.click("#annotation-record-btn")
                    page.wait_for_timeout(30)
                    page.click('.tab-btn[data-tab="interview"]')
                    page.wait_for_timeout(450)
                    after_slow = page.evaluate("() => window.__trackedMediaSummary()")
                    self.assertGreater(after_slow["totalTracks"], before_slow)
                    self.assertEqual(after_slow["activeTrackCount"], 0)
                    self.assertFalse(
                        page.evaluate(
                            "() => document.getElementById('annotation-record-btn')?.classList.contains('btn-recording')"
                        )
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_ac3_b_d_e_mode_lock_dynamic_speech_lang_settings_and_profile_cleanup(self) -> None:
        """AC-3(b,d,e): Rapid #live-mode-toggle lock, dynamic speechLang + <html lang>, settings cloud drawer & inactive key badge, and profile-switch audio cleanup."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    page.add_init_script(_MEDIA_PROBE_INIT_SCRIPT)
                    console_errors, page_errors, server_5xx, settings_puts = self._attach_observers(page)
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Start Session
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )

                    # AC-3(b): Rapid double-click on #live-mode-toggle serializes cleanly (1 PUT only)
                    puts_before = len(settings_puts)
                    disabled_after_first = page.evaluate(
                        """() => {
                            const btn = document.getElementById('live-mode-toggle');
                            btn.click();
                            const dis = btn.disabled;
                            btn.click();
                            return dis;
                        }"""
                    )
                    self.assertTrue(disabled_after_first)
                    page.wait_for_function(
                        "() => !document.getElementById('live-mode-toggle').disabled && document.getElementById('live-voice-stage')?.dataset.liveState === 'text_fallback'"
                    )
                    self.assertEqual(len(settings_puts) - puts_before, 1)

                    # AC-3(d) + NI-000b: #ui-language-select owns <html lang>, while #interview-lang-select updates dynamic speechLang
                    page.select_option("#ui-language-select", "hi")
                    self.assertEqual(page.evaluate("() => document.documentElement.lang"), "hi")
                    page.select_option("#ui-language-select", "en")
                    self.assertEqual(page.evaluate("() => document.documentElement.lang"), "en")

                    page.select_option("#interview-lang-select", "hindi")
                    self.assertEqual(page.evaluate("() => document.documentElement.lang"), "en")

                    # Record clip in Interview -> SpeechRecognition receives 'hi-IN'
                    count_before_rec = page.evaluate("() => window.__observedSpeechLangs.length")
                    page.click("#interview-record-btn")
                    page.wait_for_function(
                        f"() => window.__observedSpeechLangs.length > {count_before_rec}"
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "hi-IN",
                    )
                    page.wait_for_timeout(450)
                    page.click("#interview-record-btn")
                    page.wait_for_selector("#interview-pending-audio audio")

                    # Switch to hinglish (keeping <html lang="en">) & toggle back to live_audio -> SpeechRecognition receives 'en-IN', then 'english' -> 'en-US'
                    page.select_option("#interview-lang-select", "hinglish")
                    self.assertEqual(page.evaluate("() => document.documentElement.lang"), "en")
                    count_before_live = page.evaluate("() => window.__observedSpeechLangs.length")
                    page.click("#live-mode-toggle")
                    page.wait_for_function(
                        f"() => window.__observedSpeechLangs.length > {count_before_live}",
                        timeout=10000,
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "en-IN",
                    )

                    count_before_en = page.evaluate("() => window.__observedSpeechLangs.length")
                    page.select_option("#interview-lang-select", "english")
                    page.wait_for_function(
                        f"() => window.__observedSpeechLangs.length > {count_before_en}",
                        timeout=10000,
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "en-US",
                    )
                    count_before_hg = page.evaluate("() => window.__observedSpeechLangs.length")
                    page.select_option("#interview-lang-select", "hinglish")
                    page.wait_for_function(
                        f"() => window.__observedSpeechLangs.length > {count_before_hg}",
                        timeout=10000,
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "en-IN",
                    )

                    # Submit a turn so Book compiles and we can attach pending annotation audio too
                    page.fill("#interview-input", "Bachpan mein Nani ke ghar jaate the.")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )
                    # Record a new pending audio in Interview so it sits in #interview-pending-audio
                    page.click("#interview-record-btn")
                    page.wait_for_timeout(450)
                    page.click("#interview-record-btn")
                    page.wait_for_selector("#interview-pending-audio audio")

                    # Compile book & record pending annotation audio in Book
                    page.click('.tab-btn[data-tab="book"]')
                    page.click("#compile-book-btn")
                    page.wait_for_selector("#annotation-record-btn")
                    page.click("#annotation-record-btn")
                    page.wait_for_timeout(450)
                    page.click("#annotation-record-btn")
                    page.wait_for_selector("#annotation-pending-audio audio")

                    # AC-3(e) Part 1: Settings progressive disclosure & Local mode inactive saved cloud key
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_selector("#settings-provider")
                    self.assertFalse(
                        page.evaluate("() => document.getElementById('settings-cloud-details').open")
                    )
                    self.assertIn("No API key stored", page.locator("#settings-key-status").inner_text())

                    page.select_option("#settings-provider", "gemini")
                    # Must open synchronously on change!
                    self.assertTrue(
                        page.evaluate("() => document.getElementById('settings-cloud-details').open")
                    )
                    page.fill("#settings-api-key", "AIzaElderAudit9876")
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('****9876')"
                    )

                    page.select_option("#settings-provider", "local")
                    self.assertFalse(
                        page.evaluate("() => document.getElementById('settings-cloud-details').open")
                    )
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('Local mode (saved cloud key ****9876 inactive)')"
                    )

                    # AC-3(e) Part 2: Create/switch profile clears pending audio clips in Interview & Book
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Dada Ji")
                    page.select_option("#new-profile-lang", "hindi")
                    page.fill("#new-profile-bio", "  Jaipur ki yaadein  ")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Dada Ji')"
                    )
                    self.assertEqual(page.locator("#interview-pending-audio audio").count(), 0)
                    self.assertEqual(page.locator("#annotation-pending-audio audio").count(), 0)
                    self.assertTrue(
                        page.evaluate(
                            "() => document.getElementById('interview-pending-audio')?.classList.contains('hidden')"
                        )
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_ac3_c_ni001_mark_filter_v1_v2_v3_and_ac4_f_g_h_book_memory_xss(self) -> None:
        """AC-3(c) + AC-4(f,g,h): NI-001 <mark> v1->v2->v3 filter, 0-voice Listen reset, Tap-to-Comment NFC offsets after astral emoji+NFD, Memory Safe Delete, and XSS=0."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx, _puts = self._attach_observers(page)
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Start session & submit 2 bachpan turns (Para 1: astral emoji + NFD Devanagari + XSS; Para 2: 1995 Shimla)
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    page.click("#live-mode-toggle")
                    page.wait_for_function(
                        "() => document.getElementById('live-voice-stage')?.dataset.liveState === 'text_fallback'"
                    )

                    # Paragraph 1 (story entry 1) with astral emoji + NFD Devanagari (क + ़ + ा) + XSS payload
                    nfd_para1 = (
                        '🌺 Bachpan mein मेरी नानी की क\u093cास कहानी 🪔 '
                        '<img src=x onerror="window.__xssFired=true">'
                    )
                    page.fill("#interview-input", nfd_para1)
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )

                    # Paragraph 2 (story entry 2)
                    para2_turn = "🪔 Bachpan mein 1995 mein Shimla aur Lucknow ke bagiche mein khelte the."
                    page.fill("#interview-input", para2_turn)
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 5",
                        timeout=10000,
                    )

                    # Switch to Book & compile v1
                    page.click('.tab-btn[data-tab="book"]')
                    page.click("#compile-book-btn")
                    page.wait_for_selector("#chapter-prose .chapter-para-block .para-comment-btn")
                    self.assertIsNone(page.evaluate("() => window.__xssFired"))

                    # AC-4(f) Part 1: #book-listen-btn must not stall when OS has 0 speechSynthesis voices
                    page.click("#book-listen-btn")
                    page.wait_for_timeout(120)
                    self.assertEqual(page.get_attribute("#book-listen-btn", "aria-pressed"), "false")
                    self.assertIn("Listen to Chapter", page.locator("#book-listen-btn").inner_text())

                    # AC-4(f) Part 2: Tap-to-Comment on Paragraph 2 (index 2 after intro + para 1) following astral-emoji+NFD Para 1
                    para_blocks = page.locator("#chapter-prose .chapter-para-block")
                    target_idx = None
                    for idx in range(para_blocks.count()):
                        txt = para_blocks.nth(idx).locator(".chapter-para").inner_text()
                        if "1995" in txt and "Shimla" in txt:
                            target_idx = idx
                            break
                    self.assertIsNotNone(target_idx, "Paragraph containing 1995 Shimla not found")
                    para_blocks.nth(target_idx).locator(".para-comment-btn").click()

                    preview_quote = page.locator("#highlight-quote-preview").inner_text()
                    offset_badge = page.locator("#highlight-offset-badge").inner_text()
                    m = re.search(r"\[(\d+)\.\.(\d+)\]", offset_badge)
                    self.assertIsNotNone(m, f"Expected [start..end] in {offset_badge!r}")
                    start_off, end_off = int(m.group(1)), int(m.group(2))
                    self.assertIn("1995", preview_quote)

                    page.select_option("#annotation-intent", "correct_fact")
                    page.fill("#annotation-note-input", "1996 mein Shimla aur Lucknow")
                    page.click("#save-annotation-btn")
                    page.wait_for_selector("#annotations-list .card-white")

                    # Verify exact Python NFC slice equality against stored chapter revision!
                    prof_id = page.input_value("#profile-select")
                    st_ch, chapters_json = _http_json(f"{base_url}/api/v1/profiles/{prof_id}/chapters")
                    self.assertEqual(st_ch, 200)
                    ch_id = chapters_json[0]["id"]
                    st_det, ch_detail = _http_json(f"{base_url}/api/v1/chapters/{ch_id}")
                    self.assertEqual(st_det, 200)
                    v1_id = ch_detail["revision"]["id"]
                    v1_nfc = unicodedata.normalize("NFC", ch_detail["revision"]["content"])
                    ann1 = ch_detail["annotations"][0]
                    self.assertEqual(ann1["start_offset"], start_off)
                    self.assertEqual(ann1["end_offset"], end_off)
                    self.assertEqual(v1_nfc[start_off:end_off], preview_quote)

                    # AC-3(c): Add a second pending annotation on v1 ('1995') that we leave UNSELECTED during expand
                    stale_q = "1995"
                    stale_idx = v1_nfc.index(stale_q)
                    st_a2, ann2 = _http_json(
                        f"{base_url}/api/v1/chapters/{ch_id}/annotations",
                        method="POST",
                        payload={
                            "chapter_revision_id": v1_id,
                            "start_offset": stale_idx,
                            "end_offset": stale_idx + len(stale_q),
                            "selected_quote": stale_q,
                            "intent": "add_detail",
                            "note_text": "Stale v1 pending note",
                        },
                    )
                    self.assertEqual(st_a2, 201)

                    # Expand v1 -> v2 applying ONLY ann1 (changing 1995 -> 1996) so ann2 cannot remap (stays pending on v1)
                    # and ann1 (applied on v1) has shifted/modified slice on v2!
                    st_exp, _exp_out = _http_json(
                        f"{base_url}/api/v1/chapters/{ch_id}/expand",
                        method="POST",
                        payload={
                            "expected_version": 1,
                            "annotation_ids": [ann1["id"]],
                            "custom_instruction": "1996 mein Shimla aur Lucknow",
                        },
                    )
                    self.assertEqual(st_exp, 200)
                    st_v2, v2_detail = _http_json(f"{base_url}/api/v1/chapters/{ch_id}")
                    self.assertEqual(st_v2, 200)
                    v2_anns = {a["id"]: a for a in v2_detail["annotations"]}
                    self.assertEqual(v2_anns[ann1["id"]]["status"], "applied")
                    self.assertEqual(v2_anns[ann1["id"]]["chapter_revision_id"], v1_id)
                    self.assertEqual(v2_anns[ann2["id"]]["status"], "pending")
                    self.assertEqual(v2_anns[ann2["id"]]["chapter_revision_id"], v1_id)

                    page.click('.tab-btn[data-tab="settings"]')
                    page.click('.tab-btn[data-tab="book"]')
                    page.wait_for_function(
                        "() => document.getElementById('chapter-reader-main')?.textContent.includes('Current v2')"
                    )
                    # Neither stale unremapped pending ann2 nor mismatched applied ann1 may paint <mark> on v2
                    v2_marks = page.locator("#chapter-prose mark.story-highlight").all_inner_texts()
                    self.assertEqual(v2_marks, [])

                    # Restore v1 -> creates v3 whose content matches v1 -> ann1 (.mark--applied) MUST highlight on v3!
                    page.select_option("#revision-select", "1")
                    page.click("#restore-revision-btn")
                    page.wait_for_function(
                        "() => document.getElementById('chapter-reader-main')?.textContent.includes('Current v3')",
                        timeout=10000,
                    )
                    v3_applied_marks = page.locator("#chapter-prose mark.story-highlight.mark--applied").all_inner_texts()
                    self.assertTrue(
                        any("Shimla" in t and "Lucknow" in t for t in v3_applied_marks),
                        f"Expected restored v3 applied mark, got {v3_applied_marks}",
                    )

                    # AC-4(g): Memory Safe Delete inline 2-step confirmation
                    page.click('.tab-btn[data-tab="memory"]')
                    page.wait_for_selector("#memory-items-list .card-white")
                    cards = page.locator("#memory-items-list .card-white")
                    count_before = cards.count()
                    self.assertGreaterEqual(count_before, 1)

                    first_card = cards.first
                    del_trigger = first_card.locator("button[aria-expanded]")
                    del_trigger.click()
                    confirm_bar = first_card.locator(".safe-delete-confirm")
                    self.assertTrue(confirm_bar.is_visible())
                    self.assertEqual(cards.count(), count_before)

                    confirm_bar.locator("button:has-text('Cancel')").click()
                    self.assertFalse(confirm_bar.is_visible())
                    self.assertEqual(cards.count(), count_before)

                    del_trigger.click()
                    confirm_bar.locator("button:has-text('Confirm Delete')").click()
                    page.wait_for_function(
                        f"() => document.querySelectorAll('#memory-items-list .card-white').length === {count_before - 1}"
                    )

                    # AC-4(h): Zero XSS execution, zero innerHTML in web/js/, and zero errors
                    js_dir = Path(__file__).resolve().parent.parent / "web" / "js"
                    for js_file in sorted(js_dir.glob("*.js")):
                        self.assertNotIn("innerHTML", js_file.read_text(encoding="utf-8"))
                    self.assertIsNone(page.evaluate("() => window.__xssFired"))
                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_ac4_a_b_c_d_e_elder_typography_touch_targets_scale_overflow_contrast_and_reduced_motion(self) -> None:
        """AC-4(a-e): Quantitative Chrome audit at 1280x800 & 375x812 across A/A+/A++, >=48px targets, 24x24 checkbox, >=7:1/4.5:1 contrast, reduced-motion, and 0 disabled landing buttons."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        permissions=["microphone"],
                    )
                    page = context.new_page()
                    console_errors, page_errors, server_5xx, _puts = self._attach_observers(page)
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # AC-4(e): 0-session landing shows zero disabled visible buttons
                    disabled_on_landing = page.evaluate(
                        """() => Array.from(document.querySelectorAll('button')).filter((b) => {
                            const r = b.getBoundingClientRect();
                            return r.width > 0 && r.height > 0 && b.disabled;
                        }).map((b) => b.id || b.textContent.trim())"""
                    )
                    self.assertEqual(disabled_on_landing, [])

                    # AC-4(a): Base body font-size >= 18px, line-height >= 1.7
                    body_metrics = page.evaluate(
                        """() => {
                            const cs = getComputedStyle(document.body);
                            return {
                                fontSize: parseFloat(cs.fontSize),
                                lineHeight: parseFloat(cs.lineHeight),
                            };
                        }"""
                    )
                    self.assertGreaterEqual(body_metrics["fontSize"], 18.0)
                    self.assertGreaterEqual(body_metrics["lineHeight"] / body_metrics["fontSize"], 1.7)

                    # Create session + turn + compile book so all prose/timeline/memory/settings views have rich content
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    page.click("#live-mode-toggle")
                    page.wait_for_function(
                        "() => document.getElementById('live-voice-stage')?.dataset.liveState === 'text_fallback'"
                    )
                    page.fill("#interview-input", "Bachpan mein Lucknow mein Nani ke ghar 1995 mein aam khate the.")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )
                    page.click('.tab-btn[data-tab="book"]')
                    page.click("#compile-book-btn")
                    page.wait_for_selector("#chapter-prose .chapter-para")

                    # Verify .turn-text and .chapter-prose typography & <= 68ch measure
                    prose_metrics = page.evaluate(
                        """() => {
                            const prose = document.getElementById('chapter-prose');
                            const cs = getComputedStyle(prose);
                            const ruler = document.createElement('span');
                            ruler.textContent = '0'.repeat(68);
                            ruler.style.font = cs.font;
                            ruler.style.visibility = 'hidden';
                            ruler.style.position = 'absolute';
                            ruler.style.whiteSpace = 'nowrap';
                            document.body.appendChild(ruler);
                            const ch68Px = ruler.getBoundingClientRect().width;
                            ruler.remove();
                            return {
                                fontSize: parseFloat(cs.fontSize),
                                lineHeight: parseFloat(cs.lineHeight),
                                widthPx: prose.getBoundingClientRect().width,
                                ch68Px,
                            };
                        }"""
                    )
                    self.assertGreaterEqual(prose_metrics["fontSize"], 20.0)
                    self.assertGreaterEqual(prose_metrics["lineHeight"] / prose_metrics["fontSize"], 1.85)
                    self.assertLessEqual(prose_metrics["widthPx"], prose_metrics["ch68Px"] + 2.0)

                    # AC-4(d): Contrast audit (WCAG AAA >= 7.0 body/muted ink, >= 4.5 interactive & :disabled & mid-tab-switch)
                    contrast_js = """(selectors) => {
                        function parseColor(str) {
                            const m = str.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                            if (!m) return null;
                            return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
                        }
                        function blend(fg, bg) {
                            const a = fg.a;
                            return {
                                r: fg.r * a + bg.r * (1 - a),
                                g: fg.g * a + bg.g * (1 - a),
                                b: fg.b * a + bg.b * (1 - a),
                                a: 1,
                            };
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
                            for (const layer of stack) {
                                out = blend(layer, out);
                            }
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
                            const l1 = lum(fg);
                            const l2 = lum(bg);
                            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                        }
                        const results = [];
                        for (const sel of selectors) {
                            for (const el of document.querySelectorAll(sel)) {
                                const r = el.getBoundingClientRect();
                                if (r.width <= 0 || r.height <= 0) continue;
                                const bg = effectiveBg(el);
                                const rawFg = parseColor(getComputedStyle(el).color);
                                const fg = rawFg.a < 1 ? blend(rawFg, bg) : rawFg;
                                results.push({
                                    sel,
                                    id: el.id || '',
                                    text: (el.textContent || '').trim().slice(0, 32),
                                    ratio: Number(ratio(fg, bg).toFixed(2)),
                                });
                            }
                        }
                        return results;
                    }"""
                    body_ratios = page.evaluate(contrast_js, ["body", ".chapter-prose", ".muted-text"])
                    for item in body_ratios:
                        self.assertGreaterEqual(item["ratio"], 7.0, f"Low body/muted contrast: {item}")

                    # Disabled button contrast check (temporarily disable #compile-book-btn in DOM? Better: inspect real disabled state or via settings save disabled/etc. Let's check actual CSS disabled tokens via probe button)
                    disabled_ratio = page.evaluate(
                        """() => {
                            const btn = document.createElement('button');
                            btn.className = 'btn-primary';
                            btn.disabled = true;
                            btn.textContent = 'Disabled Probe';
                            document.getElementById('app-main').appendChild(btn);
                            const cs = getComputedStyle(btn);
                            const fg = cs.color.match(/\\d+/g).map(Number);
                            const bg = cs.backgroundColor.match(/\\d+/g).map(Number);
                            btn.remove();
                            const lum = (arr) => {
                                const [r, g, b] = arr.map((v) => {
                                    const s = v / 255;
                                    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                                });
                                return 0.2126 * r + 0.7152 * g + 0.0722 * b;
                            };
                            const l1 = lum(fg), l2 = lum(bg);
                            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                        }"""
                    )
                    self.assertGreaterEqual(disabled_ratio, 4.5)

                    # Mid-tab-switch contrast probe (zero fade dip on .tab-btn)
                    tab_switch_samples = page.evaluate(
                        """async () => {
                            const btn = document.querySelector('.tab-btn[data-tab="memory"]');
                            const samples = [];
                            btn.click();
                            for (const waitMs of [0, 20, 50, 150]) {
                                if (waitMs > 0) await new Promise((r) => setTimeout(r, waitMs));
                                const cs = getComputedStyle(btn);
                                samples.push({ waitMs, color: cs.color, bg: cs.backgroundColor });
                            }
                            return samples;
                        }"""
                    )
                    for samp in tab_switch_samples:
                        fg = [int(x) for x in re.findall(r"\d+", samp["color"])[:3]]
                        bg = [int(x) for x in re.findall(r"\d+", samp["bg"])[:3]]
                        def _lum(c):
                            vals = [(v / 255.0) / 12.92 if (v / 255.0) <= 0.03928 else (((v / 255.0) + 0.055) / 1.055) ** 2.4 for v in c]
                            return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]
                        r = (max(_lum(fg), _lum(bg)) + 0.05) / (min(_lum(fg), _lum(bg)) + 0.05)
                        self.assertGreaterEqual(r, 4.5, f"Tab switch contrast dip at {samp}: {r}")

                    # Reduced-motion check
                    page.emulate_media(reduced_motion="reduce")
                    page.click('.tab-btn[data-tab="interview"]')
                    motion_styles = page.evaluate(
                        """() => ['.voice-orb-core', '.voice-orb-ring', '.live-vu-fill'].map((sel) => {
                            const el = document.querySelector(sel);
                            const cs = getComputedStyle(el);
                            return { sel, anim: cs.animationName, trans: cs.transitionDuration };
                        })"""
                    )
                    for ms in motion_styles:
                        self.assertEqual(ms["anim"], "none", f"Expected no animation under reduced-motion: {ms}")
                        self.assertEqual(ms["trans"], "0s", f"Expected 0s transition under reduced-motion: {ms}")
                    page.emulate_media(reduced_motion="no-preference")

                    # AC-4(c): A / A+ / A++ text scaling + localStorage persistence + 24px A++
                    page.click("#text-scale-large")
                    self.assertEqual(page.evaluate("() => localStorage.getItem('biographer.textScale')"), "large")
                    page.click("#text-scale-xlarge")
                    self.assertEqual(page.evaluate("() => localStorage.getItem('biographer.textScale')"), "xlarge")
                    page.reload(wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")
                    self.assertEqual(page.evaluate("() => document.documentElement.dataset.textScale"), "xlarge")
                    self.assertAlmostEqual(
                        page.evaluate("() => parseFloat(getComputedStyle(document.body).fontSize)"),
                        24.0,
                        places=1,
                    )

                    # AC-4(b) + AC-4(c): Touch targets >= 48px, 24x24 checkbox in .checkbox-row, 0px mobile overflow across A / A+ / A++
                    target_audit_js = """() => {
                        const bad = [];
                        for (const el of document.querySelectorAll('button, select, input:not([type="checkbox"]), textarea, summary, .resume-chip, .suggestion-chip')) {
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) continue;
                            if (r.height < 47.9) {
                                bad.push({ tag: el.tagName, id: el.id, h: r.height, w: r.width, text: (el.textContent || '').trim().slice(0, 30) });
                            }
                        }
                        const cb = document.getElementById('settings-clear-key');
                        let cbInfo = null;
                        if (cb && cb.getBoundingClientRect().width > 0) {
                            const cbr = cb.getBoundingClientRect();
                            const row = cb.closest('.checkbox-row');
                            const rowr = row ? row.getBoundingClientRect() : null;
                            cbInfo = { w: cbr.width, h: cbr.height, rowH: rowr ? rowr.height : 0 };
                        }
                        return { bad, cbInfo };
                    }"""
                    # Check 1280x800 touch targets + checkbox
                    for tab in ("interview", "book", "memory", "settings"):
                        page.click(f'.tab-btn[data-tab="{tab}"]')
                        page.wait_for_selector(f"#view-{tab}.active")
                        if tab == "settings":
                            page.evaluate("() => { document.getElementById('settings-cloud-details').open = true; }")
                        res = page.evaluate(target_audit_js)
                        self.assertEqual(res["bad"], [], f"Desktop <48px targets on {tab}: {res['bad']}")
                        if res["cbInfo"] is not None:
                            self.assertAlmostEqual(res["cbInfo"]["w"], 24.0, delta=1.0)
                            self.assertAlmostEqual(res["cbInfo"]["h"], 24.0, delta=1.0)
                            self.assertGreaterEqual(res["cbInfo"]["rowH"], 48.0)

                    # Mobile 375x812 across ALL 3 text scales (normal, large, xlarge) & ALL 4 tabs + subtabs
                    page.set_viewport_size({"width": 375, "height": 812})
                    for scale_btn_id, scale_name in (
                        ("#text-scale-normal", "normal"),
                        ("#text-scale-large", "large"),
                        ("#text-scale-xlarge", "xlarge"),
                    ):
                        page.click(scale_btn_id)
                        self.assertEqual(
                            page.evaluate("() => document.documentElement.dataset.textScale"),
                            scale_name,
                        )
                        for tab in ("interview", "book", "memory", "settings"):
                            page.click(f'.tab-btn[data-tab="{tab}"]')
                            page.wait_for_selector(f"#view-{tab}.active")
                            if tab == "settings":
                                page.evaluate("() => { document.getElementById('settings-cloud-details').open = true; }")
                            overflow = page.evaluate(
                                "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth, padL: parseFloat(getComputedStyle(document.querySelector('.tab-panel.active')).paddingLeft) })"
                            )
                            self.assertLessEqual(
                                overflow["scrollW"],
                                overflow["innerW"],
                                f"Mobile overflow at 375x812 scale={scale_name} tab={tab}: {overflow}",
                            )
                            # Mobile container padding stays px-clamped at 12px across A/A+/A++
                            self.assertLessEqual(overflow["padL"], 12.5)
                            res = page.evaluate(target_audit_js)
                            self.assertEqual(res["bad"], [], f"Mobile <48px targets scale={scale_name} tab={tab}: {res['bad']}")

                            if tab == "book":
                                page.click("#subtab-timeline-btn")
                                page.wait_for_selector("#timeline-entries-list")
                                tl_ov = page.evaluate(
                                    "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
                                )
                                self.assertLessEqual(
                                    tl_ov["scrollW"],
                                    tl_ov["innerW"],
                                    f"Timeline mobile overflow scale={scale_name}: {tl_ov}",
                                )
                                page.click("#subtab-chapters-btn")

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()


if __name__ == "__main__":
    unittest.main()
