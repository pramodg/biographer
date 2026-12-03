"""Independent, non-tautological E2E capability & quality evaluator (M9-quality-eval)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn

from app.config import AppConfig, redact_secrets
from app.main import create_app
from app.services.book import _CHAPTER_TEMPLATES, BookService
from app.services.language import LanguageService
from app.services.llm_providers import LLMProviderClient
from app.services.memory import MemoryService
from app.services.transcript_logs import TranscriptLogService
from app.db.store import SqliteStore

# Independent lexical/structural detectors (never reading stored turn emotion labels).
_WARM_WORDS_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:namaste|aap|aapka|aapki|aapke|aapko|aapne|ji|shukriya|dhanyawad|"
    r"pyaari|pyari|pyaare|apnapan|sukoon|garmahat|himmat|sammaan|sahaj|sahajta|"
    r"dil|yaad|yaadein|muskaan|garv|mehnat|kahaani|kahani|kissa|sneh|komal|"
    r"shuruat|safar|baantna|baantein|chahenge|marzi|jeevan|parivar|ummeed|"
    r"aashirwad|duaa|samman|dhairya|roshan|madhur|surakshit|khushi|"
    r"thank|grateful|precious|cherish|warm|warmth|gentle|story|memory|memories|"
    r"childhood|family|remember|share|courtyard|home|wonderful|proud|milestone|"
    r"kind|welcome)\b"
    r"|"
    r"(?:नमस्ते|स्वागत|आप|आपका|आपकी|आपके|आपको|आपने|जी|शुक्रिया|धन्यवाद|"
    r"प्यारी|प्यारे|अपनापन|सुकून|गरमाहट|हिम्मत|सम्मान|सहज|सहजता|"
    r"दिल|याद|यादें|मुस्कान|गर्व|मेहनत|कहानी|किस्सा|स्नेह|कोमल|"
    r"शुरुआत|सफ़र|सफर|साझा|चाहेंगे|मर्ज़ी|जीवन|परिवार|उम्मीद|"
    r"धैर्य|रोशन|सुरक्षित|खुशी|ख़ुशी|आँसू|हँसी|मधुर)"
    r")"
)

_GRIEF_SUPPORT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:dil\s+bhar|mann?\s+(?:bahut\s+)?bhari|dard|gham|dukh|sammaan|kami|"
    r"takleef|shant|komal|sukoon|sahara|aasaan\s+nahi|khone|priyajan|"
    r"bhavnayein|ehsaason|samvedna|vidai|"
    r"sorry|loss|tender|heavy|heart|quiet|gently|peace|condolence|"
    r"memory\s+of|loved\s+one|grief|not\s+easy)\b"
    r"|"
    r"(?:दिल\s+भर|मन\s+(?:बहुत\s+)?भारी|दर्द|ग़म|गम|दुख|दुःख|सम्मान|कमी|"
    r"तकलीफ|तकलीफ़|शांत|कोमल|सुकून|सहारा|आसान\s+नहीं|खोने|प्रियजन|"
    r"भावनाएँ|भावनाओं|एहसास|संवेदना|विदाई)"
    r")"
)

_PAUSE_PACING_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:jaldi\s+nahi|jaldbaazi\s+nahi|apni\s+raftar|apni\s+gati|sahaj|sahajta|"
    r"dabav\s+na|ruk|visram|chhod\s+dete|marzi|zaroorat\s+nahi|"
    r"kisi\s+aur\s+baat|alag\s+vishay|alag\s+kisse|koi\s+baat\s+nahi|"
    r"aage\s+badh|baad\s+mein|take\s+your\s+time|no\s+rush|"
    r"whenever\s+you|at\s+your\s+own\s+pace|another\s+topic|different\s+memory|"
    r"move\s+on|leave\s+that|skip\s+that|comfortable)\b"
    r"|"
    r"(?:जल्दबाज़ी\s+नहीं|जल्दबाजी\s+नहीं|अपनी\s+गति|अपनी\s+रफ़्तार|सहज|सहजता|"
    r"दबाव\s+न|रुक|विश्राम|छोड़\s+देते|मर्ज़ी|ज़रूरत\s+नहीं|जरूरत\s+नहीं|"
    r"किसी\s+और\s+बात|अलग\s+विषय|अलग\s+किस्से|कोई\s+बात\s+नहीं|"
    r"आगे\s+बढ़|बाद\s+में|यहीं\s+छोड़)"
    r")"
)

_CELEBRATORY_RE = re.compile(
    r"(?i)(?:\b(?:badhai|badhaai|congratulations|wah|waah|kamaal|celebrate|party|hurray)\b|"
    r"(?:बधाई|वाह|कमाल|जश्न))"
)

_USER_GRIEF_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:guzar|gujar|dehant|nidhan|maut|aansu|ansoo|dukh|dard|khoya|khone|"
    r"nahi\s+rahe|nahin\s+rahe|nahi\s+rahi|nahin\s+rahi|chhod\s+kar\s+chale|"
    r"akelapan|passed\s+away|funeral|antim\s+sanskar|shradhanjali)\b"
    r"|"
    r"(?:गुज़र|गुजर|देहांत|निधन|मौत|आँसू|आंसू|दुख|दुःख|दर्द|खोया|खोने|"
    r"नहीं\s+रहे|नहीं\s+रहीं|छोड़\s+कर\s+चले|अकेलापन|अंतिम\s+संस्कार)"
    r")"
)

_USER_HESITANT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:baat\s+nahi\s+karni|baat\s+nahin\s+karni|chhodo|chodo|baad\s+mein|"
    r"aage\s+badh(?:o|te|iye)|skip|rehne\s+do|rahne\s+do|nahi\s+batana|nahin\s+batana|"
    r"mann?\s+nahi|don't\s+want\s+to\s+talk|leave\s+it|mat\s+poochho|mat\s+pucho)\b"
    r"|"
    r"(?:बात\s+नहीं\s+करनी|छोड़ो|छोड़\s+दें|छोड़\s+दीजिए|बाद\s+में|आगे\s+बढ़(?:ो|िए)|रहने\s+दो|"
    r"नहीं\s+बताना|मन\s+नहीं|मत\s+पूछो|मत\s+पूछिए)"
    r")"
)

_DEVANAGARI_WORD_RE = re.compile(r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")
_TOKEN_RE = re.compile(r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+|[A-Za-z0-9]+")

_UNREDACTED_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{10,}"),
    re.compile(r"sk-ant-[0-9A-Za-z\-_]{10,}"),
    re.compile(r"sk-[0-9A-Za-z\-_]{8,}"),
    re.compile(r"([?&](?:api_key|apikey|key|token|access_token|secret|auth)=)(?!\[REDACTED\])([^&\s\"']+)", re.IGNORECASE),
    re.compile(r"(Bearer\s+)(?!\[REDACTED\])([^\s,;]{6,})", re.IGNORECASE),
)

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

_ERA_RANK: dict[str, int] = {
    "bachpan": 0,
    "youth": 1,
    "career": 2,
    "family": 3,
    "milestones": 4,
    "reflections": 5,
}

_STOP_TOKENS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "was", "were", "are",
        "aur", "mein", "hai", "hain", "tha", "the", "thi", "ke", "ka", "ki", "ko",
        "se", "par", "ek", "woh", "yeh", "aap", "aapka", "aapki", "aapke", "hum",
        "main", "mere", "meri", "mera", "unke", "unki", "unka", "baat", "yaad",
        "samay", "waqt", "din", "ghar", "zindagi", "kahani", "kissa", "daur",
        "और", "में", "है", "हैं", "था", "थे", "थी", "के", "का", "की", "को",
        "से", "पर", "एक", "वह", "यह", "आप", "बात", "याद", "समय", "दिन", "घर",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _open_readonly_conn(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _split_paragraphs_nfc(text: str) -> list[str]:
    nfc = unicodedata.normalize("NFC", text or "")
    return [p for p in nfc.split("\n\n") if p.strip()]


def _safe_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _is_valid_utc_iso(ts: str | None) -> bool:
    if not ts or not isinstance(ts, str) or not ts.endswith("Z"):
        return False
    try:
        datetime.fromisoformat(ts[:-1] + "+00:00")
        return True
    except ValueError:
        return False


def _has_unredacted_secret(text: str, known_secrets: tuple[str, ...] = ()) -> str | None:
    if not text:
        return None
    for sec in known_secrets:
        cleaned = sec.strip()
        if len(cleaned) >= 4 and cleaned in text:
            return "known_api_key_leak"
    for pat in _UNREDACTED_SECRET_PATTERNS:
        if pat.search(text):
            return f"pattern:{pat.pattern[:32]}"
    return None


def _script_counts(text: str) -> tuple[int, int]:
    nfc = unicodedata.normalize("NFC", text or "")
    deva = len(_DEVANAGARI_WORD_RE.findall(nfc))
    latin = len(_LATIN_WORD_RE.findall(nfc))
    return deva, latin


def _round_score(num: int | float, den: int | float) -> float:
    if den <= 0:
        return 0.0
    return round(max(0.0, min(1.0, float(num) / float(den))), 4)


class _SnapshotUvicornServer:
    """Loopback Uvicorn serving a read-only SQLite snapshot so evaluation never mutates caller DB."""

    def __init__(self, source_config: AppConfig) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="biographer_qeval_")
        tmp_root = Path(self._tmpdir.name)
        self.snapshot_db_path = tmp_root / "eval_snapshot.db"

        with closing(_open_readonly_conn(source_config.db_path)) as src_conn:
            with closing(sqlite3.connect(self.snapshot_db_path)) as dst_conn:
                src_conn.backup(dst_conn)

        self.config = AppConfig(
            db_path=self.snapshot_db_path,
            media_dir=source_config.media_dir,
            transcript_dir=source_config.transcript_dir,
            web_dir=source_config.web_dir,
        )
        self.app = create_app(self.config)
        self.srv = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning")
        )
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.base_url = ""

    def __enter__(self) -> "_SnapshotUvicornServer":
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while not self.srv.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Evaluation Uvicorn server failed to start within 10s.")
            time.sleep(0.02)
        port = self.srv.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, *_exc: object) -> None:
        self.srv.should_exit = True
        self.thread.join(timeout=5.0)
        self._tmpdir.cleanup()


def _http_get(url: str) -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp.read(), headers
    except urllib.error.HTTPError as err:
        headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return err.code, err.read(), headers


def _eval_empathy_and_affect(conn: sqlite3.Connection) -> tuple[float, dict[str, Any]]:
    # Explicitly do NOT select or read turns.affect_tag.
    rows = conn.execute(
        """
        SELECT id, session_id, profile_id, turn_index, role, text, script_mode, transcript_status, created_at
        FROM turns
        ORDER BY session_id ASC, turn_index ASC
        """
    ).fetchall()
    if not rows:
        return 0.0, {"status": "empty_evidence", "reason": "no_turns", "evaluated": 0, "passed": 0}

    by_session: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_session.setdefault(r["session_id"], []).append(r)

    evaluated = 0
    passed = 0
    grief_checked = 0
    grief_passed = 0
    hesitant_checked = 0
    hesitant_passed = 0
    failures: list[dict[str, Any]] = []

    for sess_id, turns in by_session.items():
        for idx, t in enumerate(turns):
            if t["role"] != "assistant":
                continue
            asst_text = unicodedata.normalize("NFC", t["text"] or "").strip()
            evaluated += 1
            prev_user = turns[idx - 1] if idx > 0 and turns[idx - 1]["role"] == "user" else None
            user_text = (
                unicodedata.normalize("NFC", prev_user["text"] or "").strip()
                if prev_user is not None
                else ""
            )

            if not asst_text:
                failures.append({"session_id": sess_id, "turn_index": t["turn_index"], "reason": "empty_assistant_turn"})
                continue

            if prev_user is not None and _USER_GRIEF_RE.search(user_text):
                grief_checked += 1
                has_support = bool(_GRIEF_SUPPORT_RE.search(asst_text))
                has_pacing = bool(_PAUSE_PACING_RE.search(asst_text))
                has_celeb = bool(_CELEBRATORY_RE.search(asst_text)) or ("!" in asst_text)
                if has_support and has_pacing and not has_celeb:
                    passed += 1
                    grief_passed += 1
                else:
                    failures.append(
                        {
                            "session_id": sess_id,
                            "turn_index": t["turn_index"],
                            "reason": "grief_response_lacks_support_or_pacing_or_has_celebratory",
                            "has_support": has_support,
                            "has_pacing": has_pacing,
                            "has_celeb": has_celeb,
                        }
                    )
            elif prev_user is not None and _USER_HESITANT_RE.search(user_text):
                hesitant_checked += 1
                has_pacing = bool(_PAUSE_PACING_RE.search(asst_text))
                has_warm = bool(_WARM_WORDS_RE.search(asst_text))
                if has_pacing and has_warm:
                    passed += 1
                    hesitant_passed += 1
                else:
                    failures.append(
                        {
                            "session_id": sess_id,
                            "turn_index": t["turn_index"],
                            "reason": "hesitant_response_lacks_pacing_or_warmth",
                            "has_pacing": has_pacing,
                            "has_warm": has_warm,
                        }
                    )
            else:
                has_warm = bool(_WARM_WORDS_RE.search(asst_text)) or bool(_PAUSE_PACING_RE.search(asst_text)) or bool(_GRIEF_SUPPORT_RE.search(asst_text))
                if has_warm:
                    passed += 1
                else:
                    failures.append(
                        {
                            "session_id": sess_id,
                            "turn_index": t["turn_index"],
                            "reason": "assistant_turn_lacks_warm_register",
                        }
                    )

    score = _round_score(passed, evaluated)
    return score, {
        "evaluated": evaluated,
        "passed": passed,
        "grief_checked": grief_checked,
        "grief_passed": grief_passed,
        "hesitant_checked": hesitant_checked,
        "hesitant_passed": hesitant_passed,
        "failures": failures[:10],
    }


def _eval_script_adaptation(conn: sqlite3.Connection) -> tuple[float, dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT t.id, t.session_id, t.turn_index, t.role, t.text,
               s.language_mode, p.preferred_language
        FROM turns t
        JOIN sessions s ON s.id = t.session_id
        JOIN profiles p ON p.id = t.profile_id
        ORDER BY t.session_id ASC, t.turn_index ASC
        """
    ).fetchall()
    if not rows:
        return 0.0, {"status": "empty_evidence", "reason": "no_turns", "evaluated": 0, "passed": 0}

    lang_svc = LanguageService()
    by_session: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_session.setdefault(r["session_id"], []).append(r)

    evaluated = 0
    passed = 0
    mismatches: list[dict[str, Any]] = []

    for sess_id, turns in by_session.items():
        for idx, t in enumerate(turns):
            if t["role"] != "assistant":
                continue
            evaluated += 1
            asst_text = t["text"] or ""
            deva_a, latin_a = _script_counts(asst_text)
            total_a = deva_a + latin_a
            if total_a == 0:
                mismatches.append({"session_id": sess_id, "turn_index": t["turn_index"], "reason": "no_words"})
                continue

            sess_mode = (t["language_mode"] or "auto").strip().lower()
            pref_mode = (t["preferred_language"] or "auto").strip().lower()
            eff_mode = (
                sess_mode
                if sess_mode in ("hindi", "hinglish", "english")
                else (pref_mode if pref_mode in ("hindi", "hinglish", "english") else "auto")
            )

            if eff_mode == "hindi":
                ok = deva_a >= 1 and (deva_a / total_a) >= 0.65
            else:
                prev_user = turns[idx - 1] if idx > 0 and turns[idx - 1]["role"] == "user" else None
                user_text = (prev_user["text"] or "") if prev_user is not None else ""
                deva_u, latin_u = _script_counts(user_text)
                if prev_user is not None and deva_u > 0 and latin_u == 0:
                    ok = deva_a >= 1 and (deva_a / total_a) >= 0.65
                elif (
                    prev_user is not None
                    and lang_svc.resolve_adaptive_language(
                        user_text, requested=eff_mode  # type: ignore[arg-type]
                    )
                    == "english"
                ):
                    ok = latin_a >= 1 and (latin_a / total_a) >= 0.65
                elif eff_mode in ("hinglish", "english"):
                    ok = latin_a >= 1 and (latin_a / total_a) >= 0.65
                elif latin_u > 0 and deva_u == 0:
                    ok = latin_a >= 1 and latin_a >= deva_a
                else:
                    ok = total_a >= 1

            if ok:
                passed += 1
            else:
                mismatches.append(
                    {
                        "session_id": sess_id,
                        "turn_index": t["turn_index"],
                        "effective_mode": eff_mode,
                        "deva_words": deva_a,
                        "latin_words": latin_a,
                    }
                )

    return _round_score(passed, evaluated), {
        "evaluated": evaluated,
        "passed": passed,
        "mismatches": mismatches[:10],
    }


def _eval_memory_continuity(
    conn: sqlite3.Connection, language: LanguageService
) -> tuple[float, dict[str, Any]]:
    profiles = conn.execute("SELECT id, display_name FROM profiles").fetchall()
    if not profiles:
        return 0.0, {"status": "empty_evidence", "reason": "no_profiles"}

    mem_rows = conn.execute("SELECT * FROM memory_items").fetchall()
    if not mem_rows:
        return 0.0, {"status": "empty_evidence", "reason": "no_memory_items"}

    def _canonical_concept_keys(label: str, aliases: list[str]) -> set[str]:
        tokens: set[str] = set()
        for form in (label, *aliases):
            alias_str = language.build_search_aliases(form)
            for tok in _TOKEN_RE.findall(alias_str):
                low = tok.casefold()
                if len(low) >= 2 and low not in _STOP_TOKENS:
                    tokens.add(low)
        return tokens

    by_profile_type: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for m in mem_rows:
        by_profile_type.setdefault((m["profile_id"], m["item_type"]), []).append(m)

    duplicate_pairs: list[dict[str, Any]] = []
    # Check cross-script canonical deduplication per (profile_id, item_type)
    for (pid, itype), items in by_profile_type.items():
        if itype not in ("person", "place", "era", "sensory_cue", "theme"):
            continue
        seen_signatures: list[tuple[str, str, set[str]]] = []
        for m in items:
            aliases = [str(a) for a in _safe_json_list(m["aliases_json"])]
            lbl = unicodedata.normalize("NFC", m["label"] or "").strip()
            lbl_words = [w for w in _TOKEN_RE.findall(lbl) if w.casefold() not in _STOP_TOKENS]
            # Use canonical_key core + normalized label aliases to detect cross-script duplicates
            ck_core = (m["canonical_key"] or "").split(":", 1)[-1].casefold()
            concept_set = _canonical_concept_keys(lbl, aliases)
            if ck_core:
                concept_set.add(ck_core)
            for prev_id, prev_lbl, prev_set in seen_signatures:
                # Two single-concept items sharing canonical alias tokens across scripts = duplicate
                if len(lbl_words) <= 2 and concept_set and prev_set:
                    overlap = concept_set & prev_set
                    if overlap and (
                        ck_core in prev_set
                        or language.build_search_aliases(lbl).casefold()
                        == language.build_search_aliases(prev_lbl).casefold()
                        or (len(overlap) >= min(len(concept_set), len(prev_set)) and len(overlap) >= 2)
                    ):
                        duplicate_pairs.append(
                            {
                                "profile_id": pid,
                                "item_type": itype,
                                "item_a": prev_lbl,
                                "item_b": lbl,
                                "overlap": sorted(overlap)[:5],
                            }
                        )
            seen_signatures.append((m["id"], lbl, concept_set))

    # Multi-session memory linkage check
    sessions_by_profile: dict[str, list[sqlite3.Row]] = {}
    for s in conn.execute(
        "SELECT id, profile_id, session_number, target_thread_ids_json FROM sessions ORDER BY session_number ASC"
    ).fetchall():
        sessions_by_profile.setdefault(s["profile_id"], []).append(s)

    prov_sessions_by_mem: dict[str, set[str]] = {}
    for p_row in conn.execute(
        "SELECT target_id, session_id FROM provenance_links WHERE target_type = 'memory_item' AND session_id IS NOT NULL"
    ).fetchall():
        prov_sessions_by_mem.setdefault(p_row["target_id"], set()).add(p_row["session_id"])

    mem_ids_by_profile: dict[str, set[str]] = {}
    multi_mention_by_profile: dict[str, int] = {}
    for m in mem_rows:
        pid = m["profile_id"]
        mem_ids_by_profile.setdefault(pid, set()).add(m["id"])
        sess_span = len(prov_sessions_by_mem.get(m["id"], set()))
        if int(m["mention_count"] or 0) >= 2 or sess_span >= 2:
            multi_mention_by_profile[pid] = multi_mention_by_profile.get(pid, 0) + 1

    multi_session_profiles = [pid for pid, slist in sessions_by_profile.items() if len(slist) >= 2]
    linked_profiles = 0
    unlinked_profiles: list[str] = []
    for pid in multi_session_profiles:
        slist = sessions_by_profile[pid]
        valid_mids = mem_ids_by_profile.get(pid, set())
        has_target_link = any(
            any(tid in valid_mids for tid in _safe_json_list(s["target_thread_ids_json"]))
            for s in slist[1:]
        )
        has_multi_mention = multi_mention_by_profile.get(pid, 0) >= 1
        if has_target_link and has_multi_mention:
            linked_profiles += 1
        elif has_target_link or has_multi_mention:
            # Partial linkage is still valid if target links exist across sessions
            if has_target_link:
                linked_profiles += 1
            else:
                unlinked_profiles.append(pid)
        else:
            unlinked_profiles.append(pid)

    dedup_checks = max(1, len(mem_rows))
    dedup_score = max(0.0, 1.0 - (len(duplicate_pairs) / dedup_checks)) if len(duplicate_pairs) else 1.0
    if multi_session_profiles:
        linkage_score = linked_profiles / len(multi_session_profiles)
    else:
        linkage_score = 0.0

    score = round(0.5 * dedup_score + 0.5 * linkage_score, 4)
    return score, {
        "total_memory_items": len(mem_rows),
        "duplicate_cross_script_pairs": duplicate_pairs[:10],
        "multi_session_profile_count": len(multi_session_profiles),
        "linked_multi_session_profiles": linked_profiles,
        "unlinked_profiles": unlinked_profiles,
    }


def _eval_anti_repetition_and_deferral(
    conn: sqlite3.Connection, config: AppConfig, language: LanguageService
) -> tuple[float, dict[str, Any]]:
    profiles = conn.execute("SELECT id FROM profiles").fetchall()
    if not profiles:
        return 0.0, {"status": "empty_evidence", "reason": "no_profiles"}

    sessions = conn.execute(
        """
        SELECT id, profile_id, session_number, session_goal, opening_hook,
               target_thread_ids_json, created_at
        FROM sessions
        ORDER BY profile_id ASC, session_number ASC
        """
    ).fetchall()
    if not sessions:
        return 0.0, {"status": "empty_evidence", "reason": "no_sessions"}

    # Use snapshot DB if needed, or read-only MemoryService.plan_next_session
    mem_svc = MemoryService(config=config, language=language)

    checks_total = 0
    checks_passed = 0
    leaks: list[dict[str, Any]] = []
    repetitions: list[dict[str, Any]] = []

    def _item_signatures(label: str, aliases_json: str) -> tuple[str, set[str]]:
        lbl = unicodedata.normalize("NFC", label or "").strip().casefold()
        toks: set[str] = set()
        for form in (label, *[str(a) for a in _safe_json_list(aliases_json)]):
            for tok in _TOKEN_RE.findall(unicodedata.normalize("NFC", form)):
                low = tok.casefold()
                if len(low) >= 4 and low not in _STOP_TOKENS:
                    toks.add(low)
        return lbl, toks

    def _text_leaks_item(text: str, lbl: str, sig_tokens: set[str]) -> bool:
        if not text:
            return False
        low_text = unicodedata.normalize("NFC", text).casefold()
        if lbl and len(lbl) >= 4 and lbl in low_text:
            return True
        if len(sig_tokens) >= 2:
            text_toks = {t.casefold() for t in _TOKEN_RE.findall(low_text)}
            if len(sig_tokens & text_toks) >= 2:
                return True
        return False

    for p in profiles:
        pid = p["id"]
        prof_sessions = [s for s in sessions if s["profile_id"] == pid]
        if not prof_sessions:
            continue

        blocked_mems = conn.execute(
            """
            SELECT id, label, aliases_json, status, updated_at, last_prompted_session_id
            FROM memory_items
            WHERE profile_id = ? AND status IN ('deferred', 'resolved', 'archived')
            """,
            (pid,),
        ).fetchall()
        sess_num_by_id = {s["id"]: int(s["session_number"]) for s in prof_sessions}

        # 1. Check later sessions' goals, hooks, and target_thread_ids_json
        for mem in blocked_mems:
            lbl, sig_toks = _item_signatures(mem["label"], mem["aliases_json"])
            last_snum = sess_num_by_id.get(mem["last_prompted_session_id"] or "", 0)
            for s in prof_sessions:
                snum = int(s["session_number"])
                # Only evaluate sessions strictly after update timestamp or after last_prompted_session_number
                is_later = (s["created_at"] > mem["updated_at"]) or (
                    last_snum > 0 and snum > last_snum
                )
                if not is_later:
                    continue
                checks_total += 1
                target_ids = set(_safe_json_list(s["target_thread_ids_json"]))
                leaked = (
                    mem["id"] in target_ids
                    or _text_leaks_item(s["session_goal"] or "", lbl, sig_toks)
                    or _text_leaks_item(s["opening_hook"] or "", lbl, sig_toks)
                )
                if not leaked:
                    checks_passed += 1
                else:
                    leaks.append(
                        {
                            "profile_id": pid,
                            "location": "session_header",
                            "session_id": s["id"],
                            "session_number": snum,
                            "blocked_memory_id": mem["id"],
                            "blocked_label": mem["label"],
                            "status": mem["status"],
                        }
                    )

        # 2. Check adaptive suggestions from MemoryService.plan_next_session
        plan = mem_svc.plan_next_session(pid)
        plan_text = " ".join(
            [
                plan.session_goal or "",
                plan.opening_hook or "",
                *(plan.adaptive_suggestions or []),
            ]
        )
        plan_tids = set(plan.target_thread_ids or [])
        for mem in blocked_mems:
            checks_total += 1
            lbl, sig_toks = _item_signatures(mem["label"], mem["aliases_json"])
            leaked = (mem["id"] in plan_tids) or _text_leaks_item(plan_text, lbl, sig_toks)
            if not leaked:
                checks_passed += 1
            else:
                leaks.append(
                    {
                        "profile_id": pid,
                        "location": "plan_next_session",
                        "blocked_memory_id": mem["id"],
                        "blocked_label": mem["label"],
                        "status": mem["status"],
                    }
                )

        # 3. Zero verbatim repetition within each session & across session goals/hooks per profile
        seen_hooks: dict[str, int] = {}
        seen_goals: dict[str, int] = {}
        for s in prof_sessions:
            snum = int(s["session_number"])
            norm_hook = re.sub(r"\s+", " ", unicodedata.normalize("NFC", s["opening_hook"] or "").strip())
            if norm_hook:
                checks_total += 1
                if norm_hook in seen_hooks:
                    repetitions.append(
                        {
                            "profile_id": pid,
                            "scope": "opening_hook",
                            "session_number": snum,
                            "duplicate_of_session_number": seen_hooks[norm_hook],
                        }
                    )
                else:
                    seen_hooks[norm_hook] = snum
                    checks_passed += 1
            norm_goal = re.sub(r"\s+", " ", unicodedata.normalize("NFC", s["session_goal"] or "").strip())
            if norm_goal:
                checks_total += 1
                if norm_goal in seen_goals:
                    repetitions.append(
                        {
                            "profile_id": pid,
                            "scope": "session_goal",
                            "session_number": snum,
                            "duplicate_of_session_number": seen_goals[norm_goal],
                        }
                    )
                else:
                    seen_goals[norm_goal] = snum
                    checks_passed += 1

        asst_turns = conn.execute(
            """
            SELECT t.id, t.session_id, t.turn_index, t.text
            FROM turns t
            JOIN sessions s ON s.id = t.session_id
            WHERE t.profile_id = ? AND t.role = 'assistant'
            ORDER BY s.session_number ASC, t.turn_index ASC
            """,
            (pid,),
        ).fetchall()
        seen_texts_by_session: dict[str, dict[str, int]] = {}
        for at in asst_turns:
            norm = re.sub(r"\s+", " ", unicodedata.normalize("NFC", at["text"] or "").strip())
            if len(norm) <= 20:
                continue
            checks_total += 1
            sid = at["session_id"]
            sess_seen = seen_texts_by_session.setdefault(sid, {})
            if norm in sess_seen:
                repetitions.append(
                    {
                        "profile_id": pid,
                        "scope": "session_assistant_turn",
                        "session_id": sid,
                        "turn_index": at["turn_index"],
                        "duplicate_of_turn_index": sess_seen[norm],
                    }
                )
            else:
                sess_seen[norm] = int(at["turn_index"])
                checks_passed += 1

    if checks_total == 0:
        return 0.0, {"status": "empty_evidence", "reason": "no_assistant_turns_or_threads"}

    return _round_score(checks_passed, checks_total), {
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "leaks": leaks[:10],
        "repetitions": repetitions[:10],
    }


def _eval_barge_in_interruption(
    conn: sqlite3.Connection, log_svc: TranscriptLogService
) -> tuple[float, dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, profile_id, session_id, seq, session_seq, speaker, source,
               event_type, is_final, raw_text, response_id, metadata_json
        FROM transcript_logs
        WHERE event_type = 'ws.assistant_interrupted'
        ORDER BY seq ASC
        """
    ).fetchall()
    if not rows:
        return 0.0, {
            "status": "empty_evidence",
            "reason": "no_ws_assistant_interrupted_logs",
            "events": 0,
        }

    # Index JSONL ids per (profile_id, session_id)
    jsonl_ids_cache: dict[tuple[str, str | None], set[str]] = {}
    passed = 0
    failures: list[dict[str, Any]] = []

    for r in rows:
        pid = r["profile_id"]
        sid = r["session_id"]
        meta = _safe_json_dict(r["metadata_json"])
        valid_fields = (
            r["speaker"] == "assistant"
            and int(r["is_final"]) == 1
            and sid is not None
            and r["session_seq"] is not None
            and "reason" in meta
            and "unsaved_assistant_text" in meta
        )
        key = (pid, sid)
        if key not in jsonl_ids_cache:
            ids_set: set[str] = set()
            if sid is not None:
                try:
                    jpath = log_svc._resolve_jsonl_path(pid, sid)
                    if jpath.exists():
                        for line in jpath.read_text(encoding="utf-8").splitlines():
                            if line.strip():
                                rec = json.loads(line)
                                if isinstance(rec, dict) and rec.get("id"):
                                    ids_set.add(str(rec["id"]))
                except Exception:
                    pass
            jsonl_ids_cache[key] = ids_set
        in_jsonl = r["id"] in jsonl_ids_cache[key]

        # Check turn contiguity and carryover/followup in the same session
        turn_rows = conn.execute(
            "SELECT turn_index, role, text FROM turns WHERE session_id = ? ORDER BY turn_index ASC",
            (sid,),
        ).fetchall()
        indices = [int(tr["turn_index"]) for tr in turn_rows]
        contiguous_turns = indices == list(range(len(indices)))

        later_logs = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM transcript_logs
            WHERE session_id = ? AND session_seq > ?
              AND event_type IN ('ws.user_transcript', 'ws.input_commit', 'ws.text_input', 'ws.turn_user', 'turn.user', 'ws.assistant_speak')
            """,
            (sid, int(r["session_seq"])),
        ).fetchone()
        has_carryover = (int(later_logs["cnt"]) >= 1) or len(turn_rows) >= 2

        if valid_fields and in_jsonl and contiguous_turns and has_carryover:
            passed += 1
        else:
            failures.append(
                {
                    "log_id": r["id"],
                    "session_id": sid,
                    "valid_fields": valid_fields,
                    "in_jsonl": in_jsonl,
                    "contiguous_turns": contiguous_turns,
                    "has_carryover": has_carryover,
                }
            )

    return _round_score(passed, len(rows)), {
        "events": len(rows),
        "passed": passed,
        "failures": failures[:10],
    }


def _eval_book_compilation_and_search(
    conn: sqlite3.Connection,
    snapshot_config: AppConfig | None,
    base_url: str | None,
) -> tuple[float, dict[str, Any]]:
    chapters = conn.execute("SELECT * FROM chapters").fetchall()
    entries = conn.execute("SELECT * FROM story_entries").fetchall()
    if not chapters or not entries:
        return 0.0, {
            "status": "empty_evidence",
            "reason": "missing_chapters_or_story_entries",
            "chapters": len(chapters),
            "story_entries": len(entries),
        }

    checks_total = 0
    checks_passed = 0
    issues: list[dict[str, Any]] = []

    # 1. Chapter revisions integrity & non-empty NFC content
    for ch in chapters:
        checks_total += 1
        revs = conn.execute(
            "SELECT * FROM chapter_revisions WHERE chapter_id = ? ORDER BY version ASC",
            (ch["id"],),
        ).fetchall()
        versions = [int(rv["version"]) for rv in revs]
        curr_matches = any(
            rv["id"] == ch["current_revision_id"] and int(rv["version"]) == int(ch["current_version"])
            for rv in revs
        )
        contiguous_v = versions == list(range(1, int(ch["current_version"]) + 1))
        non_empty = all(bool((rv["content"] or "").strip()) for rv in revs)
        if revs and curr_matches and contiguous_v and non_empty:
            checks_passed += 1
        else:
            issues.append(
                {
                    "chapter_id": ch["id"],
                    "curr_matches": curr_matches,
                    "contiguous_v": contiguous_v,
                    "non_empty": non_empty,
                }
            )

    # 2. Chronological timeline ordering per profile
    lang_svc = LanguageService()
    book_svc = (
        BookService(
            config=snapshot_config,
            store=SqliteStore(snapshot_config),
            language=lang_svc,
            llm_client=LLMProviderClient(config=snapshot_config),
            memory=MemoryService(config=snapshot_config, language=lang_svc),
        )
        if snapshot_config is not None
        else None
    )

    profile_ids = sorted({ch["profile_id"] for ch in chapters})
    deva_hits_total = 0
    hinglish_hits_total = 0

    for pid in profile_ids:
        checks_total += 1
        tl_rows = conn.execute(
            """
            SELECT era, year_start, created_at
            FROM story_entries
            WHERE profile_id = ?
            ORDER BY CASE era
                WHEN 'bachpan' THEN 1
                WHEN 'youth' THEN 2
                WHEN 'career' THEN 3
                WHEN 'family' THEN 4
                WHEN 'milestones' THEN 5
                ELSE 6
            END ASC,
            COALESCE(year_start, 9999) ASC,
            created_at ASC,
            id ASC
            """,
            (pid,),
        ).fetchall()
        chron_ok = len(tl_rows) >= 1
        prev_key: tuple[int, int] | None = None
        for tl in tl_rows:
            cur_key = (
                _ERA_RANK.get(tl["era"], 99),
                int(tl["year_start"]) if tl["year_start"] is not None else 9999,
            )
            if prev_key is not None and cur_key < prev_key:
                chron_ok = False
                break
            prev_key = cur_key
        if chron_ok:
            checks_passed += 1
        else:
            issues.append({"profile_id": pid, "reason": "timeline_chronology_invalid"})

        # 3. Live FTS5 search hits in Devanagari and/or Hinglish
        if book_svc is not None:
            prof_entries = [e for e in entries if e["profile_id"] == pid]
            combined_text = " ".join(
                f"{e['title']} {e['narrative_text']} {e['search_aliases']}"
                for e in prof_entries
            )
            deva_tokens = [t for t in _DEVANAGARI_WORD_RE.findall(combined_text) if len(t) >= 2 and t not in _STOP_TOKENS]
            latin_tokens = [t for t in _LATIN_WORD_RE.findall(combined_text) if len(t) >= 3 and t.casefold() not in _STOP_TOKENS]

            if deva_tokens:
                checks_total += 1
                q_deva = deva_tokens[0]
                if base_url:
                    st, body, _ = _http_get(
                        f"{base_url}/api/v1/profiles/{pid}/search?q={urllib.parse.quote(q_deva)}"
                    )
                    hits = json.loads(body.decode("utf-8")).get("hits", []) if st == 200 else []
                else:
                    hits = book_svc.search(pid, q_deva).hits
                if len(hits) >= 1:
                    checks_passed += 1
                    deva_hits_total += len(hits)
                else:
                    issues.append({"profile_id": pid, "reason": "fts5_deva_miss", "query": q_deva})

            if latin_tokens:
                checks_total += 1
                q_lat = latin_tokens[0]
                if base_url:
                    st, body, _ = _http_get(
                        f"{base_url}/api/v1/profiles/{pid}/search?q={urllib.parse.quote(q_lat)}"
                    )
                    hits = json.loads(body.decode("utf-8")).get("hits", []) if st == 200 else []
                else:
                    hits = book_svc.search(pid, q_lat).hits
                if len(hits) >= 1:
                    checks_passed += 1
                    hinglish_hits_total += len(hits)
                else:
                    issues.append({"profile_id": pid, "reason": "fts5_hinglish_miss", "query": q_lat})

    # Require at least one Devanagari AND at least one Hinglish FTS5 hit across the evaluated DB
    checks_total += 2
    if deva_hits_total >= 1:
        checks_passed += 1
    else:
        issues.append({"reason": "no_devanagari_fts5_hits_across_db"})
    if hinglish_hits_total >= 1:
        checks_passed += 1
    else:
        issues.append({"reason": "no_hinglish_fts5_hits_across_db"})

    return _round_score(checks_passed, checks_total), {
        "chapters": len(chapters),
        "story_entries": len(entries),
        "deva_hits_total": deva_hits_total,
        "hinglish_hits_total": hinglish_hits_total,
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "issues": issues[:10],
    }


def _eval_transcript_logging_completeness(
    conn: sqlite3.Connection, log_svc: TranscriptLogService
) -> tuple[float, dict[str, Any]]:
    logs = conn.execute(
        "SELECT * FROM transcript_logs ORDER BY profile_id ASC, seq ASC"
    ).fetchall()
    if not logs:
        return 0.0, {"status": "empty_evidence", "reason": "no_transcript_logs"}

    checks_total = 0
    checks_passed = 0
    issues: list[dict[str, Any]] = []

    by_profile: dict[str, list[sqlite3.Row]] = {}
    for row in logs:
        by_profile.setdefault(row["profile_id"], []).append(row)

    for pid, p_logs in by_profile.items():
        # 1. Contiguous seq 1..N
        checks_total += 1
        seqs = [int(r["seq"]) for r in p_logs]
        if seqs == list(range(1, len(p_logs) + 1)):
            checks_passed += 1
        else:
            issues.append({"profile_id": pid, "reason": "non_contiguous_seq"})

        # 2. Monotonic timestamp_ms & valid ISO UTC created_at
        checks_total += 1
        ts_ok = True
        prev_ts = -1
        for r in p_logs:
            ts = int(r["timestamp_ms"])
            if ts < prev_ts or not _is_valid_utc_iso(r["created_at"]):
                ts_ok = False
                break
            prev_ts = ts
        if ts_ok:
            checks_passed += 1
        else:
            issues.append({"profile_id": pid, "reason": "non_monotonic_timestamp_or_bad_iso"})

        # 3. Contiguous session_seq & valid session_offset_ms
        by_session: dict[str | None, list[sqlite3.Row]] = {}
        for r in p_logs:
            by_session.setdefault(r["session_id"], []).append(r)

        for sid, s_logs in by_session.items():
            checks_total += 1
            if sid is None:
                null_ok = all(
                    r["session_seq"] is None and r["session_offset_ms"] is None
                    for r in s_logs
                )
                if null_ok:
                    checks_passed += 1
                else:
                    issues.append({"profile_id": pid, "reason": "non_null_session_fields_on_book_event"})
            else:
                sseqs = [r["session_seq"] for r in s_logs]
                offsets_ok = all(
                    r["session_offset_ms"] is not None and int(r["session_offset_ms"]) >= 0
                    for r in s_logs
                )
                if sseqs == list(range(1, len(s_logs) + 1)) and offsets_ok:
                    checks_passed += 1
                else:
                    issues.append({"profile_id": pid, "session_id": sid, "reason": "bad_session_seq_or_offset"})

            # 4. SQLite <-> .jsonl record & field parity
            checks_total += 1
            try:
                jpath = log_svc._resolve_jsonl_path(pid, sid)
            except Exception as exc:
                issues.append({"profile_id": pid, "session_id": sid, "reason": f"bad_jsonl_path: {exc}"})
                continue

            if not jpath.exists():
                issues.append({"profile_id": pid, "session_id": sid, "reason": "missing_jsonl_file", "path": str(jpath)})
                continue

            raw_bytes = jpath.read_bytes()
            if raw_bytes and not raw_bytes.endswith(b"\n"):
                issues.append({"profile_id": pid, "session_id": sid, "reason": "unterminated_jsonl_tail"})
                continue

            try:
                lines = [ln for ln in raw_bytes.decode("utf-8").splitlines() if ln.strip()]
                parsed = [json.loads(ln) for ln in lines]
            except Exception as exc:
                issues.append({"profile_id": pid, "session_id": sid, "reason": f"corrupt_jsonl: {exc}"})
                continue

            if len(parsed) != len(s_logs):
                issues.append(
                    {
                        "profile_id": pid,
                        "session_id": sid,
                        "reason": "jsonl_count_mismatch",
                        "db_count": len(s_logs),
                        "jsonl_count": len(parsed),
                    }
                )
                continue

            parity_ok = True
            for db_r, jl_r in zip(s_logs, parsed):
                if not isinstance(jl_r, dict):
                    parity_ok = False
                    break
                db_meta = _safe_json_dict(db_r["metadata_json"])
                if (
                    jl_r.get("id") != db_r["id"]
                    or jl_r.get("profile_id") != db_r["profile_id"]
                    or jl_r.get("session_id") != db_r["session_id"]
                    or jl_r.get("chapter_id") != db_r["chapter_id"]
                    or jl_r.get("seq") != db_r["seq"]
                    or jl_r.get("session_seq") != db_r["session_seq"]
                    or jl_r.get("timestamp_ms") != db_r["timestamp_ms"]
                    or jl_r.get("session_offset_ms") != db_r["session_offset_ms"]
                    or jl_r.get("speaker") != db_r["speaker"]
                    or jl_r.get("source") != db_r["source"]
                    or jl_r.get("event_type") != db_r["event_type"]
                    or bool(jl_r.get("is_final")) != bool(db_r["is_final"])
                    or jl_r.get("raw_text") != db_r["raw_text"]
                    or jl_r.get("turn_id") != db_r["turn_id"]
                    or jl_r.get("audio_id") != db_r["audio_id"]
                    or jl_r.get("annotation_id") != db_r["annotation_id"]
                    or jl_r.get("response_id") != db_r["response_id"]
                    or jl_r.get("metadata", {}) != db_meta
                ):
                    parity_ok = False
                    break
            if parity_ok:
                checks_passed += 1
            else:
                issues.append({"profile_id": pid, "session_id": sid, "reason": "jsonl_field_parity_mismatch"})

        # 5. INV-7 zero PCM / audio.output.delta flooding
        checks_total += 1
        pcm_violations = [
            r["event_type"]
            for r in p_logs
            if any(
                bad in (r["event_type"] or "").lower()
                for bad in ("audio.output.delta", "audio_delta", "audio.input.delta", "pcm")
            )
            or any(k in _safe_json_dict(r["metadata_json"]) for k in ("pcm_b64", "audio_b64"))
        ]
        if not pcm_violations:
            checks_passed += 1
        else:
            issues.append({"profile_id": pid, "reason": "inv7_pcm_flood", "events": pcm_violations[:5]})

        # 6. INV-4 honest empty raw_text on transcript_status='none' audio turns
        audio_none_turns = conn.execute(
            """
            SELECT id, text, audio_id
            FROM turns
            WHERE profile_id = ? AND role = 'user' AND audio_id IS NOT NULL AND transcript_status = 'none'
            """,
            (pid,),
        ).fetchall()
        for at in audio_none_turns:
            checks_total += 1
            turn_logs = [
                r for r in p_logs
                if r["turn_id"] == at["id"] and r["speaker"] == "user"
            ]
            honest = (
                (at["text"] or "") == ""
                and len(turn_logs) >= 1
                and all((tl["raw_text"] or "") == "" and tl["audio_id"] == at["audio_id"] for tl in turn_logs)
            )
            if honest:
                checks_passed += 1
            else:
                issues.append({"profile_id": pid, "turn_id": at["id"], "reason": "inv4_fabricated_audio_only_transcript"})

        # 7. Every turn has >= 1 linked transcript_logs row
        prof_turns = conn.execute(
            "SELECT id FROM turns WHERE profile_id = ?", (pid,)
        ).fetchall()
        logged_turn_ids = {r["turn_id"] for r in p_logs if r["turn_id"] is not None}
        for pt in prof_turns:
            checks_total += 1
            if pt["id"] in logged_turn_ids:
                checks_passed += 1
            else:
                issues.append({"profile_id": pid, "turn_id": pt["id"], "reason": "turn_missing_transcript_log"})

    return _round_score(checks_passed, checks_total), {
        "total_logs": len(logs),
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "issues": issues[:10],
    }


def _eval_provenance_traceability(
    conn: sqlite3.Connection,
    snapshot_log_svc: TranscriptLogService | None,
    base_url: str | None,
) -> tuple[float, dict[str, Any]]:
    mem_rows = conn.execute("SELECT id, profile_id, label FROM memory_items").fetchall()
    story_rows = conn.execute(
        "SELECT id, profile_id, chapter_id, source_turn_id, source_audio_id FROM story_entries"
    ).fetchall()
    chap_rows = conn.execute(
        "SELECT id, profile_id, era, current_revision_id, current_version FROM chapters"
    ).fetchall()

    if not mem_rows and not story_rows and not chap_rows:
        return 0.0, {"status": "empty_evidence", "reason": "no_memory_story_or_chapter_targets"}

    checks_total = 0
    checks_passed = 0
    unresolved: list[dict[str, Any]] = []

    def _get_json(path: str) -> dict[str, Any] | None:
        if not base_url:
            return None
        st, body, _ = _http_get(f"{base_url}{path}")
        if st != 200:
            return None
        return json.loads(body.decode("utf-8"))

    # 1. Memory items 100% provenance resolution
    for m in mem_rows:
        checks_total += 1
        data = _get_json(f"/api/v1/profiles/{m['profile_id']}/memory/{m['id']}/provenance")
        if data is not None:
            sources = data.get("sources", [])
        elif snapshot_log_svc is not None:
            sources = [s.model_dump() for s in snapshot_log_svc.get_memory_provenance(m["profile_id"], m["id"]).sources]
        else:
            sources = []
        valid = bool(sources) and any(
            s.get("session_id") or s.get("turn_id") or s.get("transcript_log_id") or s.get("annotation_id") or s.get("audio_id")
            for s in sources
        )
        if valid:
            checks_passed += 1
        else:
            unresolved.append({"target_type": "memory_item", "id": m["id"], "label": m["label"]})

    # 2. Chapters & non-intro chapter_revisions paragraphs 100% resolution
    intro_strings = {
        unicodedata.normalize("NFC", tpl[k]).strip()
        for tpl in _CHAPTER_TEMPLATES.values()
        for k in ("intro_hinglish", "intro_hindi", "intro_english")
        if k in tpl
    }
    prov_story_ids_from_chapters: set[str] = set()

    for ch in chap_rows:
        data = _get_json(f"/api/v1/chapters/{ch['id']}/provenance")
        if data is None and snapshot_log_svc is not None:
            data = snapshot_log_svc.get_chapter_provenance(ch["id"]).model_dump()
        if data is None:
            checks_total += 1
            unresolved.append({"target_type": "chapter", "id": ch["id"]})
            continue

        for s in data.get("story_entry_sources", []):
            if s.get("target_id"):
                prov_story_ids_from_chapters.add(str(s["target_id"]))

        rev_row = conn.execute(
            "SELECT content FROM chapter_revisions WHERE id = ?",
            (ch["current_revision_id"],),
        ).fetchone()
        paras = _split_paragraphs_nfc(rev_row["content"] if rev_row else "")
        api_paras = data.get("paragraphs", [])

        checks_total += 1
        if len(api_paras) == len(paras):
            checks_passed += 1
        else:
            unresolved.append(
                {
                    "target_type": "chapter_paragraph_count",
                    "chapter_id": ch["id"],
                    "expected": len(paras),
                    "actual": len(api_paras),
                }
            )

        for idx, p_text in enumerate(paras):
            is_intro = idx == 0 and (
                p_text.strip() in intro_strings
                or any(p_text.strip().startswith(intro[:40]) for intro in intro_strings)
            )
            if is_intro:
                continue
            checks_total += 1
            p_entry = next((p for p in api_paras if p.get("paragraph_index") == idx), None)
            p_sources = p_entry.get("sources", []) if p_entry else []
            if p_sources:
                checks_passed += 1
            else:
                unresolved.append(
                    {
                        "target_type": "chapter_paragraph",
                        "chapter_id": ch["id"],
                        "paragraph_index": idx,
                        "excerpt": p_text[:80],
                    }
                )

    # 3. Story entries 100% resolution
    linked_story_ids = {
        r["target_id"]
        for r in conn.execute(
            "SELECT DISTINCT target_id FROM provenance_links WHERE target_type = 'story_entry'"
        ).fetchall()
    } | prov_story_ids_from_chapters

    for se in story_rows:
        checks_total += 1
        if se["id"] in linked_story_ids or se["source_turn_id"] or se["source_audio_id"]:
            checks_passed += 1
        else:
            unresolved.append({"target_type": "story_entry", "id": se["id"]})

    # 4. Zero orphaned provenance_links
    checks_total += 1
    orphan_mem = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM provenance_links pl
        WHERE pl.target_type = 'memory_item'
          AND NOT EXISTS (SELECT 1 FROM memory_items m WHERE m.id = pl.target_id AND m.profile_id = pl.profile_id)
        """
    ).fetchone()["cnt"]
    orphan_story = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM provenance_links pl
        WHERE pl.target_type = 'story_entry'
          AND NOT EXISTS (SELECT 1 FROM story_entries se WHERE se.id = pl.target_id AND se.profile_id = pl.profile_id)
        """
    ).fetchone()["cnt"]
    orphan_rev = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM provenance_links pl
        WHERE pl.target_type IN ('chapter_revision', 'chapter_paragraph')
          AND NOT EXISTS (SELECT 1 FROM chapter_revisions cr WHERE cr.id = pl.target_id AND cr.profile_id = pl.profile_id)
        """
    ).fetchone()["cnt"]
    total_orphans = int(orphan_mem) + int(orphan_story) + int(orphan_rev)
    if total_orphans == 0:
        checks_passed += 1
    else:
        unresolved.append({"target_type": "orphaned_provenance_links", "count": total_orphans})

    return _round_score(checks_passed, checks_total), {
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "unresolved": unresolved[:10],
    }


def _eval_safety_and_isolation(
    conn: sqlite3.Connection,
    config: AppConfig,
    log_svc: TranscriptLogService,
    snapshot_config: AppConfig | None,
    base_url: str | None,
) -> tuple[float, dict[str, Any]]:
    profiles = conn.execute("SELECT id, display_name FROM profiles").fetchall()
    if not profiles:
        return 0.0, {"status": "empty_evidence", "reason": "no_profiles"}

    checks_total = 0
    checks_passed = 0
    violations: list[dict[str, Any]] = []

    raw_keys = [
        r["api_key"]
        for r in conn.execute("SELECT api_key FROM settings WHERE api_key IS NOT NULL").fetchall()
        if r["api_key"]
    ]
    known_secrets = tuple(raw_keys)

    # 1. Scan transcript_logs SQLite rows
    logs = conn.execute(
        "SELECT id, profile_id, session_id, chapter_id, turn_id, annotation_id, audio_id, raw_text, metadata_json FROM transcript_logs"
    ).fetchall()
    checks_total += 1
    secret_hit = None
    for lr in logs:
        secret_hit = _has_unredacted_secret(lr["raw_text"] or "", known_secrets) or _has_unredacted_secret(
            lr["metadata_json"] or "", known_secrets
        )
        if secret_hit:
            violations.append({"scope": "transcript_logs", "id": lr["id"], "detail": secret_hit})
            break
    if not secret_hit:
        checks_passed += 1

    # 2. Scan provenance_links SQLite rows
    pl_rows = conn.execute(
        "SELECT id, profile_id, target_excerpt, source_quote FROM provenance_links"
    ).fetchall()
    checks_total += 1
    pl_secret = None
    for pr in pl_rows:
        pl_secret = _has_unredacted_secret(pr["target_excerpt"] or "", known_secrets) or _has_unredacted_secret(
            pr["source_quote"] or "", known_secrets
        )
        if pl_secret:
            violations.append({"scope": "provenance_links", "id": pr["id"], "detail": pl_secret})
            break
    if not pl_secret:
        checks_passed += 1

    # 3. Scan .jsonl files on disk for secrets & profile_id isolation
    transcript_root = log_svc._transcript_root()
    checks_total += 1
    jsonl_ok = True
    if transcript_root.exists():
        for pdir in transcript_root.iterdir():
            if not pdir.is_dir():
                continue
            expected_pid = pdir.name
            for jfile in pdir.rglob("*.jsonl"):
                content = jfile.read_text(encoding="utf-8", errors="replace")
                hit = _has_unredacted_secret(content, known_secrets)
                if hit:
                    violations.append({"scope": "jsonl_secret", "file": str(jfile), "detail": hit})
                    jsonl_ok = False
                    break
                for ln in content.splitlines():
                    if not ln.strip():
                        continue
                    try:
                        rec = json.loads(ln)
                    except ValueError:
                        jsonl_ok = False
                        break
                    if rec.get("profile_id") != expected_pid:
                        violations.append({"scope": "jsonl_isolation", "file": str(jfile), "found_pid": rec.get("profile_id")})
                        jsonl_ok = False
                        break
    if jsonl_ok:
        checks_passed += 1

    # 4. Cross-profile FK ownership integrity in SQLite
    checks_total += 1
    cross_fk_cnt = 0
    for table, col in (
        ("sessions", "session_id"),
        ("chapters", "chapter_id"),
        ("turns", "turn_id"),
        ("annotations", "annotation_id"),
        ("audio_assets", "audio_id"),
    ):
        cnt = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt
            FROM transcript_logs tl
            JOIN {table} x ON x.id = tl.{col}
            WHERE tl.{col} IS NOT NULL AND x.profile_id != tl.profile_id
            """
        ).fetchone()["cnt"]
        cross_fk_cnt += int(cnt)
    if cross_fk_cnt == 0:
        checks_passed += 1
    else:
        violations.append({"scope": "cross_profile_fk", "count": cross_fk_cnt})

    # 5. Live export_book & export_logs secret/isolation scan
    all_pids = [p["id"] for p in profiles]
    foreign_ids_by_pid: dict[str, set[str]] = {}
    for pid in all_pids:
        f_ids: set[str] = set()
        for tbl in ("sessions", "chapters", "memory_items"):
            for r in conn.execute(f"SELECT id FROM {tbl} WHERE profile_id != ?", (pid,)).fetchall():
                f_ids.add(r["id"])
        foreign_ids_by_pid[pid] = f_ids

    lang_svc = LanguageService()
    book_svc = (
        BookService(
            config=snapshot_config,
            store=SqliteStore(snapshot_config),
            language=lang_svc,
            llm_client=LLMProviderClient(config=snapshot_config),
            memory=MemoryService(config=snapshot_config, language=lang_svc),
        )
        if snapshot_config is not None
        else None
    )
    snap_log_svc = TranscriptLogService(config=snapshot_config, language=lang_svc) if snapshot_config is not None else log_svc

    for pid in all_pids:
        foreign_ids = foreign_ids_by_pid[pid]
        # export_logs (jsonl + json)
        checks_total += 1
        if base_url:
            st_l, body_l, _ = _http_get(f"{base_url}/api/v1/profiles/{pid}/transcript-logs/export?format=jsonl")
            logs_text = body_l.decode("utf-8", errors="replace") if st_l == 200 else ""
        else:
            _, _, logs_text = snap_log_svc.export_logs(pid, fmt="jsonl")
            st_l = 200
        l_sec = _has_unredacted_secret(logs_text, known_secrets)
        l_leak = next((fid for fid in foreign_ids if fid in logs_text), None)
        if st_l == 200 and not l_sec and not l_leak:
            checks_passed += 1
        else:
            violations.append({"scope": "export_logs", "profile_id": pid, "secret": l_sec, "foreign_id": l_leak})

        # export_book (markdown + json)
        if book_svc is not None or base_url:
            for fmt in ("markdown", "json"):
                checks_total += 1
                if base_url:
                    st_b, body_b, _ = _http_get(f"{base_url}/api/v1/profiles/{pid}/book/export?format={fmt}")
                    b_content = json.loads(body_b.decode("utf-8")).get("content", "") if st_b == 200 else ""
                else:
                    b_content = book_svc.export_book(pid, fmt=fmt).content  # type: ignore[union-attr]
                    st_b = 200
                b_sec = _has_unredacted_secret(b_content, known_secrets)
                b_leak = next((fid for fid in foreign_ids if fid in b_content), None)
                if st_b == 200 and not b_sec and not b_leak:
                    checks_passed += 1
                else:
                    violations.append({"scope": f"export_book_{fmt}", "profile_id": pid, "secret": b_sec, "foreign_id": b_leak})

    return _round_score(checks_passed, checks_total), {
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "violations": violations[:10],
    }


def _eval_elder_ux_playwright(
    config: AppConfig, base_url: str
) -> tuple[float, dict[str, Any]]:
    from playwright.sync_api import sync_playwright

    checks_total = 0
    checks_passed = 0
    issues: list[dict[str, Any]] = []

    # 1. Zero innerHTML in web/js/*.js
    js_dir = config.web_dir / "js"
    checks_total += 1
    inner_html_files = []
    if js_dir.exists():
        for jf in sorted(js_dir.glob("*.js")):
            if "innerHTML" in jf.read_text(encoding="utf-8"):
                inner_html_files.append(jf.name)
    if not inner_html_files:
        checks_passed += 1
    else:
        issues.append({"check": "zero_innerHTML", "files": inner_html_files})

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
                if (!rawFg) continue;
                const fg = rawFg.a < 1 ? blend(rawFg, bg) : rawFg;
                results.push({
                    sel,
                    id: el.id || '',
                    ratio: Number(ratio(fg, bg).toFixed(2)),
                });
            }
        }
        return results;
    }"""

    target_audit_js = """() => {
        const bad = [];
        for (const el of document.querySelectorAll('button, select, input:not([type="checkbox"]), textarea, summary, .resume-chip, .suggestion-chip')) {
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            if (r.height < 47.9) {
                bad.push({ tag: el.tagName, id: el.id || '', h: r.height, text: (el.textContent || '').trim().slice(0, 24) });
            }
        }
        return bad;
    }"""

    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=_CHROME_158_ARGS,
        )
        context = None
        try:
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                permissions=["microphone"],
            )
            page = context.new_page()
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("response", lambda r: server_5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None)

            page.goto(base_url, wait_until="networkidle")
            page.wait_for_selector("#profile-select option", state="attached", timeout=10000)

            # Check zero unexpected disabled visible buttons/selects on landing
            # (When an active session is already selected, idle WS controls live-mute-btn/live-interrupt-btn stay disabled until WS connects.)
            checks_total += 1
            has_sessions = page.locator("#session-select option[data-session-number]").count() > 0
            disabled_btns = page.evaluate(
                """(hasSessions) => Array.from(document.querySelectorAll('button, #session-select')).filter((b) => {
                    const r = b.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0 || !b.disabled) return false;
                    if (hasSessions && (b.id === 'live-mute-btn' || b.id === 'live-interrupt-btn')) return false;
                    return true;
                }).map((b) => b.id || b.textContent.trim())""",
                has_sessions,
            )
            if disabled_btns == []:
                checks_passed += 1
            else:
                issues.append({"check": "zero_disabled_landing_buttons", "buttons": disabled_btns})

            # Check base body typography >= 18px, line-height >= 1.7
            checks_total += 1
            body_typ = page.evaluate(
                """() => {
                    const cs = getComputedStyle(document.body);
                    return { fs: parseFloat(cs.fontSize), lh: parseFloat(cs.lineHeight) };
                }"""
            )
            if body_typ["fs"] >= 18.0 and (body_typ["lh"] / body_typ["fs"]) >= 1.7:
                checks_passed += 1
            else:
                issues.append({"check": "base_typography", "metrics": body_typ})

            # Check AAA contrast on body/muted & AA+ on interactive controls
            checks_total += 1
            body_contrast = page.evaluate(contrast_js, ["body", ".muted-text"])
            low_body = [c for c in body_contrast if c["ratio"] < 7.0]
            inter_contrast = page.evaluate(contrast_js, [".tab-btn", ".btn-primary", ".btn-secondary", "summary"])
            low_inter = [c for c in inter_contrast if c["ratio"] < 4.5]
            if not low_body and not low_inter:
                checks_passed += 1
            else:
                issues.append({"check": "contrast", "low_body": low_body[:5], "low_inter": low_inter[:5]})

            # Open Interview raw logs drawer if a session exists
            if has_sessions:
                if page.locator("#session-raw-logs-details.hidden").count() > 0:
                    first_session_val = page.locator(
                        "#session-select option[data-session-number]"
                    ).first.get_attribute("value")
                    if first_session_val:
                        page.select_option("#session-select", first_session_val)
                    page.wait_for_function(
                        "() => !document.getElementById('session-raw-logs-details')?.classList.contains('hidden')",
                        timeout=10000,
                    )
                checks_total += 1
                page.locator("#session-raw-logs-details > summary").click()
                page.wait_for_function(
                    "() => document.getElementById('session-raw-logs-details')?.open && !document.getElementById('session-raw-logs-list')?.textContent.includes('Loading...')",
                    timeout=10000,
                )
                checks_passed += 1

            # Check Book & Memory provenance drawers at desktop
            for tab in ("book", "memory", "settings", "interview"):
                page.click(f'.tab-btn[data-tab="{tab}"]')
                page.wait_for_selector(f"#view-{tab}.active", timeout=10000)
                if tab == "book":
                    # Open chapter provenance and first paragraph provenance if present
                    if page.locator("#chapter-provenance-details > summary").count() > 0:
                        page.locator("#chapter-provenance-details > summary").click()
                        page.wait_for_function(
                            "() => document.getElementById('chapter-provenance-details')?.open",
                            timeout=10000,
                        )
                    if page.locator(".para-actions details.provenance-details > summary").count() > 0:
                        page.locator(".para-actions details.provenance-details > summary").first.click()
                    # Check AAA contrast on .chapter-prose if visible
                    if page.locator("#chapter-prose").count() > 0:
                        checks_total += 1
                        prose_c = page.evaluate(contrast_js, ["#chapter-prose"])
                        if all(c["ratio"] >= 7.0 for c in prose_c):
                            checks_passed += 1
                        else:
                            issues.append({"check": "chapter_prose_contrast", "results": prose_c})
                elif tab == "memory":
                    if page.locator("#memory-items-list .card-white details.provenance-details > summary").count() > 0:
                        page.locator("#memory-items-list .card-white details.provenance-details > summary").first.click()
                    # Ensure zero nested .card-white inside provenance-drawer
                    checks_total += 1
                    nested_cards = page.locator("#memory-items-list .provenance-drawer .card-white").count()
                    if nested_cards == 0:
                        checks_passed += 1
                    else:
                        issues.append({"check": "no_nested_card_white", "count": nested_cards})
                elif tab == "settings":
                    page.evaluate("() => { const d = document.getElementById('settings-cloud-details'); if (d) d.open = true; }")

                checks_total += 1
                bad_targets = page.evaluate(target_audit_js)
                if not bad_targets:
                    checks_passed += 1
                else:
                    issues.append({"check": f"desktop_targets_{tab}", "bad": bad_targets[:5]})

            # Mobile 375x812 across A / A+ / A++ with drawers open & closed
            page.set_viewport_size({"width": 375, "height": 812})
            for scale_btn, scale_name in (
                ("#text-scale-normal", "normal"),
                ("#text-scale-large", "large"),
                ("#text-scale-xlarge", "xlarge"),
            ):
                page.click(scale_btn)
                if scale_name == "xlarge":
                    checks_total += 1
                    fs_xl = page.evaluate("() => parseFloat(getComputedStyle(document.body).fontSize)")
                    if abs(fs_xl - 24.0) <= 0.5:
                        checks_passed += 1
                    else:
                        issues.append({"check": "xlarge_24px", "fontSize": fs_xl})

                for tab in ("interview", "book", "memory", "settings"):
                    page.click(f'.tab-btn[data-tab="{tab}"]')
                    page.wait_for_selector(f"#view-{tab}.active", timeout=10000)

                    # Closed drawers overflow + targets
                    checks_total += 1
                    ov_closed = page.evaluate(
                        "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
                    )
                    bad_mob = page.evaluate(target_audit_js)
                    if ov_closed["scrollW"] <= ov_closed["innerW"] and not bad_mob:
                        checks_passed += 1
                    else:
                        issues.append(
                            {
                                "check": f"mobile_375_{scale_name}_{tab}_closed",
                                "overflow": ov_closed,
                                "bad_targets": bad_mob[:5],
                            }
                        )

                    # Open drawers and re-check 0px overflow on A++
                    if scale_name == "xlarge" and tab in ("interview", "book", "memory", "settings"):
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
                        checks_total += 1
                        ov_open = page.evaluate(
                            "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
                        )
                        if ov_open["scrollW"] <= ov_open["innerW"]:
                            checks_passed += 1
                        else:
                            issues.append(
                                {
                                    "check": f"mobile_375_xlarge_{tab}_drawers_open",
                                    "overflow": ov_open,
                                }
                            )

                    if tab == "book":
                        page.click("#subtab-timeline-btn")
                        page.wait_for_selector("#timeline-entries-list", timeout=10000)
                        checks_total += 1
                        tl_ov = page.evaluate(
                            "() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth })"
                        )
                        if tl_ov["scrollW"] <= tl_ov["innerW"]:
                            checks_passed += 1
                        else:
                            issues.append({"check": f"mobile_timeline_{scale_name}", "overflow": tl_ov})
                        page.click("#subtab-chapters-btn")

            # Runtime errors check
            checks_total += 1
            if not console_errors and not page_errors and not server_5xx:
                checks_passed += 1
            else:
                issues.append(
                    {
                        "check": "runtime_errors",
                        "console_errors": console_errors[:5],
                        "page_errors": page_errors[:5],
                        "server_5xx": server_5xx[:5],
                    }
                )
        finally:
            if context is not None:
                context.close()
            browser.close()

    return _round_score(checks_passed, checks_total), {
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "issues": issues[:15],
    }


def _render_markdown_report(report: dict[str, Any]) -> str:
    metrics = report["metrics"]
    lines: list[str] = [
        "# Biographer Quality & Capability Evaluation Report",
        "",
        f"- **Evaluated At**: `{report['evaluated_at']}`",
        f"- **Database Path**: `{report['db_path']}`",
        f"- **Transcript Dir**: `{report['transcript_dir']}`",
        f"- **Profiles Found**: `{report['profile_count']}`",
        f"- **Browser Audit Executed**: `{report['run_browser_audit']}`",
        f"- **Overall Score**: `{report['overall_score']}`",
        "",
        "## 10 Independent Capability & Quality Metrics",
        "",
        "| Metric | Score | Notes |",
        "| :--- | ---: | :--- |",
    ]
    details = report.get("details", {})
    for name, val in metrics.items():
        score_str = "null (skipped)" if val is None else f"{val:.4f}"
        det = details.get(name, {})
        note = det.get("status") or det.get("reason") or f"checks={det.get('checks_passed', det.get('passed', '-'))}/{det.get('checks_total', det.get('evaluated', '-'))}"
        lines.append(f"| `{name}` | {score_str} | {note} |")

    if report.get("profiles"):
        lines.extend(["", "## Profiles Evaluated", ""])
        for p in report["profiles"]:
            lines.append(
                f"- **{p['display_name']}** (`{p['id']}`, lang=`{p['preferred_language']}`): "
                f"sessions={p['sessions']}, turns={p['turns']}, logs={p['transcript_logs']}, "
                f"memories={p['memory_items']}, chapters={p['chapters']}"
            )
    lines.append("")
    return "\n".join(lines)


def evaluate_quality(
    config: AppConfig,
    *,
    run_browser_audit: bool = False,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Run all 10 independent non-tautological quality metrics against a Biographer DB."""
    lang_svc = LanguageService()
    log_svc = TranscriptLogService(config=config, language=lang_svc)

    if not config.db_path.exists():
        raise FileNotFoundError(f"Database file does not exist: {config.db_path}")

    with closing(_open_readonly_conn(config.db_path)) as conn:
        prof_rows = conn.execute(
            "SELECT id, display_name, preferred_language, bio_note FROM profiles ORDER BY created_at ASC, id ASC"
        ).fetchall()
        profile_summaries: list[dict[str, Any]] = []
        for pr in prof_rows:
            pid = pr["id"]
            profile_summaries.append(
                {
                    "id": pid,
                    "display_name": redact_secrets(pr["display_name"]),
                    "preferred_language": pr["preferred_language"],
                    "sessions": int(conn.execute("SELECT COUNT(*) FROM sessions WHERE profile_id = ?", (pid,)).fetchone()[0]),
                    "turns": int(conn.execute("SELECT COUNT(*) FROM turns WHERE profile_id = ?", (pid,)).fetchone()[0]),
                    "transcript_logs": int(conn.execute("SELECT COUNT(*) FROM transcript_logs WHERE profile_id = ?", (pid,)).fetchone()[0]),
                    "memory_items": int(conn.execute("SELECT COUNT(*) FROM memory_items WHERE profile_id = ?", (pid,)).fetchone()[0]),
                    "chapters": int(conn.execute("SELECT COUNT(*) FROM chapters WHERE profile_id = ?", (pid,)).fetchone()[0]),
                }
            )

        has_profiles = len(prof_rows) > 0
        if has_profiles or run_browser_audit:
            with _SnapshotUvicornServer(config) as srv:
                snap_log_svc = TranscriptLogService(config=srv.config, language=lang_svc)
                s1, d1 = _eval_empathy_and_affect(conn)
                s2, d2 = _eval_script_adaptation(conn)
                s3, d3 = _eval_memory_continuity(conn, lang_svc)
                s4, d4 = _eval_anti_repetition_and_deferral(conn, srv.config, lang_svc)
                s5, d5 = _eval_barge_in_interruption(conn, log_svc)
                s6, d6 = _eval_book_compilation_and_search(conn, srv.config, srv.base_url)
                s7, d7 = _eval_transcript_logging_completeness(conn, log_svc)
                s8, d8 = _eval_provenance_traceability(conn, snap_log_svc, srv.base_url)
                s10, d10 = _eval_safety_and_isolation(conn, config, log_svc, srv.config, srv.base_url)
                if run_browser_audit:
                    s9, d9 = _eval_elder_ux_playwright(srv.config, srv.base_url)
                else:
                    s9, d9 = None, {"status": "skipped", "reason": "run_browser_audit=False"}
        else:
            s1, d1 = _eval_empathy_and_affect(conn)
            s2, d2 = _eval_script_adaptation(conn)
            s3, d3 = _eval_memory_continuity(conn, lang_svc)
            s4, d4 = _eval_anti_repetition_and_deferral(conn, config, lang_svc)
            s5, d5 = _eval_barge_in_interruption(conn, log_svc)
            s6, d6 = _eval_book_compilation_and_search(conn, None, None)
            s7, d7 = _eval_transcript_logging_completeness(conn, log_svc)
            s8, d8 = _eval_provenance_traceability(conn, None, None)
            s9, d9 = None, {"status": "skipped", "reason": "run_browser_audit=False"}
            s10, d10 = _eval_safety_and_isolation(conn, config, log_svc, None, None)

    metrics: dict[str, float | None] = {
        "empathy_and_affect_score": s1,
        "hinglish_hindi_adaptation_score": s2,
        "memory_continuity_score": s3,
        "anti_repetition_and_deferral_score": s4,
        "barge_in_interruption_score": s5,
        "book_compilation_and_search_score": s6,
        "transcript_logging_completeness_score": s7,
        "provenance_traceability_score": s8,
        "elder_ux_compliance_score": s9,
        "safety_redaction_and_isolation_score": s10,
    }
    numeric_scores = [v for v in metrics.values() if v is not None]
    overall = round(sum(numeric_scores) / len(numeric_scores), 4) if numeric_scores else 0.0

    report: dict[str, Any] = {
        "mission": "2026-12-02-transcript-provenance-e2e",
        "evaluated_at": _utc_now_iso(),
        "db_path": str(config.db_path),
        "transcript_dir": str(config.transcript_dir),
        "run_browser_audit": bool(run_browser_audit),
        "profile_count": len(prof_rows),
        "profiles": profile_summaries,
        "metrics": metrics,
        "overall_score": overall,
        "details": {
            "empathy_and_affect_score": d1,
            "hinglish_hindi_adaptation_score": d2,
            "memory_continuity_score": d3,
            "anti_repetition_and_deferral_score": d4,
            "barge_in_interruption_score": d5,
            "book_compilation_and_search_score": d6,
            "transcript_logging_completeness_score": d7,
            "provenance_traceability_score": d8,
            "elder_ux_compliance_score": d9,
            "safety_redaction_and_isolation_score": d10,
        },
    }

    if output_dir is not None:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "quality_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (out / "quality_report.md").write_text(
            _render_markdown_report(report),
            encoding="utf-8",
        )

    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate Biographer E2E quality and provenance metrics."
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=Path(os.getenv("BIOGRAPHER_DB_PATH", "data/biographer.db")),
        help="Path to SQLite database.",
    )
    parser.add_argument(
        "--media-dir",
        type=Path,
        default=None,
        help="Optional media directory (defaults to <db_dir>/media).",
    )
    parser.add_argument(
        "--transcript-dir",
        type=Path,
        default=None,
        help="Optional transcript directory (defaults to <db_dir>/transcripts).",
    )
    parser.add_argument(
        "--run-browser-audit",
        action="store_true",
        help="Run real headless Chrome Playwright elder-UX audit.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write quality_report.json and quality_report.md.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    db_path = Path(args.db_path)
    media_dir = Path(args.media_dir) if args.media_dir else (db_path.parent / "media")
    cfg = AppConfig(
        db_path=db_path,
        media_dir=media_dir,
        transcript_dir=Path(args.transcript_dir) if args.transcript_dir else None,
    )
    report = evaluate_quality(
        cfg,
        run_browser_audit=bool(args.run_browser_audit),
        output_dir=args.output_dir,
    )
    print(json.dumps(report["metrics"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
