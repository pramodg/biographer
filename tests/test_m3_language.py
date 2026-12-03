"""Unit and transport-spy tests for M3-language (LanguageService & LLMProviderClient)."""

from __future__ import annotations

import base64
import http.client
import io
import json
import sqlite3
import unicodedata
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from app.config import AppConfig
from app.db.schema import DEVANAGARI_TOKENCHARS
from app.schemas.api import BiographerAppError
from app.services.language import LanguageService
from app.services.llm_providers import LLMProviderClient


@dataclass
class _FakeHttpResponse:
    status: int
    payload: bytes

    def read(self) -> bytes:
        return self.payload


class _SpyTransport:
    """In-memory spy strictly at the HttpTransport boundary for LLMProviderClient tests."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[urllib.request.Request, float]] = []

    @contextmanager
    def __call__(self, req: urllib.request.Request, timeout: float = 25.0):
        self.calls.append((req, timeout))
        if not self._responses:
            raise AssertionError("Unexpected extra HTTP transport call.")
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        yield nxt


def _json_response(data: dict[str, Any], status: int = 200) -> _FakeHttpResponse:
    return _FakeHttpResponse(status=status, payload=json.dumps(data).encode("utf-8"))


def _http_error(url: str, code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg="Upstream Error",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class TestLanguageService(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = LanguageService()

    def test_normalize_nfc_canonicalizes_decomposed_devanagari(self) -> None:
        raw_mixed = "Cafe\u0301 \u0958िस्मत और कहानियाँ 🙏"
        nfc = self.svc.normalize_nfc(raw_mixed)
        self.assertEqual(nfc, unicodedata.normalize("NFC", raw_mixed))
        self.assertIn("Café", nfc)
        self.assertEqual(
            self.svc.normalize_nfc("\u0958"),
            self.svc.normalize_nfc("क\u093c"),
        )

    def test_detect_script_mode_handles_hinglish_hindi_mixed_and_empty(self) -> None:
        self.assertEqual(
            self.svc.detect_script_mode(
                "Bachpan mein Lucknow mein Nani ke ghar aam khate the",
                requested="auto",
            ),
            "hinglish",
        )
        self.assertEqual(
            self.svc.detect_script_mode(
                "हाँ, मुझे अपनी नानी की बहुत याद आती है",
                requested="auto",
            ),
            "hindi",
        )
        mixed_turn = "मेरी Nani लखनऊ में रहती थीं aur unka aangan bahut bada tha"
        for req_mode in ("auto", "hinglish", "hindi"):
            self.assertEqual(
                self.svc.detect_script_mode(mixed_turn, requested=req_mode),  # type: ignore[arg-type]
                "mixed",
            )
        # Guardrail 1: empty / audio-only text honors requested="hindi" vs "hinglish"|"auto"
        self.assertEqual(self.svc.detect_script_mode("", requested="hindi"), "hindi")
        self.assertEqual(self.svc.detect_script_mode("   ", requested="hinglish"), "hinglish")
        self.assertEqual(self.svc.detect_script_mode("", requested="auto"), "hinglish")
        # Explicit single-script honor
        self.assertEqual(
            self.svc.detect_script_mode("Yes, 1998 in Delhi", requested="hindi"),
            "hindi",
        )

    def test_classify_affect_across_hinglish_and_devanagari(self) -> None:
        self.assertEqual(
            self.svc.classify_affect("Nani guzar gayi, hospital mein bahut dard tha"),
            "grief_loss",
        )
        self.assertEqual(
            self.svc.classify_affect("नानी के गुज़र जाने पर अस्पताल में बहुत दर्द और दुख था"),
            "grief_loss",
        )
        self.assertEqual(
            self.svc.classify_affect("Unke jaane ke baad hum sab bahut roye"),
            "grief_loss",
        )
        self.assertEqual(
            self.svc.classify_affect("Is baare mein baat nahi karni"),
            "hesitant_skip",
        )
        self.assertEqual(
            self.svc.classify_affect("छोड़ो, मुझे इस विषय पर बात नहीं करनी"),
            "hesitant_skip",
        )
        self.assertEqual(
            self.svc.classify_affect("Nani ke hospital ke baare mein skip karo, nahi batana"),
            "hesitant_skip",
        )
        self.assertEqual(
            self.svc.classify_affect("1992 mein naukri chhut gayi thi, bahut sangharsh aur mushkil tha"),
            "struggle_conflict",
        )
        self.assertEqual(
            self.svc.classify_affect("उन दिनों बहुत संघर्ष, कर्ज़ और परेशानी थी"),
            "struggle_conflict",
        )
        self.assertEqual(
            self.svc.classify_affect("Pehli naukri aur graduation par maa papa ko bahut garv hua"),
            "pride_milestone",
        )
        self.assertEqual(
            self.svc.classify_affect("पहली नौकरी मिलने पर परिवार को बहुत गर्व और सफलता मिली"),
            "pride_milestone",
        )
        self.assertEqual(
            self.svc.classify_affect("Bachpan mein Lucknow mein Nani ke ghar aam khate the"),
            "nostalgia_warm",
        )
        self.assertEqual(
            self.svc.classify_affect("हाँ, मुझे अपनी नानी की बहुत याद आती है"),
            "nostalgia_warm",
        )
        self.assertEqual(
            self.svc.classify_affect("Yes, 1998 in Delhi"),
            "neutral_detail",
        )

    def test_classify_affect_avoids_substring_false_positives(self) -> None:
        # "mar" inside "marriage"/"market"/"march" must NOT trigger grief_loss
        self.assertNotEqual(
            self.svc.classify_affect("March mein Didi ki shadi aur market mein bahut khushi thi"),
            "grief_loss",
        )
        # "ro" inside "roti"/"rose" and "रो" inside "रोटी" must NOT trigger grief_loss
        self.assertNotEqual(
            self.svc.classify_affect("Subah garam roti aur rose garden ki khushbu aati thi"),
            "grief_loss",
        )
        self.assertNotEqual(
            self.svc.classify_affect("सुबह घर में गरम रोटी और चाय बनती थी"),
            "grief_loss",
        )
        # Phrase-level substring boundary regressions (MUST_FIX #1)
        self.assertEqual(
            self.svc.classify_affect("Dekho Didi, Diwali par bahut khushi hui"),
            "nostalgia_warm",
        )
        self.assertEqual(
            self.svc.classify_affect("Diwali mein dekho diya jalaya aur mithai baanti"),
            "nostalgia_warm",
        )
        self.assertEqual(
            self.svc.classify_affect("देखो दीदी, आज दिवाली पर बहुत खुशी हुई"),
            "nostalgia_warm",
        )
        self.assertEqual(
            self.svc.classify_affect("Amar gaya tha market se mithai lene"),
            "nostalgia_warm",
        )
        # Ensure real skip/grief multi-word phrases still work with apostrophes/full forms
        self.assertEqual(
            self.svc.classify_affect("Don't want to talk about this right now"),
            "hesitant_skip",
        )
        self.assertEqual(
            self.svc.classify_affect("Unke guzar jaane ke baad sab chup the"),
            "grief_loss",
        )

    def test_build_search_aliases_cross_script_and_fts5_integrity(self) -> None:
        # Equivalent entities across scripts yield identical canonical alias string
        self.assertEqual(
            self.svc.build_search_aliases("Nani"),
            self.svc.build_search_aliases("नानी"),
        )
        self.assertIn("nani", self.svc.build_search_aliases("नानी"))
        self.assertIn("नानी", self.svc.build_search_aliases("Nani"))
        self.assertNotIn("नान", self.svc.build_search_aliases("नानी").split())

        self.assertEqual(
            self.svc.build_search_aliases("Lucknow"),
            self.svc.build_search_aliases("लखनऊ"),
        )
        self.assertIn("lucknow", self.svc.build_search_aliases("लखनऊ"))
        self.assertIn("लखनऊ", self.svc.build_search_aliases("Lucknow"))

        for deva, roman in (
            ("कहानियाँ", "kahaniyan"),
            ("आम", "aam"),
            ("दादा", "dada"),
            ("बचपन", "bachpan"),
            ("स्कूल", "school"),
            ("शादी", "shadi"),
        ):
            aliases_from_deva = self.svc.build_search_aliases(deva).split()
            aliases_from_roman = self.svc.build_search_aliases(roman).split()
            self.assertIn(roman, aliases_from_deva)
            self.assertIn(deva, aliases_from_roman)

        # Unseen Devanagari transliteration fallback
        unseen_aliases = self.svc.build_search_aliases("गुलाब और सूरज की मिठास").split()
        self.assertIn("gulab", unseen_aliases)
        self.assertIn("suraj", unseen_aliases)
        self.assertIn("mithas", unseen_aliases)

        # Verify real SQLite FTS5 indexing with DEVANAGARI_TOKENCHARS
        conn = sqlite3.connect(":memory:")
        conn.execute(
            f"""
            CREATE VIRTUAL TABLE story_fts USING fts5(
                entry_id UNINDEXED,
                title,
                narrative_text,
                search_aliases,
                tokenize="unicode61 tokenchars '{DEVANAGARI_TOKENCHARS}'"
            )
            """
        )
        text = "हाँ, मुझे अपनी नानी की बहुत याद आती है। लखनऊ में आम।"
        conn.execute(
            "INSERT INTO story_fts(entry_id, title, narrative_text, search_aliases) VALUES (?, ?, ?, ?)",
            ("e1", "नानी", text, self.svc.build_search_aliases(text)),
        )
        # Whole Devanagari token matches; shattered partial stem "नान" returns 0 hits
        self.assertEqual(
            len(conn.execute("SELECT entry_id FROM story_fts WHERE story_fts MATCH '\"नानी\"'").fetchall()),
            1,
        )
        self.assertEqual(
            len(conn.execute("SELECT entry_id FROM story_fts WHERE story_fts MATCH '\"नान\"'").fetchall()),
            0,
        )
        # Cross-script query matches via search_aliases
        self.assertEqual(
            len(conn.execute("SELECT entry_id FROM story_fts WHERE story_fts MATCH '\"nani\"'").fetchall()),
            1,
        )
        self.assertEqual(
            len(conn.execute("SELECT entry_id FROM story_fts WHERE story_fts MATCH '\"lucknow\"'").fetchall()),
            1,
        )
        # Devanagari danda '।' attached to 'आम।' must still emit 'aam' alias
        self.assertEqual(
            len(conn.execute("SELECT entry_id FROM story_fts WHERE story_fts MATCH '\"aam\"'").fetchall()),
            1,
        )
        conn.close()

    def test_build_tts_hints_respects_script_and_grief_pacing(self) -> None:
        grief_hints = self.svc.build_tts_hints(
            "नानी गुज़र गईं", script_mode="hindi", affect_tag="grief_loss"
        )
        neutral_hints = self.svc.build_tts_hints(
            "Yes, 1998 in Delhi", script_mode="hinglish", affect_tag="neutral_detail"
        )
        mixed_hints = self.svc.build_tts_hints(
            "मेरी Nani लखनऊ में रहती थीं", script_mode="mixed", affect_tag="nostalgia_warm"
        )
        self.assertEqual(grief_hints["lang"], "hi-IN")
        self.assertEqual(neutral_hints["lang"], "en-IN")
        self.assertEqual(mixed_hints["lang"], "hi-IN")
        self.assertEqual(grief_hints["tone"], "grief_loss")
        self.assertLess(grief_hints["rate"], neutral_hints["rate"])
        self.assertLess(grief_hints["pitch"], neutral_hints["pitch"])

        en_hints = self.svc.build_tts_hints(
            "My grandmother lived in Lucknow.",
            script_mode="english",
            affect_tag="nostalgia_warm",
        )
        self.assertEqual(en_hints["lang"], "en-US")
        deva_override_hints = self.svc.build_tts_hints(
            "मेरी Nani",
            script_mode="english",
            affect_tag="nostalgia_warm",
        )
        self.assertEqual(deva_override_hints["lang"], "hi-IN")

    def test_resolve_adaptive_language_homographs_and_script_boundaries(self) -> None:
        # Empty text honors requested mode ("auto" -> "hinglish")
        self.assertEqual(self.svc.resolve_adaptive_language("", requested="english"), "english")
        self.assertEqual(self.svc.resolve_adaptive_language("   ", requested="hindi"), "hindi")
        self.assertEqual(self.svc.resolve_adaptive_language("", requested="hinglish"), "hinglish")
        self.assertEqual(self.svc.resolve_adaptive_language("", requested="auto"), "hinglish")
        self.assertEqual(self.svc.detect_script_mode("", requested="english"), "english")

        # English sentence with homographs ("main", "the", "of", "our") + shared cultural nouns ("Lucknow")
        self.assertEqual(
            self.svc.resolve_adaptive_language(
                "The main gate of our Lucknow home where my grandmother lived",
                requested="hinglish",
            ),
            "english",
        )
        self.assertEqual(
            self.svc.resolve_adaptive_language(
                "My grandmother Nani lived near the main market in Delhi",
                requested="hinglish",
            ),
            "english",
        )

        # Contextual "main" with Hindi syntax markers resolves to Hinglish even if requested="english"
        self.assertEqual(
            self.svc.resolve_adaptive_language(
                "Main Lucknow mein rehta tha aur ghar par chai peeta tha",
                requested="english",
            ),
            "hinglish",
        )

        # Common Hinglish markers ("baare", "tarah", "saal", "waqt", "samay", "daur", "ghar")
        self.assertEqual(
            self.svc.resolve_adaptive_language(
                "Is baare mein baat nahi karni",
                requested="hinglish",
            ),
            "hinglish",
        )
        self.assertEqual(
            self.svc.resolve_adaptive_language(
                "Is saal waqt aur samay ki tarah wo daur ghar mein guzar gaya",
                requested="english",
            ),
            "hinglish",
        )

        # Short ambiguous input falls back safely to requested mode
        self.assertEqual(
            self.svc.resolve_adaptive_language("Yes, 1998 in Delhi", requested="hinglish"),
            "hinglish",
        )
        self.assertEqual(
            self.svc.resolve_adaptive_language("Yes, 1998 in Delhi", requested="hindi"),
            "hindi",
        )
        self.assertEqual(
            self.svc.resolve_adaptive_language("Yes, 1998 in Delhi", requested="english"),
            "english",
        )
        self.assertEqual(
            self.svc.detect_script_mode("Yes, 1998 in Delhi", requested="hindi"),
            "hindi",
        )

        # Devanagari and mixed script override Latin requested modes
        self.assertEqual(
            self.svc.resolve_adaptive_language(
                "हाँ, मुझे अपनी नानी की बहुत याद आती है",
                requested="english",
            ),
            "hindi",
        )
        self.assertEqual(
            self.svc.resolve_adaptive_language(
                "मेरी Nani लखनऊ में रहती थीं aur unka aangan bahut bada tha",
                requested="english",
            ),
            "mixed",
        )

    def test_classify_affect_english_tokens_and_neutral_preservation(self) -> None:
        self.assertEqual(
            self.svc.classify_affect("We are still mourning our bereaved grandmother"),
            "grief_loss",
        )
        self.assertEqual(
            self.svc.classify_affect("We struggled through difficult hardships in those years"),
            "struggle_conflict",
        )
        self.assertEqual(
            self.svc.classify_affect("My parents felt so proud at my graduation milestone"),
            "pride_milestone",
        )
        self.assertEqual(
            self.svc.classify_affect("I miss my grandmother and those warm childhood summers"),
            "nostalgia_warm",
        )
        self.assertEqual(
            self.svc.classify_affect("I prefer not to say, let us move on"),
            "hesitant_skip",
        )
        self.assertEqual(
            self.svc.classify_affect("Yes, 1998 in Delhi"),
            "neutral_detail",
        )


class TestLLMProviderClient(unittest.TestCase):
    def setUp(self) -> None:
        self.config = AppConfig()

    def test_gemini_generate_reply_uses_header_auth_and_inline_audio(self) -> None:
        api_key = "AIzaSySecretTestKeyForGemini123456"
        audio = b"\x1a\x45\xdf\xa3fake-webm-audio"
        spy = _SpyTransport(
            [
                _json_response(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": "```json\nAapki Nani ke baare mein sunkar dil bhar aaya.\n```"
                                        }
                                    ]
                                }
                            }
                        ],
                        "usageMetadata": {"totalTokenCount": 42},
                    }
                )
            ]
        )
        client = LLMProviderClient(config=self.config, transport=spy)
        res = client.generate_reply(
            provider="gemini",
            api_key=api_key,
            model=None,
            system_prompt="Warm aap register biographer.",
            messages=[{"role": "user", "content": "Nani ki kahani"}],
            audio_bytes=audio,
            audio_mime="audio/webm;codecs=opus",
        )
        self.assertEqual(res.provider, "gemini")
        self.assertEqual(res.model, "gemini-2.5-flash")
        self.assertEqual(res.text, "Aapki Nani ke baare mein sunkar dil bhar aaya.")
        self.assertEqual(res.raw_usage["totalTokenCount"], 42)

        self.assertEqual(len(spy.calls), 1)
        req, timeout = spy.calls[0]
        self.assertEqual(timeout, self.config.provider_timeout_seconds)
        self.assertEqual(
            req.full_url,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        )
        self.assertNotIn("?key=", req.full_url)
        self.assertNotIn(api_key, req.full_url)
        self.assertEqual(req.get_header("X-goog-api-key"), api_key)

        sent = json.loads((req.data or b"").decode("utf-8"))
        self.assertEqual(sent["systemInstruction"]["parts"][0]["text"], "Warm aap register biographer.")
        parts = sent["contents"][0]["parts"]
        self.assertEqual(parts[0]["text"], "Nani ki kahani")
        self.assertEqual(parts[1]["inlineData"]["mimeType"], "audio/webm")
        self.assertEqual(base64.b64decode(parts[1]["inlineData"]["data"]), audio)

    def test_gemini_transcribe_audio(self) -> None:
        api_key = "AIzaSyGeminiTranscribeKey987654"
        audio = b"OggS\x00\x02sample-ogg"
        spy = _SpyTransport(
            [_json_response({"candidates": [{"content": {"parts": [{"text": "नमस्ते नानी"}]}}]})]
        )
        client = LLMProviderClient(config=self.config, transport=spy)
        res = client.transcribe_audio(
            provider="gemini",
            api_key=api_key,
            model="gemini-2.5-flash",
            audio_bytes=audio,
            audio_mime="audio/ogg;codecs=opus",
            language_hint="hi-IN",
        )
        self.assertEqual(res.text, "नमस्ते नानी")
        self.assertEqual(res.provider, "gemini")
        self.assertEqual(spy.calls[0][0].get_header("X-goog-api-key"), api_key)
        self.assertNotIn("?key=", spy.calls[0][0].full_url)

    def test_openai_chat_and_multipart_audio_transcription(self) -> None:
        api_key = "sk-proj-OpenAITestSecretKey123456"
        audio = b"\x1a\x45\xdf\xa3\x01\x02\x03webm"
        spy = _SpyTransport(
            [
                _json_response({"text": "Bachpan mein aam khate the", "language": "hi"}),
                _json_response(
                    {
                        "choices": [{"message": {"content": "Wah, Lucknow ke aam bahut yaadgar honge!"}}],
                        "usage": {"total_tokens": 30},
                    }
                ),
            ]
        )
        client = LLMProviderClient(config=self.config, transport=spy)

        # Direct transcribe_audio call
        tx_only_spy = _SpyTransport(
            [
                _json_response({"text": "Nani ka ghar", "language": "hi"}),
                _json_response({"text": "Lucknow ke aam", "language": "hi"}),
            ]
        )
        tx_client = LLMProviderClient(config=self.config, transport=tx_only_spy)
        tx = tx_client.transcribe_audio(
            provider="openai",
            api_key=api_key,
            model="gpt-4o-mini",
            audio_bytes=audio,
            audio_mime="audio/webm;codecs=opus",
            language_hint="hi-IN",
        )
        self.assertEqual(tx.text, "Nani ka ghar")
        self.assertEqual(tx.model, "whisper-1")
        tx2 = tx_client.transcribe_audio(
            provider="openai",
            api_key=api_key,
            model="gpt-4o-transcribe",
            audio_bytes=audio,
            audio_mime="audio/webm",
        )
        self.assertEqual(tx2.model, "gpt-4o-transcribe")
        tx_req, _ = tx_only_spy.calls[0]
        self.assertEqual(tx_req.full_url, "https://api.openai.com/v1/audio/transcriptions")
        self.assertEqual(tx_req.get_header("Authorization"), f"Bearer {api_key}")
        ct = tx_req.get_header("Content-type") or ""
        self.assertTrue(ct.startswith("multipart/form-data; boundary="))
        body = tx_req.data or b""
        self.assertIn(b'name="file"; filename="audio.webm"\r\nContent-Type: audio/webm\r\n\r\n' + audio + b"\r\n", body)
        self.assertIn(b'name="model"\r\n\r\nwhisper-1\r\n', body)
        self.assertIn(b'name="language"\r\n\r\nhi\r\n', body)

        # generate_reply with audio_bytes chains transcription -> chat/completions
        reply = client.generate_reply(
            provider="openai",
            api_key=api_key,
            model=None,
            system_prompt="Warm biographer",
            messages=[{"role": "user", "content": ""}],
            audio_bytes=audio,
            audio_mime="audio/webm",
        )
        self.assertEqual(reply.transcript_text, "Bachpan mein aam khate the")
        self.assertEqual(reply.text, "Wah, Lucknow ke aam bahut yaadgar honge!")
        self.assertEqual(len(spy.calls), 2)
        self.assertEqual(spy.calls[1][0].full_url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(spy.calls[1][0].get_header("Authorization"), f"Bearer {api_key}")

    def test_anthropic_messages_headers_and_role_normalization(self) -> None:
        api_key = "sk-ant-api03-SecretTestKey987654"
        spy = _SpyTransport(
            [
                _json_response(
                    {
                        "content": [{"type": "text", "text": "Aapne bahut sundar yaad batayi."}],
                        "usage": {"input_tokens": 12, "output_tokens": 9},
                    }
                )
            ]
        )
        client = LLMProviderClient(config=self.config, transport=spy)
        res = client.generate_reply(
            provider="anthropic",
            api_key=api_key,
            model=None,
            system_prompt="Respectful aap register",
            messages=[
                {"role": "user", "content": "Hello"},
                {"role": "user", "content": "Lucknow ke baare mein"},
            ],
        )
        self.assertEqual(res.provider, "anthropic")
        self.assertEqual(res.text, "Aapne bahut sundar yaad batayi.")
        req, _ = spy.calls[0]
        self.assertEqual(req.full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(req.get_header("X-api-key"), api_key)
        self.assertEqual(req.get_header("Anthropic-version"), "2023-06-01")
        body = json.loads((req.data or b"").decode("utf-8"))
        self.assertEqual(body["system"], "Respectful aap register")
        self.assertEqual(len(body["messages"]), 1)
        self.assertEqual(body["messages"][0]["content"], "Hello\n\nLucknow ke baare mein")

    def test_ssrf_and_preflight_guards_reject_before_transport(self) -> None:
        spy = _SpyTransport([])
        client = LLMProviderClient(config=self.config, transport=spy)

        # Non-allowlisted base_url -> 422 before transport
        with self.assertRaises(BiographerAppError) as ctx:
            client.generate_reply(
                provider="openai",
                api_key="sk-test-secret-123456",
                model=None,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
                base_url="https://evil.example.com",
            )
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(len(spy.calls), 0)

        # HTTP scheme instead of HTTPS -> 422
        with self.assertRaises(BiographerAppError) as ctx2:
            client.generate_reply(
                provider="gemini",
                api_key="AIzaSySecret123456",
                model=None,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
                base_url="http://generativelanguage.googleapis.com",
            )
        self.assertEqual(ctx2.exception.status_code, 422)
        self.assertEqual(len(spy.calls), 0)

        # Model query injection (?key=...) -> 422 before transport
        with self.assertRaises(BiographerAppError) as ctx3:
            client.generate_reply(
                provider="gemini",
                api_key="AIzaSySecret123456",
                model="gemini-2.5-flash?key=AIzaSySecret123456",
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
            )
        self.assertEqual(ctx3.exception.status_code, 422)
        self.assertNotIn("AIzaSySecret123456", ctx3.exception.message)
        self.assertEqual(len(spy.calls), 0)

        # Empty API key -> 401 before transport
        with self.assertRaises(BiographerAppError) as ctx4:
            client.generate_reply(
                provider="openai",
                api_key="   ",
                model=None,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
            )
        self.assertEqual(ctx4.exception.status_code, 401)
        self.assertEqual(len(spy.calls), 0)

        # provider="local" -> 422, Anthropic transcribe_audio -> 422
        with self.assertRaises(BiographerAppError) as ctx5:
            client.generate_reply(
                provider="local",
                api_key="any",
                model=None,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
            )
        self.assertEqual(ctx5.exception.status_code, 422)

        with self.assertRaises(BiographerAppError) as ctx6:
            client.transcribe_audio(
                provider="anthropic",
                api_key="sk-ant-api03-123456",
                model=None,
                audio_bytes=b"OggS1234",
                audio_mime="audio/ogg",
            )
        self.assertEqual(ctx6.exception.status_code, 422)

        # Non-443 port on allowlisted host -> 422 before transport
        with self.assertRaises(BiographerAppError) as ctx7:
            client.generate_reply(
                provider="openai",
                api_key="sk-test-secret-123456",
                model=None,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
                base_url="https://api.openai.com:8443",
            )
        self.assertEqual(ctx7.exception.status_code, 422)

        # CRLF header injection & invalid/disallowed audio_mime -> 422 before transport (MUST_FIX #3)
        for bad_mime in (
            "audio/ogg\r\nX-Injected: pwned",
            "audio/webm;codecs=opus\r\nEvil: 1",
            "audio/webm\x00",
            "text/html",
            "",
        ):
            with self.assertRaises(BiographerAppError) as ctx_mime_oa:
                client.transcribe_audio(
                    provider="openai",
                    api_key="sk-test-secret-123456",
                    model=None,
                    audio_bytes=b"OggS1234",
                    audio_mime=bad_mime,
                )
            self.assertEqual(ctx_mime_oa.exception.status_code, 422)
            self.assertEqual(ctx_mime_oa.exception.code, "INVALID_AUDIO_MIME")

            with self.assertRaises(BiographerAppError) as ctx_mime_gem:
                client.generate_reply(
                    provider="gemini",
                    api_key="AIzaSySecret123456",
                    model=None,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                    audio_bytes=b"OggS1234",
                    audio_mime=bad_mime,
                )
            self.assertEqual(ctx_mime_gem.exception.status_code, 422)
            self.assertEqual(ctx_mime_gem.exception.code, "INVALID_AUDIO_MIME")
        self.assertEqual(len(spy.calls), 0)

    def test_upstream_errors_scrub_secrets_and_map_401_and_502(self) -> None:
        secret = "AIzaSyUltraSecretLeakedValue999"
        # 401 HTTPError with secret echoed in URL/body -> 401 LLM_AUTH_ERROR, secret scrubbed
        spy_401 = _SpyTransport(
            [
                _http_error(
                    f"https://generativelanguage.googleapis.com/v1beta?key={secret}",
                    401,
                    f'{{"error": "Invalid key {secret}"}}',
                )
            ]
        )
        client = LLMProviderClient(config=self.config, transport=spy_401)
        with self.assertRaises(BiographerAppError) as ctx_401:
            client.generate_reply(
                provider="gemini",
                api_key=secret,
                model=None,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
            )
        self.assertEqual(ctx_401.exception.status_code, 401)
        self.assertEqual(ctx_401.exception.code, "LLM_AUTH_ERROR")
        self.assertNotIn(secret, ctx_401.exception.message)
        self.assertNotIn(secret, str(ctx_401.exception.details))

        # Gemini 400 API_KEY_INVALID -> mapped cleanly to 401 LLM_AUTH_ERROR
        spy_g400 = _SpyTransport(
            [
                _http_error(
                    "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
                    400,
                    f'{{"error": {{"status": "INVALID_ARGUMENT", "message": "API key not valid: {secret}"}}}}',
                )
            ]
        )
        client_g400 = LLMProviderClient(config=self.config, transport=spy_g400)
        with self.assertRaises(BiographerAppError) as ctx_g400:
            client_g400.generate_reply(
                provider="gemini",
                api_key=secret,
                model=None,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
            )
        self.assertEqual(ctx_g400.exception.status_code, 401)
        self.assertNotIn(secret, ctx_g400.exception.message)

        # Network URLError + RemoteDisconnected + malformed JSON + missing keys + empty fenced content -> 502
        openai_secret = "sk-proj-OpenAISecretLeakTest888"
        spy_502 = _SpyTransport(
            [
                urllib.error.URLError(f"Connection failed for Bearer {openai_secret}"),
                http.client.RemoteDisconnected(f"Dropped {openai_secret}"),
                _FakeHttpResponse(status=200, payload=b"not-json{"),
                _json_response({"choices": []}),
                _json_response({"choices": [{"message": {"content": "```json\n\n```"}}]}),
                _json_response({"choices": [{"message": {"content": "```json```"}}]}),
            ]
        )
        client_502 = LLMProviderClient(config=self.config, transport=spy_502)
        for _ in range(6):
            with self.assertRaises(BiographerAppError) as ctx_502:
                client_502.generate_reply(
                    provider="openai",
                    api_key=openai_secret,
                    model=None,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                )
            self.assertEqual(ctx_502.exception.status_code, 502)
            self.assertEqual(ctx_502.exception.code, "LLM_UPSTREAM_ERROR")
            self.assertNotIn(openai_secret, ctx_502.exception.message)
            self.assertNotIn(openai_secret, str(ctx_502.exception.details))

    def test_versioned_base_url_normalization_and_host_path_guards(self) -> None:
        spy = _SpyTransport(
            [
                _json_response({"candidates": [{"content": {"parts": [{"text": "Namaste"}]}}]}),
                _json_response({"choices": [{"message": {"content": "Ji bilkul"}}]}),
                _json_response({"text": "Haan ji"}),
                _json_response({"content": [{"type": "text", "text": "Bahut achha"}]}),
            ]
        )
        client = LLMProviderClient(config=self.config, transport=spy)

        g_res = client.generate_reply(
            provider="gemini",
            api_key="AIzaSyVersionedBaseKey123",
            model=None,
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
            base_url="https://generativelanguage.googleapis.com/v1beta/",
        )
        self.assertEqual(g_res.text, "Namaste")
        self.assertEqual(
            spy.calls[0][0].full_url,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        )

        o_res = client.generate_reply(
            provider="openai",
            api_key="sk-VersionedBaseKey123",
            model=None,
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
            base_url="https://api.openai.com/v1",
        )
        self.assertEqual(o_res.text, "Ji bilkul")
        self.assertEqual(spy.calls[1][0].full_url, "https://api.openai.com/v1/chat/completions")

        tx_res = client.transcribe_audio(
            provider="openai",
            api_key="sk-VersionedBaseKey123",
            model=None,
            audio_bytes=b"OggS1234",
            audio_mime="audio/ogg",
            base_url="https://api.openai.com/v1/",
        )
        self.assertEqual(tx_res.text, "Haan ji")
        self.assertEqual(spy.calls[2][0].full_url, "https://api.openai.com/v1/audio/transcriptions")

        a_res = client.generate_reply(
            provider="anthropic",
            api_key="sk-ant-VersionedBaseKey123",
            model=None,
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
            base_url="https://api.anthropic.com/v1/",
        )
        self.assertEqual(a_res.text, "Bahut achha")
        self.assertEqual(spy.calls[3][0].full_url, "https://api.anthropic.com/v1/messages")

        # Provider-host mismatch & unexpected arbitrary paths -> 422 before transport
        bad_spy = _SpyTransport([])
        guarded = LLMProviderClient(config=self.config, transport=bad_spy)
        bad_cases = [
            ("gemini", "AIzaSyMismatch123", "https://api.openai.com"),
            ("openai", "sk-Mismatch123", "https://api.anthropic.com/v1"),
            ("anthropic", "sk-ant-Mismatch123", "https://generativelanguage.googleapis.com/v1beta"),
            ("gemini", "AIzaSyBadPath123", "https://generativelanguage.googleapis.com/v1"),
            ("openai", "sk-BadPath123", "https://api.openai.com/v1/proxy"),
            ("anthropic", "sk-ant-BadPath123", "https://api.anthropic.com/admin"),
        ]
        for prov, key, bad_url in bad_cases:
            with self.assertRaises(BiographerAppError) as ctx:
                guarded.generate_reply(
                    provider=prov,  # type: ignore[arg-type]
                    api_key=key,
                    model=None,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                    base_url=bad_url,
                )
            self.assertEqual(ctx.exception.status_code, 422)
            self.assertEqual(ctx.exception.code, "INVALID_PROVIDER_URL")
            self.assertNotIn(key, ctx.exception.message)
        self.assertEqual(len(bad_spy.calls), 0)

    def test_crlf_and_control_char_api_keys_rejected_without_secret_leak(self) -> None:
        spy = _SpyTransport([])
        client = LLMProviderClient(config=self.config, transport=spy)
        bad_keys = [
            "sk-secret-alpha\r\nX-Injected: pwned",
            "AIzaSySecretBeta\n",
            "sk-ant-SecretGamma\x00tail",
            "sk-secret-delta with space",
            "sk-secret-epsilon-🔥",
        ]
        for bad_key in bad_keys:
            for prov in ("gemini", "openai", "anthropic"):
                with self.assertRaises(BiographerAppError) as ctx:
                    client.generate_reply(
                        provider=prov,  # type: ignore[arg-type]
                        api_key=bad_key,
                        model=None,
                        system_prompt="sys",
                        messages=[{"role": "user", "content": "hi"}],
                    )
                self.assertEqual(ctx.exception.status_code, 401)
                self.assertEqual(ctx.exception.code, "LLM_AUTH_ERROR")
                self.assertNotIn(bad_key, ctx.exception.message)
                self.assertNotIn("X-Injected", ctx.exception.message)
                self.assertNotIn("pwned", ctx.exception.message)
                self.assertNotIn(bad_key, str(ctx.exception.details))

            with self.assertRaises(BiographerAppError) as ctx_tx:
                client.transcribe_audio(
                    provider="openai",
                    api_key=bad_key,
                    model=None,
                    audio_bytes=b"OggS1234",
                    audio_mime="audio/ogg",
                )
            self.assertEqual(ctx_tx.exception.status_code, 401)
            self.assertEqual(ctx_tx.exception.code, "LLM_AUTH_ERROR")
            self.assertNotIn(bad_key, ctx_tx.exception.message)
        self.assertEqual(len(spy.calls), 0)


if __name__ == "__main__":
    unittest.main()
