"""Real SQLite + MemoryService + BiographerEngine tests for M1-intro-progression (zero service mocks)."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
import urllib.request
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.db.store import SqliteStore
from app.schemas.api import (
    MemoryItemCreate,
    MemoryItemUpdate,
    ProfileCreate,
    SessionCreate,
    SettingsUpdate,
    TurnCreate,
)
from app.services.audio import AudioService
from app.services.biographer import BiographerEngine
from app.services.language import LanguageService
from app.services.llm_providers import LLMProviderClient
from app.services.memory import MemoryService

_CELEBRATORY_WORDS_RE = re.compile(
    r"(!|\bwah\b|\bwaah\b|\bbadhai\b|\bmubarak\b|\bkhushi\b|\bshabash\b|"
    r"\bamazing\b|\bwonderful\b|\bgreat\b|\bexcited\b|\bmaza\b|"
    r"वाह|बधाई|मुबारक|खुशी|शानदार|प्रसन्न)",
    re.IGNORECASE,
)

_INFORMAL_REGISTER_RE = re.compile(
    r"(\btum\b|\btu\b|\btumhara\b|\btumhari\b|\btumhe\b|\btera\b|\bteri\b|\btere\b|"
    r"(?<!\S)तुम(?!\S)|(?<!\S)तू(?!\S)|(?<!\S)तुम्हारा(?!\S)|(?<!\S)तुम्हारी(?!\S)|"
    r"(?<!\S)तुम्हें(?!\S)|(?<!\S)तेरा(?!\S)|(?<!\S)तेरी(?!\S))",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class _FakeHttpResponse:
    status: int
    payload: bytes

    def read(self) -> bytes:
        return self.payload


class _HttpBoundarySpy:
    """Spy strictly at the outbound HttpTransport boundary for Cloud prompt inspection."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.requests: list[tuple[urllib.request.Request, dict[str, Any]]] = []

    @contextmanager
    def __call__(self, req: urllib.request.Request, timeout: float = 25.0):
        del timeout
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        self.requests.append((req, body))
        yield _FakeHttpResponse(
            status=200, payload=json.dumps(self.payload).encode("utf-8")
        )


def _insert_chapter(
    db_path: Path,
    profile_id: str,
    *,
    era: str,
    title: str = "Sample Chapter",
) -> str:
    chap_id = str(uuid.uuid4())
    rev_id = str(uuid.uuid4())
    now = _utc_now()
    with closing(get_connection(db_path)) as conn:
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO chapters (
                    id, profile_id, slug, title, era, current_version,
                    current_revision_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (chap_id, profile_id, f"slug-{chap_id[:8]}", title, era, rev_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO chapter_revisions (
                    id, chapter_id, profile_id, version, parent_revision_id,
                    content, change_summary, engine_used, created_at
                ) VALUES (?, ?, ?, 1, NULL, 'Chapter content', 'Initial', 'local', ?)
                """,
                (rev_id, chap_id, profile_id, now),
            )
    return chap_id


class TestIntroProgression(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.cfg = AppConfig(
            db_path=self.root / "bio.db",
            media_dir=self.root / "media",
        )
        init_db(self.cfg.db_path)
        self.store = SqliteStore(self.cfg)
        self.audio = AudioService(self.cfg)
        self.language = LanguageService()
        self.memory = MemoryService(self.cfg, self.language)
        self.llm_client = LLMProviderClient(config=self.cfg)
        self.biographer = BiographerEngine(
            config=self.cfg,
            store=self.store,
            audio=self.audio,
            language=self.language,
            llm_client=self.llm_client,
            memory=self.memory,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _assert_respectful(self, text: str, *, expect_hindi: bool = False) -> None:
        self.assertIsNone(_INFORMAL_REGISTER_RE.search(text), msg=text)
        if expect_hindi:
            self.assertIn("आप", text)

    def test_session1_intro_cold_start_across_languages_and_s2_fallback(self) -> None:
        # 1. Hinglish Session 1 cold start & Session 2+ non-intro continuation
        p_hg = self.store.create_profile(
            ProfileCreate(display_name="Asha", preferred_language="hinglish")
        )
        plan1_hg = self.memory.plan_next_session(p_hg.id)
        self.assertEqual(plan1_hg.session_number, 1)
        self.assertIn("Namaste", plan1_hg.opening_hook)
        self.assertIn("biographer", plan1_hg.opening_hook.lower())
        self.assertIn("parichay", plan1_hg.opening_hook.lower())
        self.assertEqual(
            plan1_hg.unexplored_eras,
            ["bachpan", "youth", "career", "family", "milestones", "reflections"],
        )

        s1_hg = self.biographer.create_session(p_hg.id, SessionCreate(language_mode="hinglish"))
        self.assertEqual(s1_hg.session_number, 1)
        self.assertIn("parichay", s1_hg.opening_hook.lower())
        self.assertIsNone(_INFORMAL_REGISTER_RE.search(s1_hg.opening_hook))

        # Empty-pool Session 2 should NOT repeat Session 1 self-intro framing
        s2_hg = self.biographer.create_session(p_hg.id, SessionCreate(language_mode="hinglish"))
        self.assertEqual(s2_hg.session_number, 2)
        self.assertNotIn("main aapka biographer saathi hoon", s2_hg.opening_hook.lower())
        self.assertIn("bachpan", s2_hg.opening_hook.lower())

        # 2. Hindi Session 1 (and override from hinglish profile)
        p_hi = self.store.create_profile(
            ProfileCreate(display_name="Savitri", preferred_language="hindi")
        )
        plan1_hi = self.memory.plan_next_session(p_hi.id)
        self.assertIn("नमस्ते", plan1_hi.opening_hook)
        self.assertIn("जीवन-पुस्तिका", plan1_hi.opening_hook)
        self._assert_respectful(plan1_hi.opening_hook, expect_hindi=True)

        s1_hi_override = self.biographer.create_session(
            p_hg.id, SessionCreate(language_mode="hindi")
        )
        self.assertRegex(s1_hi_override.opening_hook, r"[\u0900-\u097F]")
        self._assert_respectful(s1_hi_override.opening_hook, expect_hindi=True)

        # 3. English Session 1 (zero Namaste, zero aapke, zero Devanagari)
        p_en = self.store.create_profile(
            ProfileCreate(display_name="Eleanor", preferred_language="english")
        )
        plan1_en = self.memory.plan_next_session(p_en.id)
        self.assertIn("Welcome", plan1_en.opening_hook)
        self.assertIn("life book", plan1_en.opening_hook.lower())
        self.assertNotIn("Namaste", plan1_en.opening_hook)
        self.assertNotRegex(plan1_en.opening_hook, r"[\u0900-\u097F]")
        self.assertTrue(all("aapke" not in s.lower() for s in plan1_en.adaptive_suggestions))

        s1_en_override = self.biographer.create_session(
            p_hi.id, SessionCreate(language_mode="english")
        )
        self.assertIn("Welcome", s1_en_override.opening_hook)
        self.assertNotRegex(s1_en_override.opening_hook, r"[\u0900-\u097F]")

    def test_session1_turns_1_2_arc_and_ni004_entity_anchoring(self) -> None:
        # Case A: Absent concrete anchors -> pure intro/roots -> family/household (T1) -> formative people (T2)
        p_en = self.store.create_profile(
            ProfileCreate(display_name="Arthur", preferred_language="english")
        )
        s_en = self.biographer.create_session(p_en.id, SessionCreate(language_mode="english"))

        t1 = self.biographer.submit_turn(
            s_en.id,
            TurnCreate(user_text="Hello, I am excited to begin sharing my story today."),
        )
        reply1 = t1.assistant_turn.text.lower()
        self.assertTrue("family" in reply1 or "household" in reply1 or "home" in reply1, reply1)

        t2 = self.biographer.submit_turn(
            s_en.id,
            TurnCreate(user_text="It was a quiet house with my parents and siblings."),
        )
        reply2 = t2.assistant_turn.text.lower()
        self.assertTrue("person" in reply2 or "formative" in reply2 or "memory" in reply2, reply2)

        # Case B (NI-004): Concrete anchors present -> {focus} preserved in reflection while steering follow-up
        p_hg = self.store.create_profile(
            ProfileCreate(display_name="Meera", preferred_language="hinglish")
        )
        s_hg = self.biographer.create_session(p_hg.id, SessionCreate(language_mode="hinglish"))

        t_concrete_1 = self.biographer.submit_turn(
            s_hg.id,
            TurnCreate(user_text="Bachpan mein Lucknow mein Nani ke ghar aam khate the"),
        )
        r_c1 = t_concrete_1.assistant_turn.text
        self.assertIn("Lucknow", r_c1)
        self.assertIn("Nani", r_c1)
        self.assertTrue("parivar" in r_c1.lower() or "ghar" in r_c1.lower(), r_c1)

        t_concrete_2 = self.biographer.submit_turn(
            s_hg.id,
            TurnCreate(user_text="1992 mein Jaipur mein Dada ji ke saath patang udate the"),
        )
        r_c2 = t_concrete_2.assistant_turn.text
        self.assertIn("1992", r_c2)
        self.assertIn("Jaipur", r_c2)
        self.assertIn("Dada", r_c2)
        self.assertTrue("vyakti" in r_c2.lower() or "log" in r_c2.lower(), r_c2)

    def test_strict_precedence_grief_skip_struggle_pride_on_session1_turn1(self) -> None:
        # 1. grief_loss on Session 1 Turn 1: zero '!', zero celebratory tokens, tender condolence
        p_grief = self.store.create_profile(
            ProfileCreate(display_name="Kiran", preferred_language="english")
        )
        s_grief = self.biographer.create_session(
            p_grief.id, SessionCreate(language_mode="english")
        )
        grief_pair = self.biographer.submit_turn(
            s_grief.id,
            TurnCreate(user_text="My mother passed away in 1994 and the grief is still heavy."),
        )
        self.assertEqual(grief_pair.user_turn.affect_tag, "grief_loss")
        self.assertNotIn("!", grief_pair.assistant_turn.text)
        self.assertIsNone(_CELEBRATORY_WORDS_RE.search(grief_pair.assistant_turn.text))
        lowered_grief = grief_pair.assistant_turn.text.lower()
        self.assertTrue(
            any(tok in lowered_grief for tok in ("pace", "comfortable", "pause", "no rush")),
            grief_pair.assistant_turn.text,
        )

        # 2. hesitant_skip on Session 1 Turn 1: defers and pivots without leaking blocked tokens
        p_skip = self.store.create_profile(
            ProfileCreate(display_name="Rohan", preferred_language="hinglish")
        )
        self.memory.create_memory(
            p_skip.id,
            MemoryItemCreate(item_type="open_thread", label="Shimla — Boarding School", era="bachpan"),
        )
        self.memory.create_memory(
            p_skip.id,
            MemoryItemCreate(item_type="open_thread", label="College — Pune", era="youth"),
        )
        s_skip = self.biographer.create_session(
            p_skip.id, SessionCreate(language_mode="hinglish")
        )
        skip_pair = self.biographer.submit_turn(
            s_skip.id,
            TurnCreate(user_text="Shimla ke baare mein baat nahi karni, please skip"),
        )
        self.assertEqual(skip_pair.user_turn.affect_tag, "hesitant_skip")
        self.assertNotIn("shimla", skip_pair.assistant_turn.text.lower())
        self.assertIn("College — Pune", skip_pair.assistant_turn.text)

        # 3. struggle_conflict & pride_milestone on Session 1 Turns 1-2 keep their affect templates
        p_aff = self.store.create_profile(
            ProfileCreate(display_name="Vikram", preferred_language="hinglish")
        )
        s_aff = self.biographer.create_session(
            p_aff.id, SessionCreate(language_mode="hinglish")
        )
        strug_pair = self.biographer.submit_turn(
            s_aff.id,
            TurnCreate(user_text="1995 mein Pune mein bahut sangharsh aur mushkil daur tha"),
        )
        self.assertEqual(strug_pair.user_turn.affect_tag, "struggle_conflict")
        self.assertTrue("1995" in strug_pair.assistant_turn.text or "Pune" in strug_pair.assistant_turn.text)
        self.assertTrue(
            "mushkil" in strug_pair.assistant_turn.text.lower()
            or "sangharsh" in strug_pair.assistant_turn.text.lower()
            or "kathin" in strug_pair.assistant_turn.text.lower()
        )

        pride_pair = self.biographer.submit_turn(
            s_aff.id,
            TurnCreate(user_text="Graduation aur pehli naukri par maa papa ko bahut garv hua"),
        )
        self.assertEqual(pride_pair.user_turn.affect_tag, "pride_milestone")
        lowered_pride = pride_pair.assistant_turn.text.lower()
        self.assertTrue(
            any(
                tok in lowered_pride
                for tok in ("garv", "kamyabi", "safalta", "uplabdhi", "khaas mauke", "sapnon")
            ),
            pride_pair.assistant_turn.text,
        )

    def test_covered_or_blocked_eras_excludes_deferred_resolved_archived_and_chapters(self) -> None:
        p = self.store.create_profile(
            ProfileCreate(display_name="Kavita", preferred_language="english")
        )
        # Active in bachpan, deferred in career, resolved in family, archived in milestones, chapter in reflections
        t_active = self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="School — Lucknow",
                era="bachpan",
                status="active",
            ),
        )
        self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="Factory Strike — 1984",
                era="career",
                status="deferred",
            ),
        )
        self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="Wedding — 1990",
                era="family",
                status="resolved",
            ),
        )
        self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="Award — 2002",
                era="milestones",
                status="archived",
            ),
        )
        # Also test deferred item with era=None whose label overlaps text tokens
        self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="theme",
                label="Old Hospital — 1991",
                era=None,
                status="deferred",
            ),
        )
        _insert_chapter(self.cfg.db_path, p.id, era="reflections", title="Life Lessons")

        # Create Session 1 so next plan is Session 2
        self.biographer.create_session(p.id, SessionCreate(language_mode="english"))

        plan2 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan2.session_number, 2)
        self.assertEqual(plan2.target_thread_ids, [t_active.id])
        # Only "youth" remains truly unexplored!
        self.assertEqual(plan2.unexplored_eras, ["youth"])
        self.assertNotIn("career", plan2.unexplored_eras)
        self.assertNotIn("family", plan2.unexplored_eras)
        self.assertNotIn("milestones", plan2.unexplored_eras)
        self.assertNotIn("reflections", plan2.unexplored_eras)

        joined = " ".join([plan2.opening_hook, plan2.session_goal, *plan2.adaptive_suggestions]).lower()
        for forbidden in ("factory", "strike", "1984", "wedding", "1990", "award", "2002", "hospital", "1991"):
            self.assertNotIn(forbidden, joined)

        # If "youth" is also deferred (even with era=None as an era item), unexplored_eras becomes []
        m_youth = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="era", label="Youth", era=None)
        )
        self.memory.update_memory(p.id, m_youth.id, MemoryItemUpdate(status="deferred"))
        plan_empty_eras = self.memory.plan_next_session(p.id)
        self.assertEqual(plan_empty_eras.unexplored_eras, [])

    def test_session2_plus_explored_thread_bridges_to_unexplored_era_and_cloud_prompt(self) -> None:
        p = self.store.create_profile(
            ProfileCreate(display_name="Dev", preferred_language="hinglish")
        )
        t_explored = self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="Nani — Lucknow",
                era="bachpan",
                status="explored",
            ),
        )
        t_deferred = self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="Purani Naukri — Kanpur",
                era="career",
                status="deferred",
            ),
        )
        self.assertEqual(t_deferred.status, "deferred")

        # Create S1 targeting t_explored so S2 is Session 2 with repeated/explored thread
        s1 = self.biographer.create_session(p.id, SessionCreate(language_mode="hinglish"))
        self.assertEqual(s1.session_number, 1)

        plan2 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan2.session_number, 2)
        self.assertEqual(plan2.target_thread_ids, [t_explored.id])
        self.assertEqual(
            plan2.unexplored_eras,
            ["youth", "family", "milestones", "reflections"],
        )
        # Explored thread should surface bridge toward first unexplored era ("youth" -> "jawani aur padhai")
        self.assertIn("Nani — Lucknow", plan2.opening_hook)
        self.assertIn("jawani aur padhai", plan2.opening_hook.lower())
        self.assertIn("jawani aur padhai", plan2.session_goal.lower())
        self.assertNotIn("kanpur", plan2.opening_hook.lower())
        self.assertNotIn("naukri", plan2.opening_hook.lower())

        # LocalBiographerEngine Session 2+ Turn 2 bridges to unexplored era while reflecting {focus}
        s2 = self.biographer.create_session(p.id, SessionCreate(language_mode="hinglish"))
        self.biographer.submit_turn(
            s2.id,
            TurnCreate(user_text="Nani ke ghar shaam ko sab log chhat par baithte the"),
        )
        s2_turn2 = self.biographer.submit_turn(
            s2.id,
            TurnCreate(user_text="1988 mein Jaipur mein bhai ke saath cycle chalate the"),
        )
        self.assertIn("1988", s2_turn2.assistant_turn.text)
        self.assertIn("Jaipur", s2_turn2.assistant_turn.text)
        # Turn 0 already offered 'jawani aur padhai' (youth), so Turn 2 bridges to next unexplored era 'parivar aur ghar' (family)
        self.assertIn("parivar aur ghar", s2_turn2.assistant_turn.text.lower())

        # Cloud prompt enrichment via real BiographerEngine.submit_turn + HttpBoundarySpy
        self.store.update_settings(
            p.id,
            SettingsUpdate(provider="openai", api_key="sk-test-cloud-prompt-1234"),
        )
        spy = _HttpBoundarySpy(
            {
                "choices": [
                    {
                        "message": {
                            "content": "Aapki yeh yaad bahut pyaari hai — kya aap college ke dinon ke baare mein batana chahenge?"
                        }
                    }
                ]
            }
        )
        self.biographer.llm_client = LLMProviderClient(config=self.cfg, transport=spy)

        # Test Session 1 cloud prompt
        s1_prompt = self.biographer._build_live_system_prompt(
            session=s1,
            requested_lang="hinglish",
            user_affect="neutral_detail",
            memories=self.memory.list_memories(p.id),
            unexplored_eras=plan2.unexplored_eras,
        )
        self.assertIn("Session 1 introductory arc", s1_prompt)
        self.assertIn("Known profile memories: ", s1_prompt)
        self.assertIn(
            "DO NOT bring up, mention, or ask about these deferred, resolved, or archived topics: ",
            s1_prompt,
        )

        # Test Session 2 cloud submit_turn sends progression prompt excluding deferred 'career'
        self.biographer.submit_turn(
            s2.id,
            TurnCreate(user_text="Us samay doston ke saath bahut maza aata tha"),
        )
        self.assertEqual(len(spy.requests), 1)
        sent_messages = spy.requests[0][1]["messages"]
        system_msg = sent_messages[0]["content"]
        self.assertIn("Session 2 progression:", system_msg)
        self.assertNotIn("career", system_msg.split("DO NOT bring up")[0].lower())
        self.assertIn("Purani Naukri — Kanpur", system_msg)

    def test_warm_words_and_english_era_grammar_across_sessions(self) -> None:
        from app.services.quality_eval import _WARM_WORDS_RE

        bad_era_grammar_re = re.compile(
            r"\b(?:days|career|home|milestones|reflections)\s+years\b",
            re.IGNORECASE,
        )

        # Check all 3 language modes (plus cross-language overrides) across S1, S2, S3, S4
        for pref_lang, sess_lang in (
            ("english", "english"),
            ("hinglish", "english"),
            ("hinglish", "hinglish"),
            ("english", "hinglish"),
            ("hindi", "hindi"),
            ("hinglish", "hindi"),
        ):
            prof = self.store.create_profile(
                ProfileCreate(display_name=f"Warm_{pref_lang}_{sess_lang}", preferred_language=pref_lang)
            )
            # S1 cold-start plan & session + turns (concrete & non-concrete)
            p1 = self.memory.plan_next_session(prof.id)
            self.assertRegex(p1.opening_hook, _WARM_WORDS_RE, msg=p1.opening_hook)
            self.assertIsNone(bad_era_grammar_re.search(p1.opening_hook), msg=p1.opening_hook)

            s1 = self.biographer.create_session(prof.id, SessionCreate(language_mode=sess_lang))
            self.assertRegex(s1.opening_hook, _WARM_WORDS_RE, msg=s1.opening_hook)
            self.assertIsNone(bad_era_grammar_re.search(s1.opening_hook), msg=s1.opening_hook)

            sample_turns = (
                [
                    "Hello, I am glad to begin sharing my story.",
                    "In 1985 in Shimla my grandmother told stories by the fire.",
                    "College days in Mumbai were full of long walks.",
                    "My first job brought quiet pride after years of effort.",
                ]
                if sess_lang == "english"
                else (
                    [
                        "नमस्ते, मैं आज अपनी कहानी शुरू करना चाहता हूँ।",
                        "1985 में शिमला में मेरी नानी आग के पास कहानियाँ सुनाती थीं।",
                        "मुंबई में कॉलेज के दिन बहुत यादगार थे।",
                        "पहली नौकरी मिलने पर परिवार को बहुत गर्व हुआ।",
                    ]
                    if sess_lang == "hindi"
                    else [
                        "Namaste, main aaj apni kahani shuru karna chahta hoon.",
                        "1985 mein Shimla mein meri Nani aag ke paas kahaniyan sunati thi.",
                        "Mumbai mein college ke din bahut yaadgar the.",
                        "Pehli naukri milne par parivar ko bahut garv hua.",
                    ]
                )
            )
            for txt in sample_turns:
                pair = self.biographer.submit_turn(s1.id, TurnCreate(user_text=txt))
                reply = pair.assistant_turn.text
                self.assertRegex(reply, _WARM_WORDS_RE, msg=f"({pref_lang}->{sess_lang}) {reply!r}")
                self.assertIsNone(bad_era_grammar_re.search(reply), msg=reply)

            # S2..S4 with explored/active threads and era bridging
            for _ in range(3):
                p_next = self.memory.plan_next_session(prof.id)
                self.assertRegex(p_next.opening_hook, _WARM_WORDS_RE, msg=p_next.opening_hook)
                self.assertIsNone(bad_era_grammar_re.search(p_next.opening_hook), msg=p_next.opening_hook)
                self.assertIsNone(bad_era_grammar_re.search(p_next.session_goal), msg=p_next.session_goal)

                s_next = self.biographer.create_session(prof.id, SessionCreate(language_mode=sess_lang))
                self.assertRegex(s_next.opening_hook, _WARM_WORDS_RE, msg=s_next.opening_hook)
                self.assertIsNone(bad_era_grammar_re.search(s_next.opening_hook), msg=s_next.opening_hook)

                for txt in sample_turns[:2]:
                    pair = self.biographer.submit_turn(s_next.id, TurnCreate(user_text=txt))
                    reply = pair.assistant_turn.text
                    self.assertRegex(reply, _WARM_WORDS_RE, msg=f"({pref_lang}->{sess_lang} S{s_next.session_number}) {reply!r}")
                    self.assertIsNone(bad_era_grammar_re.search(reply), msg=reply)


if __name__ == "__main__":
    unittest.main()
