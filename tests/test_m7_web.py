"""Real Chrome Playwright E2E test suite for M7-web against live Uvicorn + SQLite."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.request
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


class TestM7WebE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.db_path = root / "biographer_e2e.db"
        self.media_dir = root / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    @staticmethod
    def _attach_error_listeners(page):
        console_errors: list[str] = []
        page_errors: list[str] = []
        server_5xx: list[str] = []

        def on_console(msg):
            if msg.type == "error":
                console_errors.append(msg.text)

        def on_pageerror(err):
            page_errors.append(str(err))

        def on_response(resp):
            if resp.status >= 500:
                server_5xx.append(f"{resp.status} {resp.url}")

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        return console_errors, page_errors, server_5xx

    def test_ac1_ac2_interview_voice_grief_and_audio_playback(self) -> None:
        """Verify Hinglish/Hindi/mixed/grief turns, real MediaRecorder audio-only turn, 206 range, & TTS fallback."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx = self._attach_error_listeners(page)
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Create Profile A explicitly via UI
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Asha Devi")
                    page.select_option("#new-profile-lang", "hinglish")
                    page.fill("#new-profile-bio", "Lucknow memories")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Asha Devi')"
                    )

                    # Start Session 1
                    page.click("#new-session-btn")
                    page.wait_for_selector("#transcript-feed .turn-bubble.role-assistant")
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    self.assertTrue(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )

                    # Turn 1: Hinglish
                    page.fill(
                        "#interview-input",
                        "Bachpan mein Lucknow mein Nani ke ghar aam khate the",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3"
                    )

                    # Turn 2: Switch to Hindi (Devanagari)
                    page.select_option("#interview-lang-select", "hindi")
                    page.fill("#interview-input", "हाँ, मुझे अपनी नानी की बहुत याद आती है")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 5"
                    )

                    # Turn 3: Mixed script single turn
                    page.select_option("#interview-lang-select", "hinglish")
                    page.fill(
                        "#interview-input",
                        "मेरी Nani लखनऊ में रहती थीं aur unka aangan bahut bada tha",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 7"
                    )

                    # Turn 4: Grief turn (AC-1 tender condolence, zero celebratory words)
                    page.fill(
                        "#interview-input",
                        "Nani guzar gayi, hospital mein bahut dard tha",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 9"
                    )

                    turns_data = page.evaluate(
                        """() => Array.from(document.querySelectorAll('#transcript-feed .turn-bubble')).map(el => ({
                            role: el.classList.contains('role-assistant') ? 'assistant' : 'user',
                            text: el.querySelector('.turn-text')?.textContent || '',
                            meta: el.querySelector('.turn-meta')?.textContent || ''
                        }))"""
                    )
                    last_assistant = [t for t in turns_data if t["role"] == "assistant"][-1]
                    self.assertIn("grief_loss", last_assistant["meta"])
                    self.assertIn("aap", last_assistant["text"].lower())
                    for bad in ("badhai", "mubarak", "celebrate", "!"):
                        self.assertNotIn(bad, last_assistant["text"].lower())

                    # Click Read Aloud (graceful when Linux headless Chrome has 0 voices)
                    read_btn = page.locator("#transcript-feed .turn-bubble.role-assistant button:has-text('Read Aloud')").last
                    read_btn.click()

                    # Real MediaRecorder capture -> audio-only turn (AC-2 & INV-8)
                    page.click("#interview-record-btn")
                    page.wait_for_timeout(700)
                    page.click("#interview-record-btn")
                    page.wait_for_selector("#interview-pending-audio audio")

                    # Ensure textarea is empty -> true audio-only turn
                    page.fill("#interview-input", "")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 11"
                    )

                    audio_check = page.evaluate(
                        """async () => {
                            const audios = Array.from(document.querySelectorAll('#transcript-feed audio'));
                            const lastAudio = audios[audios.length - 1];
                            if (!lastAudio) return { found: false };
                            if (lastAudio.readyState < 1) {
                                await new Promise((resolve) => {
                                    const done = () => resolve();
                                    lastAudio.addEventListener('loadedmetadata', done, { once: true });
                                    setTimeout(done, 3000);
                                });
                            }
                            const feedText = document.getElementById('transcript-feed').textContent || '';
                            return {
                                found: true,
                                src: lastAudio.getAttribute('src'),
                                readyState: lastAudio.readyState,
                                error: lastAudio.error ? lastAudio.error.code : null,
                                hasAudioOnlyMarker: feedText.includes('Audio-only turn'),
                            };
                        }"""
                    )
                    self.assertTrue(audio_check["found"])
                    self.assertGreaterEqual(audio_check["readyState"], 1)
                    self.assertIsNone(audio_check["error"])
                    self.assertTrue(audio_check["hasAudioOnlyMarker"])

                    # Verify RFC 9110 Range 206 + X-Content-Type-Options: nosniff on real audio URL
                    audio_url = f"{base_url}{audio_check['src']}"
                    req = urllib.request.Request(audio_url, headers={"Range": "bytes=0-31"})
                    with urllib.request.urlopen(req) as resp:
                        self.assertEqual(resp.status, 206)
                        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                        self.assertEqual(len(resp.read()), 32)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_ac3_ac4_book_timeline_fts5_highlights_xss_and_revisions(self) -> None:
        """Verify hybrid Book+Timeline, FTS5 Devanagari/cross-script search, emoji+Devanagari offsets, XSS safety, audio-only annotation, v1->v2->v3, & export."""
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx = self._attach_error_listeners(page)
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Start Session 1 & submit rich turns including emoji + Devanagari + XSS payload
                    page.click("#new-session-btn")
                    page.wait_for_selector("#transcript-feed .turn-bubble")
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")

                    xss_turn = (
                        '🌺 1998 mein Bachpan mein Nani aur मेरी नानी 🪔 '
                        '<img src=x onerror="window.__xssFired=true"> लखनऊ में aam ke bagiche mein rehti थीं'
                    )
                    page.fill("#interview-input", xss_turn)
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3"
                    )

                    # Switch to Book & Timeline and compile
                    page.click('.tab-btn[data-tab="book"]')
                    page.click("#compile-book-btn")
                    page.wait_for_selector("#chapter-prose .chapter-para")

                    # Confirm XSS did not execute on compiled prose
                    self.assertIsNone(page.evaluate("() => window.__xssFired"))

                    # Test FTS5 Devanagari + cross-script + punctuation search (AC-3)
                    page.fill("#book-search-input", "नानी")
                    page.click("#book-search-btn")
                    page.wait_for_selector("#search-results-panel .card-white")
                    self.assertGreaterEqual(
                        page.locator("#search-results-panel .card-white").count(), 1
                    )

                    # Partial stem "नान" must NOT match "नानी" (Devanagari combining mark intact)
                    page.fill("#book-search-input", "नान")
                    page.click("#book-search-btn")
                    page.wait_for_function(
                        "() => document.getElementById('search-results-panel')?.textContent.includes('No matching')"
                    )

                    # Cross-script query "nani" matches Devanagari/Hinglish story
                    page.fill("#book-search-input", "nani")
                    page.click("#book-search-btn")
                    page.wait_for_selector("#search-results-panel .card-white")

                    # Punctuation query must not 500
                    page.fill("#book-search-input", "?:-C++")
                    page.click("#book-search-btn")
                    page.wait_for_function(
                        "() => document.getElementById('search-results-panel')?.textContent.includes('(0)')"
                    )
                    page.click("#book-search-clear-btn")

                    # Test Chronological Timeline view & filters
                    page.click("#subtab-timeline-btn")
                    page.wait_for_selector("#timeline-entries-list .timeline-item")
                    page.select_option("#timeline-era-filter", "bachpan")
                    page.fill("#timeline-topic-filter", "लखनऊ")
                    page.click("#timeline-filter-btn")
                    page.wait_for_selector("#timeline-entries-list .timeline-item")
                    page.click('#timeline-entries-list .timeline-item button:has-text("Open Chapter")')
                    page.wait_for_selector("#chapter-prose .chapter-para")

                    # Verify NFC code-point highlight offsets after astral emoji + Devanagari (INV-5)
                    # Programmatically select a substring containing "लखनऊ" inside #chapter-prose
                    sel_info = page.evaluate(
                        """() => {
                            const prose = document.getElementById('chapter-prose');
                            const paras = Array.from(prose.querySelectorAll('.chapter-para'));
                            const fullText = paras.map(p => p.textContent).join('\\n\\n').normalize('NFC');
                            const targetWord = 'लखनऊ';
                            for (const p of paras) {
                                const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT);
                                let node;
                                while ((node = walker.nextNode())) {
                                    const idx = node.nodeValue.indexOf(targetWord);
                                    if (idx !== -1) {
                                        const range = document.createRange();
                                        range.setStart(node, idx);
                                        range.setEnd(node, idx + targetWord.length);
                                        const sel = window.getSelection();
                                        sel.removeAllRanges();
                                        sel.addRange(range);
                                        prose.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
                                        return {
                                            fullText,
                                            preview: document.getElementById('highlight-quote-preview').textContent,
                                            badge: document.getElementById('highlight-offset-badge').textContent,
                                        };
                                    }
                                }
                            }
                            return null;
                        }"""
                    )
                    self.assertIsNotNone(sel_info)
                    self.assertEqual(sel_info["preview"], "लखनऊ")
                    # Parse offsets from badge and verify against Python NFC code-point indexing!
                    badge_nums = sel_info["badge"].split("[")[1].split("]")[0].split("..")
                    js_start, js_end = int(badge_nums[0]), int(badge_nums[1])
                    py_nfc = unicodedata.normalize("NFC", sel_info["fullText"])
                    self.assertEqual(py_nfc[js_start:js_end], "लखनऊ")

                    # Record voice feedback + XSS text note (text+audio, intent=correct_fact)
                    page.select_option("#annotation-intent", "correct_fact")
                    page.fill(
                        "#annotation-note-input",
                        '<script>window.__xssFired=true</script>Year was 1995 in Lucknow',
                    )
                    page.click("#annotation-record-btn")
                    page.wait_for_timeout(600)
                    page.click("#annotation-record-btn")
                    page.wait_for_selector("#annotation-pending-audio audio")
                    page.click("#save-annotation-btn")
                    page.wait_for_selector("#chapter-prose mark.story-highlight")
                    self.assertIsNone(page.evaluate("() => window.__xssFired"))

                    # Add second annotation with audio-only feedback (empty note_text, INV-8)
                    selected_second = page.evaluate(
                        """() => {
                            const prose = document.getElementById('chapter-prose');
                            const paras = Array.from(prose.querySelectorAll('.chapter-para'));
                            const targetWord = 'Nani';
                            for (const p of paras) {
                                const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT);
                                let node;
                                while ((node = walker.nextNode())) {
                                    const idx = node.nodeValue.indexOf(targetWord);
                                    if (idx !== -1) {
                                        const range = document.createRange();
                                        range.setStart(node, idx);
                                        range.setEnd(node, idx + targetWord.length);
                                        const sel = window.getSelection();
                                        sel.removeAllRanges();
                                        sel.addRange(range);
                                        prose.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
                                        return true;
                                    }
                                }
                            }
                            return false;
                        }"""
                    )
                    self.assertTrue(selected_second)
                    page.select_option("#annotation-intent", "expand")
                    page.fill("#annotation-note-input", "")
                    page.click("#annotation-record-btn")
                    page.wait_for_timeout(600)
                    page.click("#annotation-record-btn")
                    page.wait_for_selector("#annotation-pending-audio audio")
                    page.click("#save-annotation-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#annotations-list .card-white').length >= 2"
                    )
                    self.assertIn(
                        "Audio-only feedback",
                        page.locator("#annotations-list").inner_text(),
                    )

                    # Expand Chapter v1 -> v2 (checks DP-5 reconciliation badge)
                    page.fill("#expand-instruction-input", "Add warm morning tea detail")
                    page.click("#expand-chapter-btn")
                    page.wait_for_function(
                        "() => document.getElementById('chapter-reader-main')?.textContent.includes('Current v2')"
                    )
                    self.assertIn(
                        "DP-5 Reconciled",
                        page.locator("#chapter-reader-main").inner_text(),
                    )

                    # Diff v1 vs v2
                    page.select_option("#revision-select", "1")
                    page.click("#diff-revisions-btn")
                    page.wait_for_selector("#revision-diff-box .diff-line")

                    # Restore v1 -> v3 (INV-1 non-destructive rollback)
                    page.select_option("#revision-select", "1")
                    page.click("#restore-revision-btn")
                    page.wait_for_function(
                        "() => document.getElementById('chapter-reader-main')?.textContent.includes('Current v3')"
                    )

                    # Export Markdown & JSON (UTF-8 integrity)
                    page.click("#export-md-btn")
                    page.wait_for_selector("#book-export-preview")
                    self.assertIn("लखनऊ", page.locator("#book-export-preview").inner_text())

                    page.click("#export-json-btn")
                    page.wait_for_function(
                        "() => document.getElementById('book-export-panel')?.textContent.includes('EXPORTED JSON') || document.getElementById('book-export-panel')?.textContent.includes('Exported JSON')"
                    )
                    exported_json = json.loads(
                        page.locator("#book-export-preview").inner_text()
                    )
                    self.assertIn("chapters", exported_json)

                    # Click <mark> highlight & verify Resolve button works cleanly
                    page.locator("#chapter-prose mark.story-highlight").first.click()
                    if page.locator('#annotations-list button:has-text("Resolve")').count() > 0:
                        page.locator('#annotations-list button:has-text("Resolve")').first.click()
                        page.wait_for_function(
                            "() => document.getElementById('status-banner')?.textContent.includes('resolved')"
                        )

                    # Explore This Further launches focused interview session
                    page.locator('#annotations-list button:has-text("Explore This Further")').first.click()
                    page.wait_for_selector("#view-interview.active")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length >= 2"
                    )

                    # Mobile viewport (375x812) zero horizontal overflow across all 4 tabs
                    page.set_viewport_size({"width": 375, "height": 812})
                    for tab_name in ("interview", "book", "memory", "settings"):
                        page.click(f'.tab-btn[data-tab="{tab_name}"]')
                        page.wait_for_selector(f"#view-{tab_name}.active")
                        dims = page.evaluate(
                            """() => ({
                                scrollWidth: document.documentElement.scrollWidth,
                                innerWidth: window.innerWidth,
                                offenders: Array.from(document.querySelectorAll('*'))
                                    .map(e => ({ tag: e.tagName, id: e.id, cls: String(e.className), r: Math.round(e.getBoundingClientRect().right) }))
                                    .filter(x => x.r > window.innerWidth + 1)
                                    .slice(0, 10)
                            })"""
                        )
                        self.assertLessEqual(
                            dims["scrollWidth"],
                            dims["innerWidth"],
                            f"Horizontal overflow on tab '{tab_name}' at 375x812: {dims}",
                        )
                        if tab_name == "book":
                            page.click("#subtab-timeline-btn")
                            tl_dims = page.evaluate(
                                "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
                            )
                            self.assertLessEqual(
                                tl_dims["scrollWidth"],
                                tl_dims["innerWidth"],
                                f"Horizontal overflow on timeline subtab at 375x812: {tl_dims}",
                            )
                            page.click("#subtab-chapters-btn")

                    self.assertIsNone(page.evaluate("() => window.__xssFired"))
                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_ac5_ac6_memory_dedup_sessions_1_to_3_byok_isolation_and_restart_persistence(self) -> None:
        """Verify Nani/नानी dedup, Sessions 1->2->3 + deferral, Profile B isolation, masked BYOK preservation, & reload/restart persistence."""
        profile_a_name = "Meera Sharma"
        server_1 = _LiveUvicornServer(self.db_path, self.media_dir)
        base_url_1 = server_1.__enter__()
        try:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx = self._attach_error_listeners(page)
                    page.goto(base_url_1, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")

                    # Create Profile A
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", profile_a_name)
                    page.select_option("#new-profile-lang", "hinglish")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        f"() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('{profile_a_name}')"
                    )

                    # Session 1: mention Nani + नानी + College hostel
                    page.click("#new-session-btn")
                    page.wait_for_selector("#transcript-feed .turn-bubble")
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    hook1 = page.locator("#session-opening-hook").inner_text()
                    page.fill("#interview-input", "Bachpan mein Nani ke ghar jaate the")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3"
                    )
                    page.fill("#interview-input", "नानी की कहानियाँ और लखनऊ बहुत याद आते हैं")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 5"
                    )

                    # Record audio clip in Session 1 so we verify playback survives restart
                    page.click("#interview-record-btn")
                    page.wait_for_timeout(600)
                    page.click("#interview-record-btn")
                    page.wait_for_selector("#interview-pending-audio audio")
                    page.fill("#interview-input", "College hostel mein bhi bahut masti ki")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 7"
                    )

                    # Check Memory & Goals tab: Nani & नानी merged into one person row (mention_count >= 2)
                    page.click('.tab-btn[data-tab="memory"]')
                    page.wait_for_selector("#memory-items-list .card-white")
                    page.select_option("#memory-filter-type", "person")
                    page.wait_for_function(
                        "() => Array.from(document.querySelectorAll('#memory-items-list .card-white')).every(el => el.textContent.includes('person'))"
                    )
                    nani_cards = page.evaluate(
                        """() => Array.from(document.querySelectorAll('#memory-items-list .card-white'))
                            .map(el => el.textContent || '')
                            .filter(txt => txt.includes('Nani') || txt.includes('नानी'))"""
                    )
                    self.assertEqual(len(nani_cards), 1)
                    self.assertTrue(
                        any(f"mentions: {n}" in nani_cards[0] for n in range(2, 20))
                    )
                    page.select_option("#memory-filter-type", "")

                    # Session 2: verify distinct opening hook & submit deferral turn
                    page.click('.tab-btn[data-tab="interview"]')
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 2"
                    )
                    hook2 = page.locator("#session-opening-hook").inner_text()
                    self.assertNotEqual(hook1, hook2)
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")

                    page.fill("#interview-input", "Is baare mein baat nahi karni")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3"
                    )

                    # Session 3: distinct hook, deferred topic skipped
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 3"
                    )
                    hook3 = page.locator("#session-opening-hook").inner_text()
                    self.assertNotEqual(hook2, hook3)
                    self.assertNotEqual(hook1, hook3)

                    page.click('.tab-btn[data-tab="memory"]')
                    page.wait_for_selector("#memory-next-session-preview")
                    preview_txt = page.locator("#memory-next-session-preview").inner_text()
                    self.assertNotIn("Skipped deferred threads: 0", preview_txt)

                    # Settings: save BYOK key & verify masked hint preservation (INV-3)
                    page.click('.tab-btn[data-tab="settings"]')
                    page.select_option("#settings-provider", "gemini")
                    page.fill("#settings-model", "gemini-2.5-flash")
                    page.fill("#settings-api-key", "AIzaTestSecretKey9876")
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('****9876')"
                    )
                    self.assertEqual(page.input_value("#settings-api-key"), "")

                    # Change model only -> masked hint ****9876 preserved
                    page.fill("#settings-model", "gemini-2.5-pro")
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('settings-model')?.value === 'gemini-2.5-pro'"
                    )
                    self.assertIn("****9876", page.locator("#settings-key-status").inner_text())

                    # Profile B isolation (INV-2)
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Vikram B")
                    page.select_option("#new-profile-lang", "hinglish")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Vikram B')"
                    )
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('No API key stored')"
                    )
                    page.click('.tab-btn[data-tab="interview"]')
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 0"
                    )

                    # Switch back to Profile A and verify browser reload persistence
                    profile_a_val = page.evaluate(
                        f"""() => {{
                            const opts = Array.from(document.querySelectorAll('#profile-select option'));
                            return opts.find(o => o.textContent.includes('{profile_a_name}'))?.value || '';
                        }}"""
                    )
                    self.assertTrue(profile_a_val)
                    page.select_option("#profile-select", profile_a_val)
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 3"
                    )
                    page.reload(wait_until="networkidle")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 3"
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()
        finally:
            server_1.__exit__(None, None, None)

        # Restart fresh Uvicorn on a new port pointing to same db_path & media_dir!
        with _LiveUvicornServer(self.db_path, self.media_dir) as base_url_2:
            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(permissions=["microphone"])
                    page = context.new_page()
                    console_errors, page_errors, server_5xx = self._attach_error_listeners(page)
                    page.goto(base_url_2, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached")
                    profile_a_val = page.evaluate(
                        f"""() => {{
                            const opts = Array.from(document.querySelectorAll('#profile-select option'));
                            return opts.find(o => o.textContent.includes('{profile_a_name}'))?.value || '';
                        }}"""
                    )
                    page.select_option("#profile-select", profile_a_val)
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 3"
                    )

                    # Open Session 1 (select option[data-session-number="1"]) and verify uploaded audio still plays after server restart
                    s1_val = page.locator('#session-select option[data-session-number="1"]').get_attribute("value")
                    self.assertTrue(s1_val)
                    page.select_option("#session-select", s1_val)
                    page.wait_for_selector("#transcript-feed audio")
                    ready = page.evaluate(
                        """async () => {
                            const a = document.querySelector('#transcript-feed audio');
                            if (a.readyState < 1) {
                                await new Promise((resolve) => {
                                    a.addEventListener('loadedmetadata', resolve, { once: true });
                                    setTimeout(resolve, 3000);
                                });
                            }
                            return { readyState: a.readyState, error: a.error ? a.error.code : null };
                        }"""
                    )
                    self.assertGreaterEqual(ready["readyState"], 1)
                    self.assertIsNone(ready["error"])

                    # Verify masked BYOK hint still persists
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('****9876')"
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
