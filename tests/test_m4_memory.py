"""Real SQLite + LanguageService + live Uvicorn HTTP tests for M4-memory (zero mocks)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.request
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import uvicorn

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.db.store import SqliteStore
from app.main import create_app
from app.schemas.api import (
    BiographerAppError,
    MemoryItemCreate,
    MemoryItemUpdate,
    ProfileCreate,
)
from app.services.language import LanguageService
from app.services.memory import MemoryService


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict | None, str]:
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None), raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, (json.loads(raw) if raw else None), raw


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
        yield f"http://127.0.0.1:{port}/api/v1"
    finally:
        srv.should_exit = True
        thread.join(timeout=5.0)


def _insert_session(
    db_path: Path,
    profile_id: str,
    session_number: int,
    *,
    session_goal: str = "",
    opening_hook: str = "",
    target_thread_ids: list[str] | None = None,
    mark_prompted: bool = True,
) -> str:
    sess_id = str(uuid.uuid4())
    now = _utc_now()
    tids = target_thread_ids or []
    with closing(get_connection(db_path)) as conn:
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO sessions (
                    id, profile_id, session_number, title, language_mode,
                    session_goal, opening_hook, target_thread_ids_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'auto', ?, ?, ?, 'active', ?, ?)
                """,
                (
                    sess_id,
                    profile_id,
                    session_number,
                    f"Session {session_number}",
                    session_goal,
                    opening_hook,
                    json.dumps(tids),
                    now,
                    now,
                ),
            )
            if mark_prompted and tids:
                for tid in tids:
                    conn.execute(
                        """
                        UPDATE memory_items
                        SET last_prompted_session_id = ?, updated_at = ?
                        WHERE id = ? AND profile_id = ?
                        """,
                        (sess_id, now, tid, profile_id),
                    )
    return sess_id


class TestM4MemoryService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.cfg = AppConfig(db_path=self.root / "bio.db", media_dir=self.root / "media")
        init_db(self.cfg.db_path)
        self.store = SqliteStore(self.cfg)
        self.language = LanguageService()
        self.memory = MemoryService(self.cfg, self.language)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_cross_script_dedup_nani_and_lucknow_and_unseen_names(self) -> None:
        p = self.store.create_profile(ProfileCreate(display_name="Asha"))
        s1 = _insert_session(self.cfg.db_path, p.id, 1)

        # Turn 1 in Hinglish
        self.memory.extract_and_upsert(
            p.id,
            s1,
            "Bachpan mein Lucknow mein Nani ke ghar aam khate the",
            "nostalgia_warm",
        )
        # Turn 2 in Devanagari (including NFD form for Nani)
        nfd_nani = unicodedata.normalize("NFD", "नानी")
        self.memory.extract_and_upsert(
            p.id,
            s1,
            f"हाँ, मुझे अपनी {nfd_nani} की और लखनऊ के आम की बहुत याद आती है",
            "nostalgia_warm",
        )

        people = self.memory.list_memories(p.id, item_type="person")
        self.assertEqual(len(people), 1)
        self.assertEqual(people[0].canonical_key, "nani")
        self.assertEqual(people[0].mention_count, 2)
        self.assertIn("Nani", people[0].aliases)
        self.assertIn("नानी", people[0].aliases)

        places = self.memory.list_memories(p.id, item_type="place")
        lucknow_rows = [pl for pl in places if pl.canonical_key == "lakhnau_lucknow"]
        self.assertEqual(len(lucknow_rows), 1)
        self.assertEqual(lucknow_rows[0].mention_count, 2)
        self.assertIn("Lucknow", lucknow_rows[0].aliases)
        self.assertIn("लखनऊ", lucknow_rows[0].aliases)

        # Unseen proper noun cross-script dedup via LanguageService transliteration
        self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="person", label="Vikram")
        )
        merged_vikram = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="person", label="विक्रम")
        )
        self.assertEqual(merged_vikram.mention_count, 2)
        self.assertEqual(set(merged_vikram.aliases), {"Vikram", "विक्रम"})

        # Unseen Devanagari vowel-length variant ("Kamala" vs "कमला")
        self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="person", label="कमला")
        )
        merged_kamala = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="person", label="Kamala")
        )
        self.assertEqual(merged_kamala.mention_count, 2)
        self.assertEqual(set(merged_kamala.aliases), {"कमला", "Kamala"})

    def test_empty_audio_only_turn_extracts_nothing(self) -> None:
        p = self.store.create_profile(ProfileCreate(display_name="AudioUser"))
        s1 = _insert_session(self.cfg.db_path, p.id, 1)
        res = self.memory.extract_and_upsert(p.id, s1, "   ", "neutral_detail")
        self.assertEqual(res, [])
        self.assertEqual(self.memory.list_memories(p.id), [])

    def test_session_1_to_2_to_3_rotation_and_hesitant_skip_deferral(self) -> None:
        p = self.store.create_profile(
            ProfileCreate(display_name="Meera", preferred_language="hinglish")
        )
        # Session 1 cold start preview
        plan1 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan1.session_number, 1)
        self.assertEqual(plan1.skipped_deferred_count, 0)
        self.assertTrue(plan1.opening_hook)

        s1 = _insert_session(
            self.cfg.db_path,
            p.id,
            1,
            session_goal=plan1.session_goal,
            opening_hook=plan1.opening_hook,
        )
        # User introduces two distinct threads in Session 1
        self.memory.extract_and_upsert(
            p.id,
            s1,
            "Bachpan mein Lucknow mein Nani ke ghar aam khate the",
            "nostalgia_warm",
        )
        self.memory.extract_and_upsert(
            p.id,
            s1,
            "1998 mein Delhi mein pehli naukri mili thi, bahut mehnat ki",
            "pride_milestone",
        )

        # Session 2 plan should target first active thread
        plan2 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan2.session_number, 2)
        self.assertGreaterEqual(len(plan2.target_thread_ids), 2)
        self.assertNotEqual(plan2.opening_hook, plan1.opening_hook)
        self.assertNotEqual(plan2.session_goal, plan1.session_goal)
        first_thread_id = plan2.target_thread_ids[0]
        second_thread_id = plan2.target_thread_ids[1]

        s2 = _insert_session(
            self.cfg.db_path,
            p.id,
            2,
            session_goal=plan2.session_goal,
            opening_hook=plan2.opening_hook,
            target_thread_ids=[first_thread_id],
            mark_prompted=True,
        )

        # User explicitly defers the prompted topic without even naming it ("Is baare mein baat nahi karni")
        deferred_items = self.memory.extract_and_upsert(
            p.id,
            s2,
            "Is baare mein baat nahi karni",
            "hesitant_skip",
        )
        self.assertEqual(len(deferred_items), 1)
        self.assertEqual(deferred_items[0].id, first_thread_id)
        self.assertEqual(deferred_items[0].status, "deferred")

        # Session 3 plan MUST skip deferred thread, report skipped_deferred_count >= 1,
        # and rotate to the second thread with distinct goal and opening_hook
        plan3 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan3.session_number, 3)
        self.assertGreaterEqual(plan3.skipped_deferred_count, 1)
        self.assertNotIn(first_thread_id, plan3.target_thread_ids)
        self.assertIn(second_thread_id, plan3.target_thread_ids)
        self.assertEqual(plan3.target_thread_ids[0], second_thread_id)
        self.assertNotEqual(plan3.opening_hook, plan2.opening_hook)
        self.assertNotEqual(plan3.opening_hook, plan1.opening_hook)
        self.assertNotIn("Nani", plan3.opening_hook)
        self.assertNotIn("Lucknow", plan3.opening_hook)

    def test_resolved_and_deferred_all_threads_never_leak_via_fallback(self) -> None:
        p = self.store.create_profile(
            ProfileCreate(display_name="Rohan", preferred_language="hindi")
        )
        s1 = _insert_session(self.cfg.db_path, p.id, 1)
        self.memory.extract_and_upsert(
            p.id,
            s1,
            "बचपन में लखनऊ में नानी के घर रहते थे",
            "nostalgia_warm",
        )
        # Defer by naming the topic explicitly
        deferred = self.memory.extract_and_upsert(
            p.id,
            s1,
            "नानी के बारे में बात नहीं करनी",
            "hesitant_skip",
        )
        self.assertEqual(len(deferred), 1)
        self.assertEqual(deferred[0].status, "deferred")

        plan2 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan2.skipped_deferred_count, 1)
        self.assertEqual(plan2.target_thread_ids, [])
        self.assertNotIn("नानी", plan2.opening_hook)
        self.assertNotIn("लखनऊ", plan2.opening_hook)
        # Preferred language is Hindi -> Devanagari आप register
        self.assertIn("आप", plan2.opening_hook)

    def test_profile_isolation_and_grief_pacing(self) -> None:
        p_a = self.store.create_profile(ProfileCreate(display_name="Profile A"))
        p_b = self.store.create_profile(ProfileCreate(display_name="Profile B"))

        s_a = _insert_session(self.cfg.db_path, p_a.id, 1)
        self.memory.extract_and_upsert(
            p_a.id,
            s_a,
            "Nani guzar gayi, hospital mein bahut dard tha",
            "grief_loss",
        )
        a_items = self.memory.list_memories(p_a.id)
        self.assertGreater(len(a_items), 0)
        self.assertTrue(all(it.emotional_valence == "tender_grief" for it in a_items))

        # Profile B sees zero memories from Profile A
        self.assertEqual(self.memory.list_memories(p_b.id), [])
        plan_b = self.memory.plan_next_session(p_b.id)
        self.assertEqual(plan_b.session_number, 1)
        self.assertEqual(plan_b.target_thread_ids, [])

        # Profile B cannot update or delete Profile A's memory item
        with self.assertRaises(BiographerAppError) as upd_err:
            self.memory.update_memory(
                p_b.id, a_items[0].id, MemoryItemUpdate(status="resolved")
            )
        self.assertEqual(upd_err.exception.status_code, 404)

        with self.assertRaises(BiographerAppError) as del_err:
            self.memory.delete_memory(p_b.id, a_items[0].id)
        self.assertEqual(del_err.exception.status_code, 404)

        # Profile A's item remains untouched
        a_after = self.memory.list_memories(p_a.id)
        self.assertEqual(len(a_after), len(a_items))

        # Grief opening hook uses gentle pacing, zero celebratory phrasing
        plan_a = self.memory.plan_next_session(p_a.id)
        self.assertNotIn("mubarak", plan_a.opening_hook.lower())
        self.assertNotIn("badhai", plan_a.opening_hook.lower())
        self.assertIn("sahaj", plan_a.opening_hook.lower())

    def test_s1_to_s5_rotation_never_stalls_on_explored_threads(self) -> None:
        p = self.store.create_profile(
            ProfileCreate(display_name="Kavita", preferred_language="hinglish")
        )
        t1 = self.memory.create_memory(
            p.id,
            MemoryItemCreate(item_type="open_thread", label="Bachpan — School", status="explored"),
        )
        t2 = self.memory.create_memory(
            p.id,
            MemoryItemCreate(item_type="open_thread", label="College — Pune", status="explored"),
        )
        t3 = self.memory.create_memory(
            p.id,
            MemoryItemCreate(item_type="open_thread", label="Pehli Naukri — Delhi", status="explored"),
        )

        # S1 cold/initial session
        p1 = self.memory.plan_next_session(p.id)
        _insert_session(
            self.cfg.db_path,
            p.id,
            1,
            session_goal=p1.session_goal,
            opening_hook=p1.opening_hook,
            target_thread_ids=p1.target_thread_ids,
            mark_prompted=True,
        )

        leads: list[str] = [p1.target_thread_ids[0]]
        hooks: list[str] = [p1.opening_hook]
        goals: list[str] = [p1.session_goal]
        for snum in (2, 3, 4, 5):
            plan = self.memory.plan_next_session(p.id)
            self.assertEqual(plan.session_number, snum)
            self.assertNotIn(plan.opening_hook, hooks)
            self.assertNotIn(plan.session_goal, goals)
            leads.append(plan.target_thread_ids[0])
            hooks.append(plan.opening_hook)
            goals.append(plan.session_goal)
            _insert_session(
                self.cfg.db_path,
                p.id,
                snum,
                session_goal=plan.session_goal,
                opening_hook=plan.opening_hook,
                target_thread_ids=plan.target_thread_ids,
                mark_prompted=True,
            )

        # S1..S5 must rotate cleanly across all 3 explored threads without stalling on S4->S5
        self.assertEqual(leads, [t1.id, t2.id, t3.id, t1.id, t2.id])
        self.assertNotEqual(leads[3], leads[4])  # S4 != S5

    def test_unnamed_skip_defers_only_lead_thread_not_bulk(self) -> None:
        p = self.store.create_profile(ProfileCreate(display_name="Suresh"))
        t1 = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="open_thread", label="Nani — Lucknow")
        )
        t2 = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="open_thread", label="Delhi — Naukri")
        )
        # Session 2 has [T1, T2] in target_thread_ids_json with last_prompted_session_id unset
        s2 = _insert_session(
            self.cfg.db_path,
            p.id,
            2,
            target_thread_ids=[t1.id, t2.id],
            mark_prompted=False,
        )

        deferred = self.memory.extract_and_upsert(
            p.id, s2, "Is baare mein baat nahi karni", "hesitant_skip"
        )
        self.assertEqual([d.id for d in deferred], [t1.id])

        threads = {m.id: m for m in self.memory.list_memories(p.id, item_type="open_thread")}
        self.assertEqual(threads[t1.id].status, "deferred")
        self.assertEqual(threads[t2.id].status, "active")

        plan3 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan3.skipped_deferred_count, 1)
        self.assertEqual(plan3.target_thread_ids, [t2.id])

    def test_multiword_unseen_cross_script_dedup_and_blocking(self) -> None:
        p = self.store.create_profile(
            ProfileCreate(display_name="Priya", preferred_language="hinglish")
        )
        # 1. Multi-word unseen cross-script pair merges cleanly
        m1 = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="open_thread", label="Anita — Shimla")
        )
        m2 = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="open_thread", label="अनीता — शिमला")
        )
        self.assertEqual(m2.id, m1.id)
        self.assertEqual(m2.mention_count, 2)
        self.assertEqual(set(m2.aliases), {"Anita — Shimla", "अनीता — शिमला"})

        # 2. Single-token "Nani" must NOT merge into two-token "Nani — Lucknow"
        nl = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="open_thread", label="Nani — Lucknow")
        )
        n_only = self.memory.create_memory(
            p.id, MemoryItemCreate(item_type="open_thread", label="Nani")
        )
        self.assertNotEqual(nl.id, n_only.id)

        # 3. Deferring "Anita — Shimla" blocks "अनीता" entity as supporting anchor too
        p2 = self.store.create_profile(
            ProfileCreate(display_name="Neha", preferred_language="hinglish")
        )
        t_anita = self.memory.create_memory(
            p2.id, MemoryItemCreate(item_type="open_thread", label="Anita — Shimla")
        )
        self.memory.create_memory(
            p2.id, MemoryItemCreate(item_type="person", label="अनीता")
        )
        t_other = self.memory.create_memory(
            p2.id, MemoryItemCreate(item_type="open_thread", label="College — Jaipur")
        )
        self.memory.update_memory(p2.id, t_anita.id, MemoryItemUpdate(status="deferred"))

        plan = self.memory.plan_next_session(p2.id)
        self.assertEqual(plan.skipped_deferred_count, 1)
        self.assertEqual(plan.target_thread_ids, [t_other.id])
        self.assertNotIn("अनीता", plan.opening_hook)
        self.assertNotIn("Anita", plan.opening_hook)
        self.assertNotIn("अनीता", " ".join(plan.adaptive_suggestions))

    def test_english_profile_planning_grief_pacing_and_style_pref(self) -> None:
        p = self.store.create_profile(
            ProfileCreate(display_name="Eleanor", preferred_language="english")
        )
        # 1. Cold start Session 1 in warm English
        plan1 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan1.session_number, 1)
        self.assertIn("Session 1:", plan1.session_goal)
        self.assertIn("Welcome", plan1.opening_hook)
        self.assertNotRegex(plan1.opening_hook, r"[\u0900-\u097F]")
        self.assertNotIn("Namaste", plan1.opening_hook)
        self.assertEqual(len(plan1.adaptive_suggestions), 3)
        self.assertTrue(all("aapke" not in s.lower() for s in plan1.adaptive_suggestions))

        s1 = _insert_session(
            self.cfg.db_path,
            p.id,
            1,
            session_goal=plan1.session_goal,
            opening_hook=plan1.opening_hook,
        )

        # 2. Style preference extraction for "in english", "english mein", "only english"
        for phrase in (
            "Please speak in english from now on",
            "Aap english mein baat kijiye",
            "I want only english replies",
        ):
            extracted = self.memory.extract_and_upsert(p.id, s1, phrase, "neutral_detail")
            self.assertTrue(
                any(m.item_type == "style_pref" and m.canonical_key == "english_pref" for m in extracted)
            )

        # 3. Extract active English threads and verify deferred/resolved/archived never appear
        t_deferred = self.memory.create_memory(
            p.id,
            MemoryItemCreate(item_type="open_thread", label="Old Hospital — 1991", status="deferred"),
        )
        t_resolved = self.memory.create_memory(
            p.id,
            MemoryItemCreate(item_type="open_thread", label="School Graduation — Delhi", status="resolved"),
        )
        t_archived = self.memory.create_memory(
            p.id,
            MemoryItemCreate(item_type="open_thread", label="Factory Strike — 1984", status="archived"),
        )
        t_warm = self.memory.create_memory(
            p.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="Grandmother — Lucknow Garden",
                era="bachpan",
                emotional_valence="warm",
            ),
        )

        plan2 = self.memory.plan_next_session(p.id)
        self.assertEqual(plan2.session_number, 2)
        self.assertEqual(plan2.skipped_deferred_count, 1)
        self.assertEqual(plan2.target_thread_ids, [t_warm.id])
        self.assertIn("Grandmother — Lucknow Garden", plan2.opening_hook)
        self.assertIn("Session 2:", plan2.session_goal)
        self.assertNotIn("aapke", plan2.session_goal.lower())
        for blocked in (t_deferred, t_resolved, t_archived):
            self.assertNotIn(blocked.id, plan2.target_thread_ids)
            self.assertNotIn(blocked.label, plan2.opening_hook)
            self.assertNotIn(blocked.label, " ".join(plan2.adaptive_suggestions))

        # 4. English grief-aware hook: zero "!" and zero celebratory phrasing
        p_grief = self.store.create_profile(
            ProfileCreate(display_name="Arthur", preferred_language="english")
        )
        self.memory.create_memory(
            p_grief.id,
            MemoryItemCreate(
                item_type="open_thread",
                label="Mother — Autumn 1998",
                emotional_valence="tender_grief",
            ),
        )
        plan_grief = self.memory.plan_next_session(p_grief.id)
        self.assertNotIn("!", plan_grief.opening_hook)
        for bad_word in ("mubarak", "badhai", "congratulations", "wonderful", "amazing", "celebrate"):
            self.assertNotIn(bad_word, plan_grief.opening_hook.lower())
        self.assertIn("pace", plan_grief.opening_hook.lower())

        # 5. Legacy "auto" profile normalizes cleanly to Hinglish when no Devanagari/English history exists
        p_auto = self.store.create_profile(
            ProfileCreate(display_name="Harpreet", preferred_language="auto")
        )
        plan_auto = self.memory.plan_next_session(p_auto.id)
        self.assertIn("Namaste", plan_auto.opening_hook)


class TestM4MemoryHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.cfg = AppConfig(db_path=self.root / "bio.db", media_dir=self.root / "media")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_memory_crud_dedup_isolation_and_next_session_preview_api(self) -> None:
        with _running_server(self.cfg) as base:
            st, prof_a, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Asha", "preferred_language": "hinglish"},
            )
            self.assertEqual(st, 201)
            pid_a = prof_a["id"]

            st, prof_b, _ = _http_json(
                f"{base}/profiles",
                method="POST",
                payload={"display_name": "Vikram", "preferred_language": "auto"},
            )
            self.assertEqual(st, 201)
            pid_b = prof_b["id"]

            # Create "Nani" then "नानी" via REST -> deduplicated into one row
            st, m1, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory",
                method="POST",
                payload={
                    "item_type": "person",
                    "label": "Nani",
                    "era": "bachpan",
                    "emotional_valence": "warm",
                },
            )
            self.assertEqual(st, 201)
            self.assertEqual(m1["canonical_key"], "nani")
            self.assertEqual(m1["mention_count"], 1)

            st, m2, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory",
                method="POST",
                payload={
                    "item_type": "person",
                    "label": "नानी",
                },
            )
            self.assertEqual(st, 201)
            self.assertEqual(m2["id"], m1["id"])
            self.assertEqual(m2["mention_count"], 2)
            self.assertEqual(set(m2["aliases"]), {"Nani", "नानी"})

            # Create two open_threads and defer the first via PATCH
            st, t1, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory",
                method="POST",
                payload={
                    "item_type": "open_thread",
                    "label": "Nani — Lucknow",
                    "era": "bachpan",
                },
            )
            self.assertEqual(st, 201)

            st, t2, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory",
                method="POST",
                payload={
                    "item_type": "open_thread",
                    "label": "Delhi — Naukri",
                    "era": "career",
                },
            )
            self.assertEqual(st, 201)

            st, patched_t1, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory/{t1['id']}",
                method="PATCH",
                payload={"status": "deferred", "attributes": {"reason": "user_skipped"}},
            )
            self.assertEqual(st, 200)
            self.assertEqual(patched_t1["status"], "deferred")
            self.assertEqual(patched_t1["attributes"]["reason"], "user_skipped")

            # Filter list by status & item_type
            st, active_threads, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory?item_type=open_thread&status=active"
            )
            self.assertEqual(st, 200)
            self.assertEqual([x["id"] for x in active_threads["items"]], [t2["id"]])

            # Invalid filter returns 422 ErrorEnvelope
            st, bad_filter, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory?item_type=bogus"
            )
            self.assertEqual(st, 422)
            self.assertEqual(bad_filter["error"]["code"], "INVALID_MEMORY_TYPE")

            # Next-session preview excludes deferred t1 and picks active t2
            st, preview, _ = _http_json(f"{base}/profiles/{pid_a}/next-session-preview")
            self.assertEqual(st, 200)
            self.assertEqual(preview["session_number"], 1)
            self.assertEqual(preview["skipped_deferred_count"], 1)
            self.assertEqual(preview["target_thread_ids"], [t2["id"]])
            self.assertIn("Delhi — Naukri", preview["opening_hook"])

            # Cross-profile isolation on HTTP endpoints
            st, list_b, _ = _http_json(f"{base}/profiles/{pid_b}/memory")
            self.assertEqual(st, 200)
            self.assertEqual(list_b["items"], [])

            st, cross_patch, _ = _http_json(
                f"{base}/profiles/{pid_b}/memory/{t2['id']}",
                method="PATCH",
                payload={"status": "resolved"},
            )
            self.assertEqual(st, 404)
            self.assertEqual(cross_patch["error"]["code"], "MEMORY_NOT_FOUND")

            st, cross_del, _ = _http_json(
                f"{base}/profiles/{pid_b}/memory/{t2['id']}",
                method="DELETE",
            )
            self.assertEqual(st, 404)

            # Delete t1 on Profile A -> 204, then 404
            st, _, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory/{t1['id']}",
                method="DELETE",
            )
            self.assertEqual(st, 204)

            st, missing_after, _ = _http_json(
                f"{base}/profiles/{pid_a}/memory/{t1['id']}",
                method="PATCH",
                payload={"status": "active"},
            )
            self.assertEqual(st, 404)

            # Unknown profile -> 404
            st, no_prof, _ = _http_json(
                f"{base}/profiles/nonexistent-id/next-session-preview"
            )
            self.assertEqual(st, 404)
            self.assertEqual(no_prof["error"]["code"], "PROFILE_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
