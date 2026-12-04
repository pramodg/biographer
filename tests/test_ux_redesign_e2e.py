"""Comprehensive Chrome 158 E2E & visual audit suite for the Jony Ive UX redesign (M8-e2e-alignment)."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import uvicorn
from playwright.sync_api import sync_playwright

from app.config import AppConfig
from app.main import create_app
from app.services.mock_seed import seed_demo_personas
from app.services.quality_eval import evaluate_quality

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRATCH_DIR = _REPO_ROOT / ".a-team" / "2026-12-02-jony-ive-ux" / "scratch"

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

_MEDIA_PROBE_INIT_SCRIPT = """
(() => {
  window.__observedSpeechLangs = [];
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

_HINGLISH_FUNCTION_WORDS = frozenset(
    {
        "mein",
        "hai",
        "hain",
        "tha",
        "thi",
        "the",
        "ki",
        "ka",
        "ke",
        "ko",
        "se",
        "aur",
        "bahut",
        "yaad",
        "aapki",
        "aapke",
        "bataiye",
        "chaliye",
        "kya",
        "kaun",
        "kahan",
        "hum",
        "humne",
        "unhone",
        "meri",
        "mera",
        "mere",
        "apne",
        "apni",
        "waqt",
        "ghar",
    }
)
# Note: 'the' is an English article too, so only treat distinctly Hinglish words when verifying zero Hinglish function words in English replies
_STRICT_HINGLISH_FUNCTION_WORDS = _HINGLISH_FUNCTION_WORDS - {"the"}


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


class _SpyUpstreamConnection:
    def __init__(self, initial_frames: list[dict[str, Any]] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._pending: list[dict[str, Any] | None] = list(initial_frames or [])
        self._lock = threading.Lock()
        self._sent_cv = threading.Condition(self._lock)
        self._queue: asyncio.Queue[dict[str, Any] | None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.closed = False

    def wait_sent_sync(self, predicate, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._sent_cv:
            while not predicate(self.sent):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._sent_cv.wait(timeout=remaining)
            return True

    async def send_json(self, payload: dict[str, Any]) -> None:
        with self._sent_cv:
            self.sent.append(payload)
            self._sent_cv.notify_all()

    async def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        with self._lock:
            if self._queue is None:
                self._loop = asyncio.get_running_loop()
                self._queue = asyncio.Queue()
                while self._pending:
                    self._queue.put_nowait(self._pending.pop(0))
            queue = self._queue
        if timeout is not None:
            return await asyncio.wait_for(queue.get(), timeout=timeout)
        return await queue.get()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True
        with self._lock:
            if self._queue is not None and self._loop is not None:
                self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
            else:
                self._pending.append(None)


class _SpyUpstreamTransport:
    """Boundary spy strictly replacing outbound external TLS/WSS provider transport."""

    def __init__(self, conn: _SpyUpstreamConnection) -> None:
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
    ) -> _SpyUpstreamConnection:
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
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, (json.loads(raw) if raw else None)


def _script_ratios(text: str) -> tuple[float, float]:
    deva = len(re.findall(r"[\u0900-\u097F]+", text))
    latin = len(re.findall(r"[A-Za-z]+", text))
    total = deva + latin
    if total == 0:
        return 0.0, 0.0
    return latin / total, deva / total


class TestUxRedesignE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="biographer_ux_redesign_")
        self.root = Path(self._tmpdir.name)
        self.db_path = self.root / "ux_redesign.db"
        self.media_dir = self.root / "media"
        self.transcript_dir = self.root / "transcripts"
        self.config = AppConfig(
            db_path=self.db_path,
            media_dir=self.media_dir,
            transcript_dir=self.transcript_dir,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    @staticmethod
    def _attach_observers(page):
        console_errors: list[str] = []
        page_errors: list[str] = []
        server_5xx: list[str] = []
        page.on(
            "console",
            lambda m: console_errors.append(m.text) if m.type == "error" else None,
        )
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on(
            "response",
            lambda r: server_5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None,
        )
        return console_errors, page_errors, server_5xx

    @staticmethod
    def _collect_chrome_audit(page) -> dict[str, Any]:
        return page.evaluate(
            """() => {
                const isVisible = (el) => {
                    if (!el) return false;
                    if (el.closest('.sr-only')) return false;
                    if (el.closest('[data-user-content="true"]')) return false;
                    if (el.closest('#ui-language-select')) return false;
                    if (el.closest('#status-banner')) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const cs = getComputedStyle(el);
                    return cs.display !== 'none' && cs.visibility !== 'hidden';
                };
                const nodes = [];
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                let tn;
                while ((tn = walker.nextNode())) {
                    const val = (tn.nodeValue || '').trim();
                    if (!val) continue;
                    const el = tn.parentElement;
                    if (!isVisible(el)) continue;
                    nodes.push({ kind: 'text', tag: el.tagName, id: el.id || '', cls: String(el.className || ''), text: val });
                }
                for (const el of document.querySelectorAll('input[placeholder], textarea[placeholder]')) {
                    if (!isVisible(el)) continue;
                    if (el.id === 'settings-model' || el.id === 'settings-live-model' || el.id === 'settings-live-voice') continue;
                    const ph = (el.getAttribute('placeholder') || '').trim();
                    if (ph) nodes.push({ kind: 'placeholder', tag: el.tagName, id: el.id || '', text: ph });
                }
                for (const el of document.querySelectorAll('[aria-label]')) {
                    if (!isVisible(el)) continue;
                    const al = (el.getAttribute('aria-label') || '').trim();
                    if (al) nodes.push({ kind: 'aria-label', tag: el.tagName, id: el.id || '', text: al });
                }
                for (const sel of document.querySelectorAll('select')) {
                    if (!isVisible(sel) || sel.id === 'ui-language-select' || sel.closest('[data-user-content="true"]')) continue;
                    for (const opt of sel.options) {
                        const txt = (opt.textContent || '').trim();
                        if (txt) nodes.push({ kind: 'option', tag: 'OPTION', id: sel.id || '', text: txt });
                    }
                }
                for (const sum of document.querySelectorAll('summary')) {
                    if (!isVisible(sum)) continue;
                    const txt = (sum.textContent || '').trim();
                    if (txt) nodes.push({ kind: 'summary', tag: 'SUMMARY', id: sum.parentElement?.id || '', text: txt });
                }
                const banner = document.getElementById('status-banner');
                if (banner && banner.textContent.trim()) {
                    nodes.push({ kind: 'status-banner', tag: 'FOOTER', id: 'status-banner', text: banner.textContent.trim() });
                }

                const middot = nodes.filter(n => n.text.includes('\\u00b7'));
                const deva = nodes.filter(n => /[\\u0900-\\u097F]/.test(n.text));
                const allowedEnTokens = /^(?:A\\+{0,2}|AI|v\\d+(?:\\.\\d+)*|API|JSON|JSONL|Markdown|URL|UTC|REST|Google|Gemini|OpenAI|Anthropic|Claude|local|gemini|openai|anthropic|en-IN|hi-IN|en-US|px|mm|ok|OK|ready|\\d+(?:\\.\\d+)?px)$/i;
                const unlocalizedEn = [];
                for (const n of nodes) {
                    if (n.kind === 'status-banner') {
                        // Status banner interpolates user/provider strings (e.g. Kamala Sharma)
                        continue;
                    }
                    const words = n.text.match(/[A-Za-z][A-Za-z0-9+_-]*/g) || [];
                    const badWords = words.filter(w => !allowedEnTokens.test(w) && w.length >= 2);
                    if (badWords.length > 0) {
                        unlocalizedEn.push({ ...n, badWords });
                    }
                }
                return {
                    htmlLang: document.documentElement.lang,
                    title: document.title,
                    nodeCount: nodes.length,
                    middot,
                    deva,
                    unlocalizedEn,
                };
            }"""
        )

    def _audit_all_views_chrome(self, page, expected_lang: str) -> None:
        # Open all visible drawers and visit all 4 tabs + Timeline subtab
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
            audit = self._collect_chrome_audit(page)
            self.assertEqual(audit["htmlLang"], expected_lang)
            self.assertEqual(audit["middot"], [], f"Found middot in {expected_lang} on {tab}: {audit['middot']}")
            if expected_lang == "en":
                self.assertEqual(audit["deva"], [], f"Found Devanagari chrome in en on {tab}: {audit['deva']}")
            else:
                self.assertEqual(
                    audit["unlocalizedEn"],
                    [],
                    f"Found unlocalized English chrome in hi on {tab}: {audit['unlocalizedEn']}",
                )
            if tab == "book":
                page.click("#subtab-timeline-btn")
                page.wait_for_selector("#timeline-entries-list", timeout=10000)
                tl_audit = self._collect_chrome_audit(page)
                self.assertEqual(tl_audit["middot"], [], f"Found middot in timeline ({expected_lang})")
                if expected_lang == "en":
                    self.assertEqual(tl_audit["deva"], [], f"Found Devanagari in timeline en: {tl_audit['deva']}")
                else:
                    self.assertEqual(
                        tl_audit["unlocalizedEn"],
                        [],
                        f"Found unlocalized English in timeline hi: {tl_audit['unlocalizedEn']}",
                    )
                page.click("#subtab-chapters-btn")

    def test_single_language_chrome_and_non_destructive_switch(self) -> None:
        """AC-1 + INV-6: STRINGS key parity, 0 middot/mixed chrome in en & hi across all tabs/drawers, & non-destructive live switch."""
        node_script = """
import * as ui from "./web/js/ui_labels.js";
const enKeys = Object.keys(ui.STRINGS.en).sort();
const hiKeys = Object.keys(ui.STRINGS.hi).sort();
if (JSON.stringify(enKeys) !== JSON.stringify(hiKeys)) {
  throw new Error("STRINGS key parity mismatch");
}
for (const k of enKeys) {
  if (ui.STRINGS.en[k].includes("\\u00b7") || ui.STRINGS.hi[k].includes("\\u00b7")) {
    throw new Error("Middle dot found in key: " + k);
  }
  if (/[\\u0900-\\u097F]/.test(ui.STRINGS.en[k])) {
    throw new Error("Devanagari found in STRINGS.en: " + k);
  }
}
console.log("PARITY_OK", enKeys.length);
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("PARITY_OK", proc.stdout)

        seed_res = seed_demo_personas(self.config)
        kamala_id = next(p["id"] for p in seed_res["profiles"] if p["slug"] == "kamala-sharma")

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
                    console_errors, page_errors, server_5xx = self._attach_observers(page)

                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached", timeout=10000)
                    page.select_option("#profile-select", kamala_id)
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 4",
                        timeout=10000,
                    )

                    # 1. Full chrome audit in default English
                    self.assertEqual(page.input_value("#ui-language-select"), "en")
                    self._audit_all_views_chrome(page, "en")

                    # 2. Prepare dirty Book state (pendingSelection + note + open drawer)
                    page.click('.tab-btn[data-tab="book"]')
                    page.wait_for_selector("#chapter-prose .chapter-para-block .para-comment-btn", timeout=10000)
                    page.locator("#chapter-prose .chapter-para-block .para-comment-btn").first.click()
                    expected_badge = page.locator("#highlight-offset-badge").inner_text()
                    self.assertRegex(expected_badge, r"\[\d+\.\.\d+\]")
                    page.fill("#annotation-note-input", "Keep this unsaved book note")
                    page.evaluate("() => { document.getElementById('chapter-provenance-details').open = true; }")

                    # 3. Switch to Interview, start active Live WS session + dirty draft + open raw logs drawer
                    page.click('.tab-btn[data-tab="interview"]')
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    pre_epoch = page.evaluate("() => window.__biographerLiveDiag().connectionEpoch")
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    page.fill("#interview-input", "Keep this unsaved interview draft")
                    page.locator("#session-raw-logs-details > summary").click()
                    page.wait_for_function(
                        "() => document.getElementById('session-raw-logs-details')?.open === true",
                        timeout=10000,
                    )

                    # 4. Live non-destructive switch en -> hi during active WS
                    page.select_option("#ui-language-select", "hi")
                    self.assertEqual(page.evaluate("() => document.documentElement.lang"), "hi")
                    self.assertEqual(
                        page.evaluate("() => localStorage.getItem('biographer_ui_lang')"),
                        "hi",
                    )
                    post_diag = page.evaluate("() => window.__biographerLiveDiag()")
                    self.assertEqual(post_diag["wsReadyState"], 1)
                    self.assertEqual(post_diag["connectionEpoch"], pre_epoch)
                    self.assertEqual(page.input_value("#interview-input"), "Keep this unsaved interview draft")
                    self.assertTrue(
                        page.evaluate("() => document.getElementById('session-raw-logs-details')?.open === true")
                    )

                    # Inspect Book DOM in-place without tearing down WS
                    book_preserved = page.evaluate(
                        """() => ({
                            note: document.getElementById('annotation-note-input')?.value,
                            badge: document.getElementById('highlight-offset-badge')?.textContent,
                            provOpen: Boolean(document.getElementById('chapter-provenance-details')?.open),
                        })"""
                    )
                    self.assertEqual(book_preserved["note"], "Keep this unsaved book note")
                    self.assertRegex(book_preserved["badge"] or "", r"\[\d+\.\.\d+\]")
                    self.assertTrue(book_preserved["provOpen"])

                    # Switch back to en preserving WS & drafts, then back to hi to audit all views in hi
                    page.select_option("#ui-language-select", "en")
                    self.assertEqual(page.evaluate("() => document.documentElement.lang"), "en")
                    self.assertEqual(page.evaluate("() => window.__biographerLiveDiag().wsReadyState"), 1)
                    self.assertEqual(page.input_value("#interview-input"), "Keep this unsaved interview draft")

                    page.select_option("#ui-language-select", "hi")
                    self._audit_all_views_chrome(page, "hi")

                    # 5. Reload persistence in hi
                    page.reload(wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached", timeout=10000)
                    self.assertEqual(page.input_value("#ui-language-select"), "hi")
                    self.assertEqual(page.evaluate("() => document.documentElement.lang"), "hi")
                    self.assertEqual(
                        page.evaluate("() => localStorage.getItem('biographer_ui_lang')"),
                        "hi",
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

    def test_adaptive_audio_languages_cloud_spy_and_quality_eval(self) -> None:
        """AC-2 + INV-7: hinglish defaults, Harpreet auto normalization, homograph English->Hindi->Hinglish over REST+WS+cloud spy, SpeechRecognition.lang, & quality_eval==1.0."""
        seed_res = seed_demo_personas(self.config)
        harpreet_id = next(p["id"] for p in seed_res["profiles"] if p["slug"] == "harpreet-kaur")

        with _LiveUvicornServer(self.config) as srv:
            base_url = srv.base_url
            api_base = f"{base_url}/api/v1"

            # Seed an explicit English profile via real HTTP so evaluate_quality covers English+Hinglish+Hindi+auto
            st_p, en_prof = _http_json(
                f"{api_base}/profiles",
                method="POST",
                payload={"display_name": "Eleanor Nair", "preferred_language": "english"},
            )
            self.assertEqual(st_p, 201)
            self.assertEqual(en_prof["preferred_language"], "english")
            st_s, en_sess = _http_json(
                f"{api_base}/profiles/{en_prof['id']}/sessions",
                method="POST",
                payload={"language_mode": "english"},
            )
            self.assertEqual(st_s, 201)
            st_t, _en_turn = _http_json(
                f"{api_base}/sessions/{en_sess['id']}/turns",
                method="POST",
                payload={
                    "user_text": "My childhood home in Shimla had a sunlit garden where my grandmother planted roses.",
                    "language_mode": "english",
                },
            )
            self.assertEqual(st_t, 201)
            st_c, compiled = _http_json(
                f"{api_base}/profiles/{en_prof['id']}/book/compile",
                method="POST",
                payload={},
            )
            self.assertEqual(st_c, 200)
            self.assertGreaterEqual(len(compiled["chapters"]), 1)

            # Verify API default is hinglish
            st_def, def_prof = _http_json(
                f"{api_base}/profiles",
                method="POST",
                payload={"display_name": "Default Lang Check"},
            )
            self.assertEqual(st_def, 201)
            self.assertEqual(def_prof["preferred_language"], "hinglish")

            with sync_playwright() as pw:
                browser = _launch_chrome(pw)
                context = None
                try:
                    context = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        permissions=["microphone"],
                    )
                    page = context.new_page()
                    page.add_init_script(_MEDIA_PROBE_INIT_SCRIPT)
                    console_errors, page_errors, server_5xx = self._attach_observers(page)

                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached", timeout=10000)

                    # 1. Default new profile form defaults to "hinglish"
                    page.click("#new-profile-btn")
                    self.assertEqual(page.input_value("#new-profile-lang"), "hinglish")
                    page.click("#cancel-new-profile-btn")

                    # 2. Legacy "auto" (Harpreet Kaur) normalizes cleanly without 422 or selectedIndex === -1
                    page.select_option("#profile-select", harpreet_id)
                    page.wait_for_function(
                        "() => document.getElementById('interview-lang-select')?.value === 'hinglish' && document.getElementById('interview-lang-select')?.selectedIndex >= 0",
                        timeout=10000,
                    )
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_function(
                        "() => document.getElementById('settings-lang')?.value === 'hinglish' && document.getElementById('settings-lang')?.selectedIndex >= 0",
                        timeout=10000,
                    )
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => !document.getElementById('status-banner')?.classList.contains('is-error')",
                        timeout=10000,
                    )

                    # 3. Create fresh profile (default hinglish) and test adaptive switching in BOTH REST and Live WS
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Adaptive Storyteller")
                    self.assertEqual(page.input_value("#new-profile-lang"), "hinglish")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Adaptive Storyteller')",
                        timeout=10000,
                    )
                    page.click('.tab-btn[data-tab="interview"]')
                    page.wait_for_selector("#view-interview.active", timeout=10000)

                    # 3a. Live WS path in default "hinglish"
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    self.assertEqual(page.input_value("#interview-lang-select"), "hinglish")

                    # Dynamic SpeechRecognition.lang check: hinglish -> english -> hindi -> hinglish
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "en-IN",
                    )
                    cnt_en = page.evaluate("() => window.__observedSpeechLangs.length")
                    page.select_option("#interview-lang-select", "english")
                    page.wait_for_function(
                        f"() => window.__observedSpeechLangs.length > {cnt_en}",
                        timeout=10000,
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "en-US",
                    )
                    cnt_hi = page.evaluate("() => window.__observedSpeechLangs.length")
                    page.select_option("#interview-lang-select", "hindi")
                    page.wait_for_function(
                        f"() => window.__observedSpeechLangs.length > {cnt_hi}",
                        timeout=10000,
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "hi-IN",
                    )
                    cnt_hg = page.evaluate("() => window.__observedSpeechLangs.length")
                    page.select_option("#interview-lang-select", "hinglish")
                    page.wait_for_function(
                        f"() => window.__observedSpeechLangs.length > {cnt_hg}",
                        timeout=10000,
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__observedSpeechLangs[window.__observedSpeechLangs.length - 1]"),
                        "en-IN",
                    )

                    # Adaptive turns over Live WS starting in default "hinglish":
                    # (i) English with Indian proper nouns + homographs ("main", "Lucknow")
                    self.assertFalse(
                        page.evaluate("() => Boolean(document.getElementById('interview-type-details')?.open)")
                    )
                    page.click("#interview-type-details > summary")
                    page.fill(
                        "#interview-input",
                        "The main gate of our Lucknow home where my grandmother lived",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )
                    # (ii) Devanagari Hindi turn
                    page.fill("#interview-input", "हाँ, मुझे अपनी नानी की बहुत याद आती है")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 5",
                        timeout=10000,
                    )
                    # (iii) Hinglish turn
                    page.fill("#interview-input", "Bachpan mein Nani ke ghar sab milkar aam khate the")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 7",
                        timeout=10000,
                    )

                    ws_replies = page.evaluate(
                        "() => Array.from(document.querySelectorAll('#transcript-feed .turn-bubble.role-assistant .turn-text')).map(e => e.textContent || '')"
                    )
                    # Reply 1 (after greeting): English
                    lat1, _ = _script_ratios(ws_replies[1])
                    self.assertGreaterEqual(lat1, 0.85, f"Expected English reply on WS, got: {ws_replies[1]!r}")
                    words1 = set(re.findall(r"[a-z]+", ws_replies[1].lower()))
                    self.assertEqual(words1 & _STRICT_HINGLISH_FUNCTION_WORDS, set(), f"Hinglish leaked into WS English reply: {ws_replies[1]!r}")
                    # Reply 2: Devanagari Hindi
                    _, dev2 = _script_ratios(ws_replies[2])
                    self.assertGreaterEqual(dev2, 0.65, f"Expected Devanagari reply on WS, got: {ws_replies[2]!r}")
                    # Reply 3: Hinglish
                    lat3, dev3 = _script_ratios(ws_replies[3])
                    self.assertGreaterEqual(lat3, 0.85, f"Expected Hinglish reply on WS, got: {ws_replies[3]!r}")
                    self.assertEqual(dev3, 0.0, f"Unexpected Devanagari in Hinglish reply: {ws_replies[3]!r}")

                    # 3b. REST path in default "hinglish" (text_fallback mode)
                    page.click("#live-mode-toggle")
                    page.wait_for_function(
                        "() => document.getElementById('live-voice-stage')?.dataset.liveState === 'text_fallback'",
                        timeout=10000,
                    )
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length === 1",
                        timeout=10000,
                    )
                    page.fill(
                        "#interview-input",
                        "The main gate of our Lucknow home where my grandmother lived",
                    )
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 3",
                        timeout=10000,
                    )
                    page.fill("#interview-input", "हाँ, मुझे अपनी नानी की बहुत याद आती है")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 5",
                        timeout=10000,
                    )
                    page.fill("#interview-input", "Bachpan mein Nani ke ghar sab milkar aam khate the")
                    page.click("#interview-send-btn")
                    page.wait_for_function(
                        "() => document.querySelectorAll('#transcript-feed .turn-bubble').length >= 7",
                        timeout=10000,
                    )
                    rest_replies = page.evaluate(
                        "() => Array.from(document.querySelectorAll('#transcript-feed .turn-bubble.role-assistant .turn-text')).map(e => e.textContent || '')"
                    )
                    lat_r1, _ = _script_ratios(rest_replies[1])
                    self.assertGreaterEqual(lat_r1, 0.85)
                    self.assertEqual(
                        set(re.findall(r"[a-z]+", rest_replies[1].lower())) & _STRICT_HINGLISH_FUNCTION_WORDS,
                        set(),
                    )
                    _, dev_r2 = _script_ratios(rest_replies[2])
                    self.assertGreaterEqual(dev_r2, 0.65)
                    lat_r3, dev_r3 = _script_ratios(rest_replies[3])
                    self.assertGreaterEqual(lat_r3, 0.85)
                    self.assertEqual(dev_r3, 0.0)

                    # 4. Cloud Live WS Spy: OpenAIRealtimeAdapter session.update + GeminiLiveAdapter priming on mid-session #interview-lang-select change
                    page.click('.tab-btn[data-tab="settings"]')
                    page.wait_for_selector("#settings-provider", timeout=10000)
                    page.select_option("#settings-interaction-mode", "live_audio")
                    page.select_option("#settings-provider", "openai")
                    page.fill("#settings-api-key", "sk-openai-ux-spy-1234")
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('****1234')",
                        timeout=10000,
                    )

                    openai_conn = _SpyUpstreamConnection(initial_frames=[{"type": "session.created"}])
                    srv.app.state.container.live_session.transport = _SpyUpstreamTransport(openai_conn)

                    page.click('.tab-btn[data-tab="interview"]')
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    page.select_option("#interview-lang-select", "english")
                    self.assertTrue(
                        openai_conn.wait_sent_sync(
                            lambda frames: len([f for f in frames if f.get("type") == "session.update"]) >= 2,
                            timeout=5.0,
                        )
                    )
                    updates = [f for f in openai_conn.sent if f.get("type") == "session.update"]
                    self.assertIn("English", updates[-1]["session"]["instructions"])

                    # GeminiLiveAdapter spy
                    page.click('.tab-btn[data-tab="settings"]')
                    page.select_option("#settings-provider", "gemini")
                    page.fill("#settings-api-key", "AIzaGeminiUxSpy5678")
                    page.click("#settings-save-btn")
                    page.wait_for_function(
                        "() => document.getElementById('settings-key-status')?.textContent.includes('****5678')",
                        timeout=10000,
                    )

                    gemini_conn = _SpyUpstreamConnection(initial_frames=[{"setupComplete": {}}])
                    srv.app.state.container.live_session.transport = _SpyUpstreamTransport(gemini_conn)

                    page.click('.tab-btn[data-tab="interview"]')
                    page.click("#new-session-btn")
                    page.wait_for_function(
                        "() => window.__biographerLiveDiag?.().wsReadyState === 1 && window.__biographerLiveDiag?.().state === 'listening'",
                        timeout=10000,
                    )
                    page.select_option("#interview-lang-select", "english")
                    self.assertTrue(
                        gemini_conn.wait_sent_sync(
                            lambda frames: any(
                                "clientContent" in f
                                and "Respond in warm, natural, empathetic English" in json.dumps(f)
                                for f in frames
                            ),
                            timeout=5.0,
                        )
                    )
                    primes = [f for f in gemini_conn.sent if "clientContent" in f]
                    self.assertFalse(primes[-1]["clientContent"]["turnComplete"])
                    self.assertIn(
                        "Respond in warm, natural, empathetic English",
                        primes[-1]["clientContent"]["turns"][0]["parts"][0]["text"],
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                    self.assertEqual(server_5xx, [])
                finally:
                    if context is not None:
                        context.close()
                    browser.close()

        # 5. Full evaluate_quality(..., run_browser_audit=True) == 1.0 on separate clean seeded + English DB
        q_root = self.root / "q_eval_clean"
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
                payload={"display_name": "Mary Kapoor", "preferred_language": "english"},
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

    def test_descending_sessions_spatial_budgets_and_visual_proof(self) -> None:
        """AC-3 + AC-4 + INV-2 + INV-3: Descending #session-select, desktop/mobile spatial budgets in normal & A++ across en & hi, 0 mid-word wraps, & after_*.png capture."""
        seed_res = seed_demo_personas(self.config)
        kamala_id = next(p["id"] for p in seed_res["profiles"] if p["slug"] == "kamala-sharma")

        _SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
        metrics_capture: dict[str, Any] = {}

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
                    console_errors, page_errors, server_5xx = self._attach_observers(page)

                    page.goto(srv.base_url, wait_until="networkidle")
                    page.wait_for_selector("#profile-select option", state="attached", timeout=10000)

                    # 0-session landing check: #session-select enabled with actionable placeholder option
                    page.click("#new-profile-btn")
                    page.fill("#new-profile-name", "Zero Session Elder")
                    page.click('#new-profile-form button[type="submit"]')
                    page.wait_for_function(
                        "() => document.querySelector('#profile-select')?.selectedOptions[0]?.textContent.includes('Zero Session Elder') && document.querySelectorAll('#session-select option[data-session-number]').length === 0",
                        timeout=10000,
                    )
                    zero_state = page.evaluate(
                        """() => {
                            const sel = document.getElementById('session-select');
                            return {
                                disabled: Boolean(sel?.disabled),
                                optCount: sel?.options.length || 0,
                                firstVal: sel?.options[0]?.value,
                                firstText: sel?.options[0]?.textContent || '',
                            };
                        }"""
                    )
                    self.assertFalse(zero_state["disabled"])
                    self.assertEqual(zero_state["optCount"], 1)
                    self.assertEqual(zero_state["firstVal"], "")
                    self.assertTrue(len(zero_state["firstText"].strip()) > 0)

                    # Switch to Kamala Sharma: verify strictly descending [4, 3, 2, 1], Session 4 auto-selected
                    page.select_option("#profile-select", kamala_id)
                    page.wait_for_function(
                        "() => document.querySelectorAll('#session-select option[data-session-number]').length === 4",
                        timeout=10000,
                    )
                    session_info = page.evaluate(
                        """() => {
                            const sel = document.getElementById('session-select');
                            const opts = Array.from(sel.querySelectorAll('option[data-session-number]'));
                            return {
                                nums: opts.map(o => Number(o.dataset.sessionNumber)),
                                selectedNum: Number(sel.selectedOptions[0]?.dataset.sessionNumber || 0),
                                selectedVal: sel.value,
                            };
                        }"""
                    )
                    self.assertEqual(session_info["nums"], [4, 3, 2, 1])
                    self.assertEqual(session_info["selectedNum"], 4)

                    # Switch cleanly to Session 1 and back to Session 4
                    s1_val = page.locator('#session-select option[data-session-number="1"]').get_attribute("value")
                    page.select_option("#session-select", s1_val)
                    page.wait_for_function(
                        "() => Number(document.getElementById('session-select')?.selectedOptions[0]?.dataset.sessionNumber) === 1",
                        timeout=10000,
                    )
                    page.select_option("#session-select", session_info["selectedVal"])
                    page.wait_for_function(
                        "() => Number(document.getElementById('session-select')?.selectedOptions[0]?.dataset.sessionNumber) === 4",
                        timeout=10000,
                    )

                    # Verify paused session shows (Paused) in en and (रुका हुआ) in hi
                    page.click("#live-pause-btn")
                    page.wait_for_selector("#pause-recap-card:not(.hidden)", timeout=10000)
                    self.assertIn("(Paused)", page.locator("#session-select option:checked").inner_text())
                    page.select_option("#ui-language-select", "hi")
                    self.assertIn("(रुका हुआ)", page.locator("#session-select option:checked").inner_text())
                    page.select_option("#ui-language-select", "en")
                    page.click("#live-resume-btn")
                    page.wait_for_function(
                        "() => document.getElementById('pause-recap-card')?.classList.contains('hidden')",
                        timeout=10000,
                    )
                    page.evaluate("() => { /* ensure settled */ }")

                    # Spatial budgets across viewports (1280x800, 375x812) x scales (normal, xlarge A++) x languages (en, hi)
                    for vp_name, vp, max_chrome_h in (
                        ("1280x800", {"width": 1280, "height": 800}, 112.0),
                        ("375x812", {"width": 375, "height": 812}, 165.0),
                    ):
                        page.set_viewport_size(vp)
                        for ui_lang in ("en", "hi"):
                            page.select_option("#ui-language-select", ui_lang)
                            for scale_btn, scale_name, expected_body_px in (
                                ("#text-scale-normal", "normal", 18.0),
                                ("#text-scale-xlarge", "xlarge", 24.0),
                            ):
                                page.click(scale_btn)
                                body_px = page.evaluate(
                                    "() => parseFloat(getComputedStyle(document.body).fontSize)"
                                )
                                self.assertAlmostEqual(body_px, expected_body_px, places=1)

                                for tab in ("interview", "book", "memory", "settings"):
                                    page.click(f'.tab-btn[data-tab="{tab}"]')
                                    page.wait_for_selector(f"#view-{tab}.active", timeout=10000)
                                    page.wait_for_timeout(120)

                                    # Capture clean after_* screenshots in en normal mode
                                    if ui_lang == "en" and scale_name == "normal":
                                        page.screenshot(
                                            path=str(_SCRATCH_DIR / f"after_{tab}_{vp_name}.png"),
                                            full_page=False,
                                        )

                                    geom = page.evaluate(
                                        """(ctx) => {
                                            const header = document.querySelector('header.topbar')?.getBoundingClientRect();
                                            const nav = document.querySelector('nav.tab-nav')?.getBoundingClientRect();
                                            const chromeH = (header ? header.height : 0) + (nav ? nav.height : 0);
                                            const tabBtns = Array.from(document.querySelectorAll('.tab-nav .tab-btn'));
                                            const wrappedTabs = tabBtns.filter(b => {
                                                const cs = getComputedStyle(b);
                                                const lh = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.3;
                                                return b.getBoundingClientRect().height > Math.max(54, lh * 2.1);
                                            }).map(b => b.textContent.trim());

                                            const smallTargets = [];
                                            for (const el of document.querySelectorAll('button, select, input:not([type="checkbox"]), textarea, summary, .resume-chip, .suggestion-chip')) {
                                                const r = el.getBoundingClientRect();
                                                if (r.width <= 0 || r.height <= 0) continue;
                                                if (r.height < 47.9) {
                                                    smallTargets.push({ tag: el.tagName, id: el.id || '', h: r.height });
                                                }
                                            }

                                            const feed = document.getElementById('transcript-feed');
                                            const feedTop = feed ? feed.getBoundingClientRect().top : null;
                                            const prose = document.getElementById('chapter-prose');
                                            let bookLinesAboveFold = 0;
                                            if (prose && prose.getBoundingClientRect().height > 0) {
                                                const proseCs = getComputedStyle(prose);
                                                const lh = parseFloat(proseCs.lineHeight) || 36;
                                                const visibleH = Math.max(0, Math.min(window.innerHeight, prose.getBoundingClientRect().bottom) - Math.max(0, prose.getBoundingClientRect().top));
                                                bookLinesAboveFold = visibleH / lh;
                                            }
                                            const foldBadges = Array.from(document.querySelectorAll('.badge, .suggestion-chip, .resume-chip')).filter(el => {
                                                const r = el.getBoundingClientRect();
                                                return r.width > 0 && r.height > 0 && r.top < window.innerHeight && r.bottom > 0;
                                            }).length;
                                            const memRowMaxBadges = Math.max(
                                                0,
                                                ...Array.from(document.querySelectorAll('#memory-items-list .memory-row')).map(row =>
                                                    Array.from(row.querySelectorAll('.badge')).filter(b => {
                                                        const r = b.getBoundingClientRect();
                                                        return r.width > 0 && r.height > 0 && !b.closest('.sr-only');
                                                    }).length
                                                )
                                            );
                                            return {
                                                scrollWidth: document.documentElement.scrollWidth,
                                                innerWidth: window.innerWidth,
                                                chromeHeaderHeight: header ? Math.round(header.height) : 0,
                                                tabNavHeight: nav ? Math.round(nav.height) : 0,
                                                chromeTotalHeight: Math.round(chromeH * 10) / 10,
                                                wrappedTabs,
                                                smallTargets,
                                                feedTop,
                                                bookLinesAboveFold,
                                                foldBadges,
                                                memRowMaxBadges,
                                            };
                                        }"""
                                    )
                                    if ui_lang == "en" and scale_name == "normal":
                                        metrics_capture[f"{tab}_{vp_name}"] = geom

                                    self.assertLessEqual(
                                        geom["chromeTotalHeight"],
                                        max_chrome_h,
                                        f"Chrome height exceeded {max_chrome_h}px at {vp_name} {ui_lang} {scale_name} {tab}: {geom}",
                                    )
                                    self.assertLessEqual(
                                        geom["scrollWidth"],
                                        geom["innerWidth"],
                                        f"Horizontal overflow at {vp_name} {ui_lang} {scale_name} {tab}: {geom}",
                                    )
                                    self.assertEqual(
                                        geom["smallTargets"],
                                        [],
                                        f"<48px touch targets at {vp_name} {ui_lang} {scale_name} {tab}: {geom['smallTargets']}",
                                    )
                                    if vp_name == "375x812":
                                        self.assertEqual(
                                            geom["wrappedTabs"],
                                            [],
                                            f"Tab wrapped mid-word at {vp_name} {ui_lang} {scale_name}: {geom['wrappedTabs']}",
                                        )
                                    if vp_name == "1280x800" and scale_name == "normal" and ui_lang == "en":
                                        if tab == "interview":
                                            self.assertIsNotNone(geom["feedTop"])
                                            self.assertLess(geom["feedTop"], 460.0)
                                        elif tab == "book":
                                            self.assertGreaterEqual(geom["bookLinesAboveFold"], 3.0)
                                        elif tab == "memory":
                                            self.assertLess(geom["foldBadges"], 30)
                                            self.assertLessEqual(geom["memRowMaxBadges"], 1)

                                    # Also verify 0px overflow with drawers open + Timeline subtab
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
                                    page.wait_for_timeout(80)
                                    ov_open = page.evaluate(
                                        "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
                                    )
                                    self.assertLessEqual(
                                        ov_open["scrollW"],
                                        ov_open["innerW"],
                                        f"Drawer open overflow at {vp_name} {ui_lang} {scale_name} {tab}: {ov_open}",
                                    )
                                    if tab == "book":
                                        page.click("#subtab-timeline-btn")
                                        page.wait_for_selector("#timeline-entries-list", timeout=10000)
                                        tl_ov = page.evaluate(
                                            "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
                                        )
                                        self.assertLessEqual(
                                            tl_ov["scrollW"],
                                            tl_ov["innerW"],
                                            f"Timeline overflow at {vp_name} {ui_lang} {scale_name}: {tl_ov}",
                                        )
                                        page.click("#subtab-chapters-btn")

                    (_SCRATCH_DIR / "clutter_metrics_after.json").write_text(
                        json.dumps(metrics_capture, indent=2, ensure_ascii=False),
                        encoding="utf-8",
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
