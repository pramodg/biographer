"""Cross-script memory graph and progressive session goal planner (M4-memory)."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Literal

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection
from app.schemas.api import (
    AffectTag,
    BiographerAppError,
    LifeEra,
    MemoryItemCreate,
    MemoryItemOut,
    MemoryItemType,
    MemoryItemUpdate,
    MemoryStatus,
    SessionGoalPlanOut,
)
from app.services.interfaces import (
    LanguageServiceProtocol,
    TranscriptLogServiceProtocol,
    TranscriptWriteBatchProtocol,
)
from app.services.transcript_logs import TranscriptLogService

_VALID_ITEM_TYPES: frozenset[str] = frozenset(
    {"person", "place", "era", "theme", "sensory_cue", "open_thread", "style_pref"}
)
_VALID_STATUSES: frozenset[str] = frozenset(
    {"active", "explored", "resolved", "deferred", "archived"}
)

_TOKEN_SCAN_RE = re.compile(
    r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+|[A-Za-z0-9]+"
)
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_YEAR_RE = re.compile(r"\b(19[3-9]\d|20[0-2]\d)\b")
_SAFE_KEY_RE = re.compile(r"^[a-z0-9_:-]+$")

_GRAMMATICAL_JOINERS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "aur",
        "for",
        "from",
        "hai",
        "hain",
        "in",
        "ka",
        "ke",
        "kee",
        "ki",
        "ko",
        "me",
        "mein",
        "of",
        "on",
        "par",
        "se",
        "tha",
        "the",
        "thi",
        "to",
        "with",
    }
)

_AFFECT_TO_VALENCE: dict[AffectTag, str] = {
    "nostalgia_warm": "warm",
    "grief_loss": "tender_grief",
    "struggle_conflict": "resilient_struggle",
    "pride_milestone": "proud",
    "hesitant_skip": "guarded",
    "neutral_detail": "neutral",
}

_ALL_LIFE_ERAS: tuple[LifeEra, ...] = (
    "bachpan",
    "youth",
    "career",
    "family",
    "milestones",
    "reflections",
)

_ERA_DISPLAY_LABELS: dict[str, dict[LifeEra, str]] = {
    "hindi": {
        "bachpan": "बचपन",
        "youth": "जवानी और पढ़ाई",
        "career": "करियर और काम",
        "family": "परिवार और घर",
        "milestones": "जीवन के अहम पड़ाव",
        "reflections": "जीवन की सीख और अनुभव",
    },
    "english": {
        "bachpan": "childhood",
        "youth": "youth and college days",
        "career": "work and career",
        "family": "family and home",
        "milestones": "life milestones",
        "reflections": "life reflections",
    },
    "hinglish": {
        "bachpan": "bachpan",
        "youth": "jawani aur padhai",
        "career": "career aur kaam",
        "family": "parivar aur ghar",
        "milestones": "jeevan ke ahem padav",
        "reflections": "jeevan ki seekh aur anubhav",
    },
}

_BLOCKED_WEAK_TOKENS: frozenset[str] = frozenset(
    {
        "an",
        "at",
        "baat",
        "din",
        "ghar",
        "hain",
        "ka",
        "kahani",
        "kahaani",
        "ke",
        "ki",
        "ko",
        "makaan",
        "me",
        "mein",
        "of",
        "par",
        "samay",
        "se",
        "tha",
        "the",
        "thi",
        "waqt",
        "yaad",
        "yaadein",
        "कहानी",
        "का",
        "की",
        "के",
        "को",
        "घर",
        "दिन",
        "बात",
        "मकान",
        "में",
        "याद",
        "यादें",
        "समय",
        "से",
    }
)

_BLOCKED_TEXT_STOPWORDS: frozenset[str] = _GRAMMATICAL_JOINERS | frozenset(
    {
        "aap",
        "aapka",
        "aapke",
        "aapki",
        "about",
        "apna",
        "apne",
        "apni",
        "are",
        "bhi",
        "ek",
        "hai",
        "hum",
        "is",
        "kuch",
        "kya",
        "main",
        "mera",
        "mere",
        "meri",
        "nahi",
        "nahin",
        "sab",
        "this",
        "toh",
        "unka",
        "unke",
        "unki",
        "us",
        "woh",
        "yeh",
        "आप",
        "आपका",
        "आपके",
        "आपकी",
        "इस",
        "उस",
        "एक",
        "क्या",
        "कुछ",
        "नहीं",
        "भी",
        "मेरा",
        "मेरे",
        "मेरी",
        "यह",
        "वह",
        "हम",
        "है",
        "हैं",
    }
)

# Canonical trigger tokens matched against LanguageService.build_search_aliases(token)
_PERSON_TRIGGERS: frozenset[str] = frozenset(
    {
        "nani",
        "nana",
        "dadi",
        "dada",
        "grandmother",
        "grandfather",
        "grandma",
        "grandpa",
        "maa",
        "ma",
        "mata",
        "mataji",
        "ammi",
        "mother",
        "mom",
        "papa",
        "pita",
        "pitaji",
        "abbu",
        "father",
        "dad",
        "bhai",
        "bhaiya",
        "brother",
        "behen",
        "bahan",
        "didi",
        "sister",
        "chacha",
        "chachi",
        "mama",
        "mami",
        "mausi",
        "bua",
        "beta",
        "beti",
        "dost",
        "yaar",
        "mitra",
        "friend",
        "saheli",
        "guru",
        "teacher",
        "parivar",
        "family",
        "pati",
        "patni",
        "husband",
        "wife",
    }
)

_PLACE_TRIGGERS: frozenset[str] = frozenset(
    {
        "lucknow",
        "lakhnau",
        "delhi",
        "dilli",
        "mumbai",
        "bombay",
        "kolkata",
        "calcutta",
        "varanasi",
        "banaras",
        "kashi",
        "prayagraj",
        "allahabad",
        "jaipur",
        "patna",
        "kanpur",
        "agra",
        "bhopal",
        "pune",
        "indore",
        "chandigarh",
        "amritsar",
        "shimla",
        "dehradun",
        "nainital",
        "ayodhya",
        "mathura",
        "haridwar",
        "rishikesh",
        "meerut",
        "aligarh",
        "gorakhpur",
        "bharat",
        "india",
        "hyderabad",
        "bengaluru",
        "bangalore",
        "chennai",
        "ahmedabad",
        "surat",
        "nagpur",
        "udaipur",
        "jodhpur",
        "gaon",
        "gaav",
        "village",
        "mohalla",
        "aangan",
        "angan",
        "school",
        "college",
        "hospital",
        "aspatal",
        "mandir",
        "masjid",
        "bazaar",
        "bazar",
        "bagicha",
        "bageecha",
        "baag",
        "nadi",
        "ganga",
        "shahar",
        "shehar",
        "hostel",
    }
)

_ERA_TRIGGER_MAP: dict[str, LifeEra] = {
    "bachpan": "bachpan",
    "childhood": "bachpan",
    "jawani": "youth",
    "jawaani": "youth",
    "youth": "youth",
    "college": "youth",
    "hostel": "youth",
    "university": "youth",
    "yuva": "youth",
    "naukri": "career",
    "nokri": "career",
    "career": "career",
    "job": "career",
    "office": "career",
    "business": "career",
    "factory": "career",
    "company": "career",
    "shadi": "family",
    "shaadi": "family",
    "vivah": "family",
    "wedding": "family",
    "parivar": "family",
    "family": "family",
    "safalta": "milestones",
    "award": "milestones",
    "medal": "milestones",
    "graduation": "milestones",
    "degree": "milestones",
    "promotion": "milestones",
    "garv": "milestones",
    "zindagi": "reflections",
    "jindagi": "reflections",
    "safar": "reflections",
    "umeed": "reflections",
}

_SENSORY_TRIGGERS: frozenset[str] = frozenset(
    {
        "aam",
        "mango",
        "chai",
        "mithai",
        "mithaai",
        "laddu",
        "laddoo",
        "kheer",
        "jalebi",
        "roti",
        "khushbu",
        "khushboo",
        "barish",
        "baarish",
        "rain",
        "garmi",
        "garmiyon",
        "summer",
        "sardi",
        "winter",
        "sawan",
        "saavan",
        "ped",
        "hansi",
        "mehak",
        "lori",
        "jhoola",
        "chitthi",
        "kitab",
        "kitaab",
        "diwali",
        "holi",
        "eid",
    }
)

_THEME_TRIGGERS: frozenset[str] = frozenset(
    {
        "mehnat",
        "sangharsh",
        "struggle",
        "safalta",
        "pyar",
        "pyaar",
        "yaad",
        "yaadein",
        "tyohar",
        "kahani",
        "kahaniyan",
        "chhutti",
        "chutti",
        "dosti",
        "yaari",
        "shiksha",
        "padhai",
        "garv",
        "dard",
        "dukh",
        "maut",
        "naukri",
    }
)

_PROPER_NON_ENTITY_WORDS: frozenset[str] = frozenset(
    {
        "aaj",
        "aap",
        "apne",
        "apni",
        "aur",
        "bachpan",
        "bahut",
        "bharat",
        "chhutti",
        "dost",
        "family",
        "friday",
        "garmi",
        "ghar",
        "hindi",
        "hinglish",
        "india",
        "is",
        "jab",
        "jawani",
        "kal",
        "kuch",
        "main",
        "mein",
        "mera",
        "mere",
        "meri",
        "monday",
        "mujhe",
        "namaste",
        "naukri",
        "par",
        "parivar",
        "phir",
        "purane",
        "sardi",
        "saturday",
        "school",
        "sunday",
        "tab",
        "thursday",
        "tuesday",
        "unka",
        "unke",
        "unki",
        "wednesday",
        "yah",
        "yahan",
        "आज",
        "आप",
        "और",
        "कुछ",
        "गर्मी",
        "घर",
        "जब",
        "तब",
        "दोस्त",
        "नमस्ते",
        "परिवार",
        "फिर",
        "बचपन",
        "बहुत",
        "मेरा",
        "मेरी",
        "मेरे",
        "मैं",
        "यहाँ",
        "यह",
        "सर्दी",
        "हाँ",
        "हम",
    }
)

_LATIN_PERSON_AFTER_RE = re.compile(
    r"\b([A-Z][a-z]{2,20})\s+(?:ji|uncle|aunty|auntie|sir|madam|bhai|bhaiya|didi|chacha|mama|baba)\b"
)
_LATIN_PERSON_BEFORE_RE = re.compile(
    r"\b(?:dost|friend|saheli|guru|teacher|mentor)\s+([A-Z][a-z]{2,20})\b",
    flags=re.IGNORECASE,
)
_DEVA_PERSON_AFTER_RE = re.compile(
    r"([\u0900-\u097F]{2,20})\s+(?:जी|अंकल|आंटी|भाई|भैया|दीदी|चाचा|मामा|बाबा)"
)
_DEVA_PERSON_BEFORE_RE = re.compile(
    r"(?:दोस्त|मित्र|सहेली|गुरु)\s+([\u0900-\u097F]{2,20})"
)

_LATIN_PLACE_AFTER_RE = re.compile(
    r"\b([A-Z][a-z]{2,24})\s+(?:mein|me|se|city|town|village)\b"
)
_LATIN_PLACE_BEFORE_RE = re.compile(
    r"\b(?:in|from|at)\s+([A-Z][a-z]{2,24})\b"
)
_DEVA_PLACE_AFTER_RE = re.compile(
    r"([\u0900-\u097F]{2,24})\s+(?:में|से|शहर|गाँव|गांव)"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if isinstance(x, str) and x.strip()]
    except (ValueError, TypeError):
        pass
    return []


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, TypeError):
        pass
    return {}


class MemoryService:
    """Manages profile-scoped memory entities, deduplication, and session goal rotation."""

    def __init__(
        self,
        config: AppConfig,
        language: LanguageServiceProtocol,
        transcript_logs: TranscriptLogServiceProtocol | None = None,
    ) -> None:
        self.config = config
        self.language = language
        self.transcript_logs: TranscriptLogServiceProtocol = (
            transcript_logs
            if transcript_logs is not None
            else TranscriptLogService(config=self.config, language=self.language)
        )

    @staticmethod
    def _ensure_profile_exists(conn: sqlite3.Connection, profile_id: str) -> sqlite3.Row:
        row = conn.execute(
            """
            SELECT id, display_name, preferred_language, bio_note
            FROM profiles
            WHERE id = ?
            """,
            (profile_id,),
        ).fetchone()
        if row is None:
            raise BiographerAppError(
                404,
                "PROFILE_NOT_FOUND",
                f"Profile '{profile_id}' was not found.",
            )
        return row

    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> MemoryItemOut:
        return MemoryItemOut(
            id=row["id"],
            profile_id=row["profile_id"],
            item_type=row["item_type"],
            canonical_key=row["canonical_key"],
            label=row["label"],
            aliases=_safe_json_list(row["aliases_json"]),
            era=row["era"],
            emotional_valence=row["emotional_valence"],
            mention_count=int(row["mention_count"]),
            status=row["status"],
            last_prompted_session_id=row["last_prompted_session_id"],
            attributes=_safe_json_dict(row["attributes_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _alias_tokens(self, text: str) -> tuple[set[str], set[str]]:
        """Return (ascii_tokens, non_ascii_tokens) from LanguageService.build_search_aliases."""
        nfc = self.language.normalize_nfc(text).strip()
        if not nfc:
            return set(), set()
        alias_str = self.language.build_search_aliases(nfc)
        ascii_toks: set[str] = set()
        other_toks: set[str] = set()
        for tok in alias_str.split():
            if tok.isascii() and tok.isalnum():
                ascii_toks.add(tok.lower())
            else:
                other_toks.add(tok)
        return ascii_toks, other_toks

    def _derive_canonical_key(self, label: str, explicit_key: str | None = None) -> str:
        if explicit_key is not None and explicit_key.strip():
            cleaned = self.language.normalize_nfc(explicit_key).strip()
            if _SAFE_KEY_RE.fullmatch(cleaned.lower()):
                return cleaned.lower()[:160]
            label_source = cleaned
        else:
            label_source = self.language.normalize_nfc(label).strip()

        ascii_toks, _ = self._alias_tokens(label_source)
        content_toks = [t for t in sorted(ascii_toks) if t not in _GRAMMATICAL_JOINERS]
        chosen = content_toks if content_toks else sorted(ascii_toks)
        if chosen:
            return "_".join(chosen)[:160]

        fallback = re.sub(r"\s+", "_", label_source.casefold()).strip("_")
        return (fallback or "memory")[:160]

    @staticmethod
    def _merge_aliases(existing: list[str], new_forms: list[str]) -> list[str]:
        merged: list[str] = []
        seen_fold: set[str] = set()
        for form in [*existing, *new_forms]:
            clean = form.strip()
            if not clean:
                continue
            fold = clean.casefold()
            if fold not in seen_fold:
                seen_fold.add(fold)
                merged.append(clean)
        return merged

    def _content_token_alias_groups(self, text: str) -> list[set[str]]:
        """Return per-word ASCII alias token sets (excluding grammatical joiners)."""
        nfc = self.language.normalize_nfc(text).strip()
        if not nfc:
            return []
        groups: list[set[str]] = []
        for tok in _TOKEN_SCAN_RE.findall(nfc):
            if tok.isdigit():
                continue
            t_ascii, _ = self._alias_tokens(tok)
            content = {t for t in t_ascii if t not in _GRAMMATICAL_JOINERS}
            if content:
                groups.append(content)
        return groups

    @staticmethod
    def _groups_match_bijective(
        groups_a: list[set[str]], groups_b: list[set[str]]
    ) -> bool:
        """True iff groups_a and groups_b have equal length and a 1-to-1 intersecting pairing."""
        n = len(groups_a)
        if n == 0 or n != len(groups_b):
            return False
        used = [False] * n

        def _backtrack(idx: int) -> bool:
            if idx == n:
                return True
            ga = groups_a[idx]
            for j in range(n):
                if not used[j] and (ga & groups_b[j]):
                    used[j] = True
                    if _backtrack(idx + 1):
                        return True
                    used[j] = False
            return False

        return _backtrack(0)

    def _find_matching_row(
        self,
        conn: sqlite3.Connection,
        profile_id: str,
        item_type: MemoryItemType,
        canonical_key: str,
        label: str,
    ) -> sqlite3.Row | None:
        exact = conn.execute(
            """
            SELECT *
            FROM memory_items
            WHERE profile_id = ? AND item_type = ? AND canonical_key = ?
            """,
            (profile_id, item_type, canonical_key),
        ).fetchone()
        if exact is not None:
            return exact

        cand_ascii, _ = self._alias_tokens(label)
        cand_content = {t for t in cand_ascii if t not in _GRAMMATICAL_JOINERS}
        cand_groups = self._content_token_alias_groups(label)
        if not cand_content and not cand_groups:
            return None

        rows = conn.execute(
            """
            SELECT *
            FROM memory_items
            WHERE profile_id = ? AND item_type = ?
            """,
            (profile_id, item_type),
        ).fetchall()

        for row in rows:
            existing_forms = [row["label"], *_safe_json_list(row["aliases_json"])]
            existing_ascii: set[str] = set()
            for form in existing_forms:
                f_ascii, _ = self._alias_tokens(form)
                existing_ascii.update(f_ascii)
                if cand_groups and self._groups_match_bijective(
                    cand_groups, self._content_token_alias_groups(form)
                ):
                    return row
            existing_content = {t for t in existing_ascii if t not in _GRAMMATICAL_JOINERS}
            if cand_content and existing_content and cand_content == existing_content:
                return row
        return None

    def _upsert_memory_row(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str,
        item_type: MemoryItemType,
        label: str,
        canonical_key: str | None = None,
        era: LifeEra | None = None,
        emotional_valence: str = "neutral",
        status: MemoryStatus = "active",
        attributes: dict[str, Any] | None = None,
        extra_aliases: list[str] | None = None,
        increment_mention: bool = True,
        allow_reopen_terminal: bool = False,
        promote_to_explored: bool = False,
    ) -> MemoryItemOut:
        nfc_label = self.language.normalize_nfc(label).strip()
        derived_key = self._derive_canonical_key(nfc_label, canonical_key)
        now = _utc_now()
        existing = self._find_matching_row(conn, profile_id, item_type, derived_key, nfc_label)

        incoming_aliases = [nfc_label, *(extra_aliases or [])]
        incoming_attrs = dict(attributes or {})

        if existing is None:
            item_id = str(uuid.uuid4())
            aliases = self._merge_aliases([], incoming_aliases)
            conn.execute(
                """
                INSERT INTO memory_items (
                    id, profile_id, item_type, canonical_key, label, aliases_json,
                    era, emotional_valence, mention_count, status,
                    last_prompted_session_id, attributes_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, ?, ?, ?)
                """,
                (
                    item_id,
                    profile_id,
                    item_type,
                    derived_key,
                    nfc_label,
                    json.dumps(aliases, ensure_ascii=False),
                    era,
                    emotional_valence,
                    status,
                    json.dumps(incoming_attrs, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            created = conn.execute(
                "SELECT * FROM memory_items WHERE id = ? AND profile_id = ?",
                (item_id, profile_id),
            ).fetchone()
            assert created is not None
            return self._row_to_memory(created)

        merged_aliases = self._merge_aliases(
            _safe_json_list(existing["aliases_json"]),
            [existing["label"], *incoming_aliases],
        )
        merged_attrs = _safe_json_dict(existing["attributes_json"])
        for k, v in incoming_attrs.items():
            if k == "years" and isinstance(v, list) and isinstance(merged_attrs.get("years"), list):
                merged_attrs["years"] = sorted({*merged_attrs["years"], *v})
            else:
                merged_attrs[k] = v

        new_mention = int(existing["mention_count"]) + (1 if increment_mention else 0)
        new_era = era if era is not None else existing["era"]
        new_valence = (
            emotional_valence
            if emotional_valence != "neutral"
            else existing["emotional_valence"]
        )

        cur_status = existing["status"]
        if cur_status in ("resolved", "deferred", "archived") and not allow_reopen_terminal:
            new_status = cur_status
        elif promote_to_explored and cur_status == "active":
            new_status = "explored"
        elif allow_reopen_terminal:
            new_status = status
        else:
            new_status = cur_status

        conn.execute(
            """
            UPDATE memory_items
            SET aliases_json = ?,
                era = ?,
                emotional_valence = ?,
                mention_count = ?,
                status = ?,
                attributes_json = ?,
                updated_at = ?
            WHERE id = ? AND profile_id = ?
            """,
            (
                json.dumps(merged_aliases, ensure_ascii=False),
                new_era,
                new_valence,
                new_mention,
                new_status,
                json.dumps(merged_attrs, ensure_ascii=False),
                now,
                existing["id"],
                profile_id,
            ),
        )
        updated = conn.execute(
            "SELECT * FROM memory_items WHERE id = ? AND profile_id = ?",
            (existing["id"], profile_id),
        ).fetchone()
        assert updated is not None
        return self._row_to_memory(updated)

    def list_memories(
        self,
        profile_id: str,
        item_type: str | None = None,
        status: str | None = None,
    ) -> list[MemoryItemOut]:
        clean_type = item_type.strip() if isinstance(item_type, str) and item_type.strip() else None
        clean_status = status.strip() if isinstance(status, str) and status.strip() else None
        if clean_type is not None and clean_type not in _VALID_ITEM_TYPES:
            raise BiographerAppError(
                422,
                "INVALID_MEMORY_TYPE",
                f"Unsupported memory item_type '{clean_type}'.",
            )
        if clean_status is not None and clean_status not in _VALID_STATUSES:
            raise BiographerAppError(
                422,
                "INVALID_MEMORY_STATUS",
                f"Unsupported memory status '{clean_status}'.",
            )

        with closing(get_connection(self.config.db_path)) as conn:
            self._ensure_profile_exists(conn, profile_id)
            sql = [
                "SELECT * FROM memory_items WHERE profile_id = ?",
            ]
            params: list[Any] = [profile_id]
            if clean_type is not None:
                sql.append("AND item_type = ?")
                params.append(clean_type)
            if clean_status is not None:
                sql.append("AND status = ?")
                params.append(clean_status)
            sql.append("ORDER BY mention_count DESC, updated_at DESC, id ASC")
            rows = conn.execute(" ".join(sql), tuple(params)).fetchall()
            return [self._row_to_memory(row) for row in rows]

    def create_memory(self, profile_id: str, payload: MemoryItemCreate) -> MemoryItemOut:
        nfc_label = self.language.normalize_nfc(payload.label).strip()
        if not nfc_label:
            raise BiographerAppError(
                422,
                "INVALID_MEMORY_LABEL",
                "Memory label must not be empty or whitespace.",
            )
        valence = payload.emotional_valence.strip() or "neutral"
        attrs = dict(payload.attributes)
        if payload.script_form:
            attrs.setdefault("script_form", payload.script_form.strip())

        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    self._ensure_profile_exists(conn, profile_id)
                    item = self._upsert_memory_row(
                        conn,
                        profile_id=profile_id,
                        item_type=payload.item_type,
                        label=nfc_label,
                        canonical_key=payload.canonical_key,
                        era=payload.era,
                        emotional_valence=valence,
                        status=payload.status,
                        attributes=attrs,
                        increment_mention=True,
                        allow_reopen_terminal=True,
                    )
                    lang_mode = self.language.detect_script_mode(item.label, "auto")
                    log_out = batch.stage_in_tx(
                        conn,
                        profile_id=profile_id,
                        speaker="user",
                        source="api",
                        event_type="memory.created",
                        raw_text=item.label,
                        session_id=None,
                        is_final=True,
                        language=lang_mode,
                        metadata={
                            "memory_item_id": item.id,
                            "item_type": item.item_type,
                            "canonical_key": item.canonical_key,
                            "status": item.status,
                            "mention_count": item.mention_count,
                        },
                    )
                    batch.stage_provenance_in_tx(
                        conn,
                        profile_id=profile_id,
                        target_type="memory_item",
                        target_id=item.id,
                        source_kind="manual",
                        target_excerpt=item.label,
                        session_id=None,
                        transcript_log_id=log_out.id,
                        source_quote=payload.label,
                        source_timestamp=log_out.created_at,
                        source_timestamp_ms=log_out.timestamp_ms,
                    )
            batch.flush_after_commit()
            return item

    def update_memory(
        self, profile_id: str, item_id: str, payload: MemoryItemUpdate
    ) -> MemoryItemOut:
        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    self._ensure_profile_exists(conn, profile_id)
                    existing = conn.execute(
                        """
                        SELECT *
                        FROM memory_items
                        WHERE id = ? AND profile_id = ?
                        """,
                        (item_id, profile_id),
                    ).fetchone()
                    if existing is None:
                        raise BiographerAppError(
                            404,
                            "MEMORY_NOT_FOUND",
                            f"Memory item '{item_id}' was not found for profile '{profile_id}'.",
                        )

                    new_label = existing["label"]
                    aliases = _safe_json_list(existing["aliases_json"])
                    if "label" in payload.model_fields_set and payload.label is not None:
                        cleaned = self.language.normalize_nfc(payload.label).strip()
                        if not cleaned:
                            raise BiographerAppError(
                                422,
                                "INVALID_MEMORY_LABEL",
                                "Memory label must not be empty or whitespace.",
                            )
                        new_label = cleaned
                        aliases = self._merge_aliases(aliases, [cleaned])

                    new_era = (
                        payload.era if "era" in payload.model_fields_set else existing["era"]
                    )
                    new_valence = existing["emotional_valence"]
                    if payload.emotional_valence is not None:
                        cleaned_val = payload.emotional_valence.strip()
                        if not cleaned_val:
                            raise BiographerAppError(
                                422,
                                "INVALID_VALENCE",
                                "emotional_valence must not be empty.",
                            )
                        new_valence = cleaned_val

                    new_status = (
                        payload.status if payload.status is not None else existing["status"]
                    )
                    new_attrs = (
                        dict(payload.attributes)
                        if payload.attributes is not None
                        else _safe_json_dict(existing["attributes_json"])
                    )
                    now = _utc_now()

                    conn.execute(
                        """
                        UPDATE memory_items
                        SET label = ?,
                            aliases_json = ?,
                            era = ?,
                            emotional_valence = ?,
                            status = ?,
                            attributes_json = ?,
                            updated_at = ?
                        WHERE id = ? AND profile_id = ?
                        """,
                        (
                            new_label,
                            json.dumps(aliases, ensure_ascii=False),
                            new_era,
                            new_valence,
                            new_status,
                            json.dumps(new_attrs, ensure_ascii=False),
                            now,
                            item_id,
                            profile_id,
                        ),
                    )
                    updated = conn.execute(
                        "SELECT * FROM memory_items WHERE id = ? AND profile_id = ?",
                        (item_id, profile_id),
                    ).fetchone()
                    assert updated is not None
                    item = self._row_to_memory(updated)
                    lang_mode = self.language.detect_script_mode(item.label, "auto")
                    batch.stage_in_tx(
                        conn,
                        profile_id=profile_id,
                        speaker="user",
                        source="api",
                        event_type="memory.updated",
                        raw_text=item.label,
                        session_id=None,
                        is_final=True,
                        language=lang_mode,
                        metadata={
                            "memory_item_id": item.id,
                            "item_type": item.item_type,
                            "canonical_key": item.canonical_key,
                            "status": item.status,
                            "previous_status": existing["status"],
                        },
                    )
            batch.flush_after_commit()
            return item

    def delete_memory(self, profile_id: str, item_id: str) -> None:
        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    self._ensure_profile_exists(conn, profile_id)
                    row = conn.execute(
                        """
                        SELECT id, label, item_type
                        FROM memory_items
                        WHERE id = ? AND profile_id = ?
                        """,
                        (item_id, profile_id),
                    ).fetchone()
                    if row is None:
                        raise BiographerAppError(
                            404,
                            "MEMORY_NOT_FOUND",
                            f"Memory item '{item_id}' was not found for profile '{profile_id}'.",
                        )
                    conn.execute(
                        """
                        DELETE FROM provenance_links
                        WHERE profile_id = ?
                          AND target_type = 'memory_item'
                          AND target_id = ?
                        """,
                        (profile_id, item_id),
                    )
                    cur = conn.execute(
                        """
                        DELETE FROM memory_items
                        WHERE id = ? AND profile_id = ?
                        """,
                        (item_id, profile_id),
                    )
                    if cur.rowcount == 0:
                        raise BiographerAppError(
                            404,
                            "MEMORY_NOT_FOUND",
                            f"Memory item '{item_id}' was not found for profile '{profile_id}'.",
                        )
                    lang_mode = self.language.detect_script_mode(row["label"], "auto")
                    batch.stage_in_tx(
                        conn,
                        profile_id=profile_id,
                        speaker="user",
                        source="api",
                        event_type="memory.deleted",
                        raw_text=row["label"],
                        session_id=None,
                        is_final=True,
                        language=lang_mode,
                        metadata={
                            "deleted_memory_id": item_id,
                            "label": row["label"],
                            "item_type": row["item_type"],
                        },
                    )
            batch.flush_after_commit()

    def _match_threads_to_defer(
        self,
        conn: sqlite3.Connection,
        profile_id: str,
        session_id: str,
        nfc_text: str,
    ) -> list[sqlite3.Row]:
        text_ascii, text_other = self._alias_tokens(nfc_text)
        text_content = {t for t in text_ascii if t not in _GRAMMATICAL_JOINERS}

        threads = conn.execute(
            """
            SELECT *
            FROM memory_items
            WHERE profile_id = ?
              AND item_type = 'open_thread'
              AND status IN ('active', 'explored')
            ORDER BY updated_at DESC, created_at DESC
            """,
            (profile_id,),
        ).fetchall()
        if not threads:
            return []

        thread_by_id = {row["id"]: row for row in threads}
        matched_ids: list[str] = []
        # 1. Explicit entity/topic overlap with user's skip utterance
        for row in threads:
            forms = [row["label"], *_safe_json_list(row["aliases_json"])]
            row_ascii: set[str] = set()
            row_other: set[str] = set()
            for form in forms:
                fa, fo = self._alias_tokens(form)
                row_ascii.update(fa)
                row_other.update(fo)
            row_content = {t for t in row_ascii if t not in _GRAMMATICAL_JOINERS}
            if (text_content & row_content) or (text_other & row_other):
                matched_ids.append(row["id"])

        # 2. Lead thread targeted or prompted in the current session (defer lead only, never bulk)
        if not matched_ids:
            sess_row = conn.execute(
                """
                SELECT target_thread_ids_json
                FROM sessions
                WHERE id = ? AND profile_id = ?
                """,
                (session_id, profile_id),
            ).fetchone()
            if sess_row is not None:
                for tid in _safe_json_list(sess_row["target_thread_ids_json"]):
                    if tid in thread_by_id:
                        matched_ids.append(tid)
                        break
            if not matched_ids:
                prompted_here = [
                    row["id"]
                    for row in threads
                    if row["last_prompted_session_id"] == session_id
                ]
                if prompted_here:
                    matched_ids.append(prompted_here[0])

        # 3. Fallback: most recently prompted thread across profile, or most recent active/explored
        if not matched_ids:
            prompted_any = [
                row["id"] for row in threads if row["last_prompted_session_id"] is not None
            ]
            matched_ids.append(prompted_any[0] if prompted_any else threads[0]["id"])

        return [thread_by_id[tid] for tid in matched_ids if tid in thread_by_id]

    def _defer_matching_threads(
        self,
        conn: sqlite3.Connection,
        profile_id: str,
        session_id: str,
        nfc_text: str,
    ) -> list[MemoryItemOut]:
        matched_rows = self._match_threads_to_defer(conn, profile_id, session_id, nfc_text)
        if not matched_rows:
            return []

        now = _utc_now()
        deferred_out: list[MemoryItemOut] = []
        for row in matched_rows:
            tid = row["id"]
            conn.execute(
                """
                UPDATE memory_items
                SET status = 'deferred',
                    emotional_valence = 'guarded',
                    updated_at = ?
                WHERE id = ? AND profile_id = ?
                """,
                (now, tid, profile_id),
            )
            updated = conn.execute(
                "SELECT * FROM memory_items WHERE id = ? AND profile_id = ?",
                (tid, profile_id),
            ).fetchone()
            if updated is not None:
                deferred_out.append(self._row_to_memory(updated))
        return deferred_out

    def _infer_era(self, nfc_text: str, matched_triggers: set[str], affect_tag: AffectTag) -> LifeEra | None:
        for tok in matched_triggers:
            if tok in _ERA_TRIGGER_MAP:
                return _ERA_TRIGGER_MAP[tok]

        tokens = _TOKEN_SCAN_RE.findall(nfc_text)
        for tok in tokens:
            ascii_toks, _ = self._alias_tokens(tok)
            for atok in ascii_toks:
                if atok in _ERA_TRIGGER_MAP:
                    return _ERA_TRIGGER_MAP[atok]

        if affect_tag == "struggle_conflict" and ({"mehnat", "sangharsh", "kamai"} & matched_triggers):
            return "career"
        if {"nani", "nana", "dadi", "dada", "school"} & matched_triggers and affect_tag != "grief_loss":
            return "bachpan"
        if {"maa", "papa", "ghar", "parivar"} & matched_triggers:
            return "family"
        return None

    def _extract_candidates(
        self, nfc_text: str, affect_tag: AffectTag
    ) -> tuple[list[tuple[MemoryItemType, str, str | None]], LifeEra | None, list[int]]:
        """Extract typed (item_type, surface_label, explicit_key) candidates and era/years."""
        raw_tokens = _TOKEN_SCAN_RE.findall(nfc_text)
        years = sorted({int(m.group(1)) for m in _YEAR_RE.finditer(nfc_text)})

        candidates: list[tuple[MemoryItemType, str, str | None]] = []
        seen_keys: set[tuple[MemoryItemType, str]] = set()
        matched_triggers: set[str] = set()

        def add_candidate(
            item_type: MemoryItemType,
            surface: str,
            explicit_key: str | None = None,
        ) -> None:
            clean_surface = surface.strip()
            if not clean_surface:
                return
            ckey = self._derive_canonical_key(clean_surface, explicit_key)
            if (item_type, ckey) not in seen_keys:
                seen_keys.add((item_type, ckey))
                candidates.append((item_type, clean_surface, explicit_key))

        # 1. Token-level cross-script concept extraction via LanguageService.build_search_aliases
        for tok in raw_tokens:
            if tok.isdigit():
                continue
            ascii_toks, _ = self._alias_tokens(tok)
            matched_triggers.update(ascii_toks)

            if ascii_toks & _PERSON_TRIGGERS:
                add_candidate("person", tok)
            if ascii_toks & _PLACE_TRIGGERS:
                add_candidate("place", tok)
            if ascii_toks & _SENSORY_TRIGGERS:
                add_candidate("sensory_cue", tok)
            if ascii_toks & _THEME_TRIGGERS:
                add_candidate("theme", tok)

        # 2. Proper-noun person & place pattern extraction
        for pattern in (
            _LATIN_PERSON_AFTER_RE,
            _LATIN_PERSON_BEFORE_RE,
            _DEVA_PERSON_AFTER_RE,
            _DEVA_PERSON_BEFORE_RE,
        ):
            for match in pattern.finditer(nfc_text):
                name = match.group(1).strip()
                if name.casefold() not in _PROPER_NON_ENTITY_WORDS and len(name) >= 2:
                    add_candidate("person", name)

        for pattern in (_LATIN_PLACE_AFTER_RE, _LATIN_PLACE_BEFORE_RE, _DEVA_PLACE_AFTER_RE):
            for match in pattern.finditer(nfc_text):
                place = match.group(1).strip()
                p_ascii, _ = self._alias_tokens(place)
                if (
                    place.casefold() not in _PROPER_NON_ENTITY_WORDS
                    and not (p_ascii & _PERSON_TRIGGERS)
                    and not (p_ascii & set(_ERA_TRIGGER_MAP.keys()))
                    and len(place) >= 3
                ):
                    add_candidate("place", place)

        # 3. Era & style preferences
        detected_era = self._infer_era(nfc_text, matched_triggers, affect_tag)
        if detected_era is not None:
            era_surface = detected_era.capitalize()
            for tok in raw_tokens:
                tok_ascii, _ = self._alias_tokens(tok)
                if any(_ERA_TRIGGER_MAP.get(a) == detected_era for a in tok_ascii):
                    if detected_era == "bachpan" and (tok_ascii & {"bachpan"}):
                        era_surface = tok
                        break
                    if detected_era != "bachpan":
                        era_surface = tok
                        break
            add_candidate("era", era_surface, explicit_key=detected_era)

        lowered = nfc_text.casefold()
        if "hinglish mein" in lowered or "hinglish me" in lowered:
            add_candidate("style_pref", "Hinglish", explicit_key="hinglish_pref")
        elif "hindi mein" in lowered or "हिंदी में" in nfc_text:
            add_candidate("style_pref", "Hindi", explicit_key="hindi_pref")
        elif (
            "in english" in lowered
            or "english mein" in lowered
            or "english me" in lowered
            or "only english" in lowered
            or "अंग्रेजी में" in nfc_text
            or "अंग्रेज़ी में" in nfc_text
        ):
            add_candidate("style_pref", "English", explicit_key="english_pref")

        return candidates, detected_era, years

    @staticmethod
    def _stage_memory_provenance_if_absent(
        conn: sqlite3.Connection,
        batch: TranscriptWriteBatchProtocol,
        *,
        profile_id: str,
        item_id: str,
        item_label: str,
        session_id: str,
        turn_id: str | None,
        transcript_log_id: str | None,
        source_kind: str,
        source_quote: str,
        source_timestamp: str | None,
        source_timestamp_ms: int | None,
    ) -> None:
        existing_link = conn.execute(
            """
            SELECT 1
            FROM provenance_links
            WHERE profile_id = ?
              AND target_type = 'memory_item'
              AND target_id = ?
              AND session_id IS ?
              AND turn_id IS ?
              AND transcript_log_id IS ?
            LIMIT 1
            """,
            (profile_id, item_id, session_id, turn_id, transcript_log_id),
        ).fetchone()
        if existing_link is not None:
            return
        batch.stage_provenance_in_tx(
            conn,
            profile_id=profile_id,
            target_type="memory_item",
            target_id=item_id,
            source_kind=source_kind,
            target_excerpt=item_label,
            session_id=session_id,
            turn_id=turn_id,
            transcript_log_id=transcript_log_id,
            source_quote=source_quote,
            source_timestamp=source_timestamp,
            source_timestamp_ms=source_timestamp_ms,
        )

    def extract_and_upsert(
        self,
        profile_id: str,
        session_id: str,
        text: str,
        affect_tag: AffectTag,
        turn_id: str | None = None,
        transcript_log_id: str | None = None,
        source_quote: str | None = None,
        source_timestamp: str | None = None,
        source_timestamp_ms: int | None = None,
    ) -> list[MemoryItemOut]:
        nfc_text = self.language.normalize_nfc(text).strip()
        valence = _AFFECT_TO_VALENCE.get(affect_tag, "neutral")
        resolved_quote = source_quote or nfc_text[:280]
        source_kind = "turn" if turn_id else "transcript_log"

        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            result_items: list[MemoryItemOut] = []
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    self._ensure_profile_exists(conn, profile_id)
                    sess_row = conn.execute(
                        "SELECT id FROM sessions WHERE id = ? AND profile_id = ?",
                        (session_id, profile_id),
                    ).fetchone()
                    if sess_row is None:
                        raise BiographerAppError(
                            404,
                            "SESSION_NOT_FOUND",
                            f"Session '{session_id}' was not found for profile '{profile_id}'.",
                        )

                    if not nfc_text:
                        return []

                    if affect_tag == "hesitant_skip":
                        deferred_items = self._defer_matching_threads(
                            conn, profile_id, session_id, nfc_text
                        )
                        for item in deferred_items:
                            self._stage_memory_provenance_if_absent(
                                conn,
                                batch,
                                profile_id=profile_id,
                                item_id=item.id,
                                item_label=item.label,
                                session_id=session_id,
                                turn_id=turn_id,
                                transcript_log_id=transcript_log_id,
                                source_kind=source_kind,
                                source_quote=resolved_quote,
                                source_timestamp=source_timestamp,
                                source_timestamp_ms=source_timestamp_ms,
                            )
                        result_items = deferred_items
                    else:
                        candidates, detected_era, years = self._extract_candidates(
                            nfc_text, affect_tag
                        )
                        attrs: dict[str, Any] = {"last_session_id": session_id}
                        if years:
                            attrs["years"] = years

                        upserted: list[MemoryItemOut] = []
                        people: list[MemoryItemOut] = []
                        places: list[MemoryItemOut] = []
                        cues: list[MemoryItemOut] = []
                        themes: list[MemoryItemOut] = []

                        for item_type, surface, explicit_key in candidates:
                            item = self._upsert_memory_row(
                                conn,
                                profile_id=profile_id,
                                item_type=item_type,
                                label=surface,
                                canonical_key=explicit_key,
                                era=detected_era,
                                emotional_valence=valence,
                                status="active",
                                attributes=attrs,
                            )
                            upserted.append(item)
                            if item_type == "person":
                                people.append(item)
                            elif item_type == "place":
                                places.append(item)
                            elif item_type == "sensory_cue":
                                cues.append(item)
                            elif item_type == "theme":
                                themes.append(item)

                        # Promote any open_thread prompted in this session to 'explored' on substantive reply
                        promoted_rows: list[sqlite3.Row] = []
                        if len(nfc_text) >= 15:
                            promoted_rows = conn.execute(
                                """
                                SELECT id, label
                                FROM memory_items
                                WHERE profile_id = ?
                                  AND item_type = 'open_thread'
                                  AND status = 'active'
                                  AND last_prompted_session_id = ?
                                """,
                                (profile_id, session_id),
                            ).fetchall()
                            if promoted_rows:
                                conn.execute(
                                    """
                                    UPDATE memory_items
                                    SET status = 'explored',
                                        updated_at = ?
                                    WHERE profile_id = ?
                                      AND item_type = 'open_thread'
                                      AND status = 'active'
                                      AND last_prompted_session_id = ?
                                    """,
                                    (_utc_now(), profile_id, session_id),
                                )

                        # Synthesize/upsert a cross-script open_thread from the strongest anchors
                        thread_label: str | None = None
                        if people and places:
                            thread_label = f"{people[0].label} — {places[0].label}"
                        elif people and cues:
                            thread_label = f"{people[0].label} — {cues[0].label}"
                        elif places and themes:
                            thread_label = f"{places[0].label} — {themes[0].label}"
                        elif people:
                            thread_label = people[0].label
                        elif places:
                            thread_label = places[0].label
                        elif themes:
                            thread_label = themes[0].label
                        elif cues:
                            thread_label = cues[0].label

                        if thread_label:
                            # If an existing open_thread was prompted in an earlier session, promote active->explored
                            cand_key = self._derive_canonical_key(thread_label)
                            existing_thread = self._find_matching_row(
                                conn, profile_id, "open_thread", cand_key, thread_label
                            )
                            should_explore = bool(
                                existing_thread is not None
                                and existing_thread["status"] == "active"
                                and (
                                    existing_thread["last_prompted_session_id"] is not None
                                    or int(existing_thread["mention_count"]) >= 1
                                )
                            )
                            thread_item = self._upsert_memory_row(
                                conn,
                                profile_id=profile_id,
                                item_type="open_thread",
                                label=thread_label,
                                era=detected_era,
                                emotional_valence=valence,
                                status="active",
                                attributes=attrs,
                                promote_to_explored=should_explore,
                            )
                            upserted.append(thread_item)

                        for item in upserted:
                            self._stage_memory_provenance_if_absent(
                                conn,
                                batch,
                                profile_id=profile_id,
                                item_id=item.id,
                                item_label=item.label,
                                session_id=session_id,
                                turn_id=turn_id,
                                transcript_log_id=transcript_log_id,
                                source_kind=source_kind,
                                source_quote=resolved_quote,
                                source_timestamp=source_timestamp,
                                source_timestamp_ms=source_timestamp_ms,
                            )
                        for prow in promoted_rows:
                            self._stage_memory_provenance_if_absent(
                                conn,
                                batch,
                                profile_id=profile_id,
                                item_id=prow["id"],
                                item_label=prow["label"],
                                session_id=session_id,
                                turn_id=turn_id,
                                transcript_log_id=transcript_log_id,
                                source_kind=source_kind,
                                source_quote=resolved_quote,
                                source_timestamp=source_timestamp,
                                source_timestamp_ms=source_timestamp_ms,
                            )
                        result_items = upserted
            batch.flush_after_commit()
            return result_items

    def _build_blocked_entity_matcher(
        self, memories: list[MemoryItemOut]
    ) -> Callable[[MemoryItemType, str, str, list[str] | None], bool]:
        blocked_items = [
            m for m in memories if m.status in ("resolved", "deferred", "archived")
        ]
        blocked_keys = {(m.item_type, m.canonical_key) for m in blocked_items}
        blocked_canonical_keys = {m.canonical_key for m in blocked_items}
        blocked_labels_fold = {m.label.casefold() for m in blocked_items}
        blocked_thread_groups: list[set[str]] = []
        blocked_item_group_lists: list[tuple[MemoryItemOut, list[list[set[str]]]]] = []
        for bm in blocked_items:
            form_groups: list[list[set[str]]] = []
            for form in [bm.label, *bm.aliases]:
                fg = self._content_token_alias_groups(form)
                if fg:
                    form_groups.append(fg)
                    if bm.item_type == "open_thread":
                        blocked_thread_groups.extend(fg)
            blocked_item_group_lists.append((bm, form_groups))

        def _is_blocked(
            item_type: MemoryItemType,
            canonical_key: str,
            label: str,
            aliases: list[str] | None = None,
        ) -> bool:
            if (item_type, canonical_key) in blocked_keys:
                return True
            if canonical_key in blocked_canonical_keys:
                return True
            forms = [label, *(aliases or [])]
            for form in forms:
                clean = form.strip()
                if not clean:
                    continue
                if clean.casefold() in blocked_labels_fold:
                    return True
                item_groups = self._content_token_alias_groups(clean)
                if not item_groups:
                    continue
                for bm, bm_form_groups in blocked_item_group_lists:
                    if bm.item_type == item_type and any(
                        self._groups_match_bijective(item_groups, fg)
                        for fg in bm_form_groups
                    ):
                        return True
                if item_type != "open_thread" and blocked_thread_groups:
                    if all(
                        any(ig & bg for bg in blocked_thread_groups)
                        for ig in item_groups
                    ):
                        return True
            return False

        return _is_blocked

    def preview_turn_memories(
        self,
        profile_id: str,
        session_id: str,
        text: str,
        affect_tag: AffectTag,
    ) -> list[MemoryItemOut]:
        """Read-only candidate memory preview (or matching open_threads on hesitant_skip)."""
        nfc_text = self.language.normalize_nfc(text).strip()
        valence = _AFFECT_TO_VALENCE.get(affect_tag, "neutral")

        with closing(get_connection(self.config.db_path)) as conn:
            self._ensure_profile_exists(conn, profile_id)
            sess_row = conn.execute(
                "SELECT id FROM sessions WHERE id = ? AND profile_id = ?",
                (session_id, profile_id),
            ).fetchone()
            if sess_row is None:
                raise BiographerAppError(
                    404,
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' was not found for profile '{profile_id}'.",
                )

            if not nfc_text:
                return []

            if affect_tag == "hesitant_skip":
                matched_rows = self._match_threads_to_defer(
                    conn, profile_id, session_id, nfc_text
                )
                return [self._row_to_memory(row) for row in matched_rows]

            existing_rows = conn.execute(
                """
                SELECT *
                FROM memory_items
                WHERE profile_id = ?
                ORDER BY mention_count DESC, created_at ASC, id ASC
                """,
                (profile_id,),
            ).fetchall()
            all_memories = [self._row_to_memory(row) for row in existing_rows]
            is_blocked = self._build_blocked_entity_matcher(all_memories)

            candidates, detected_era, years = self._extract_candidates(
                nfc_text, affect_tag
            )
            attrs: dict[str, Any] = {"last_session_id": session_id}
            if years:
                attrs["years"] = years

            now = _utc_now()
            previewed: list[MemoryItemOut] = []
            people: list[MemoryItemOut] = []
            places: list[MemoryItemOut] = []
            cues: list[MemoryItemOut] = []
            themes: list[MemoryItemOut] = []

            def _preview_candidate(
                item_type: MemoryItemType,
                surface: str,
                explicit_key: str | None = None,
            ) -> MemoryItemOut | None:
                clean_label = self.language.normalize_nfc(surface).strip()
                if not clean_label:
                    return None
                derived_key = self._derive_canonical_key(clean_label, explicit_key)
                existing = self._find_matching_row(
                    conn, profile_id, item_type, derived_key, clean_label
                )
                if existing is not None:
                    item = self._row_to_memory(existing)
                    if item.status in ("deferred", "resolved", "archived") or is_blocked(
                        item.item_type, item.canonical_key, item.label, item.aliases
                    ):
                        return None
                    merged_aliases = self._merge_aliases(
                        item.aliases, [item.label, clean_label]
                    )
                    merged_attrs = dict(item.attributes)
                    merged_attrs["last_session_id"] = session_id
                    if years:
                        prev_years = merged_attrs.get("years")
                        if isinstance(prev_years, list):
                            merged_attrs["years"] = sorted({*prev_years, *years})
                        else:
                            merged_attrs["years"] = list(years)
                    new_era = detected_era if detected_era is not None else item.era
                    new_valence = (
                        valence if valence != "neutral" else item.emotional_valence
                    )
                    return item.model_copy(
                        update={
                            "aliases": merged_aliases,
                            "era": new_era,
                            "emotional_valence": new_valence,
                            "attributes": merged_attrs,
                        }
                    )

                if is_blocked(item_type, derived_key, clean_label, [clean_label]):
                    return None
                return MemoryItemOut(
                    id=str(
                        uuid.uuid5(
                            uuid.NAMESPACE_DNS,
                            f"preview:{profile_id}:{item_type}:{derived_key}",
                        )
                    ),
                    profile_id=profile_id,
                    item_type=item_type,
                    canonical_key=derived_key,
                    label=clean_label,
                    aliases=[clean_label],
                    era=detected_era,
                    emotional_valence=valence,
                    mention_count=1,
                    status="active",
                    last_prompted_session_id=None,
                    attributes=dict(attrs),
                    created_at=now,
                    updated_at=now,
                )

            for item_type, surface, explicit_key in candidates:
                item = _preview_candidate(item_type, surface, explicit_key)
                if item is None:
                    continue
                previewed.append(item)
                if item.item_type == "person":
                    people.append(item)
                elif item.item_type == "place":
                    places.append(item)
                elif item.item_type == "sensory_cue":
                    cues.append(item)
                elif item.item_type == "theme":
                    themes.append(item)

            thread_label: str | None = None
            if people and places:
                thread_label = f"{people[0].label} — {places[0].label}"
            elif people and cues:
                thread_label = f"{people[0].label} — {cues[0].label}"
            elif places and themes:
                thread_label = f"{places[0].label} — {themes[0].label}"
            elif people:
                thread_label = people[0].label
            elif places:
                thread_label = places[0].label
            elif themes:
                thread_label = themes[0].label
            elif cues:
                thread_label = cues[0].label

            if thread_label:
                thread_item = _preview_candidate("open_thread", thread_label)
                if thread_item is not None:
                    previewed.append(thread_item)

            return previewed

    def _build_blocked_text_matcher(
        self, memories: list[MemoryItemOut]
    ) -> Callable[[str | None], bool]:
        blocked_keys: set[str] = set()
        blocked_exact_forms: set[str] = set()
        blocked_tokens: set[str] = set()

        for mem in memories:
            if mem.status not in ("deferred", "resolved", "archived"):
                continue
            if mem.canonical_key:
                blocked_keys.add(mem.canonical_key.strip().casefold())
            strong_tokens: set[str] = set()
            weak_tokens: set[str] = set()
            forms = [mem.label, *mem.aliases, mem.canonical_key.replace("_", " ")]
            for form in forms:
                nfc_form = self.language.normalize_nfc(form).strip()
                if not nfc_form:
                    continue
                blocked_exact_forms.add(nfc_form.casefold())
                cand_tokens = set(_TOKEN_SCAN_RE.findall(nfc_form))
                cand_tokens.update(self.language.build_search_aliases(nfc_form).split())
                for tok in cand_tokens:
                    low = tok.casefold()
                    if low in _BLOCKED_TEXT_STOPWORDS:
                        continue
                    if len(low) < 3 and (low.isascii() or len(low) < 2):
                        continue
                    if low in _BLOCKED_WEAK_TOKENS:
                        weak_tokens.add(low)
                    else:
                        strong_tokens.add(low)
            blocked_tokens.update(strong_tokens if strong_tokens else weak_tokens)

        def _text_mentions_blocked(text: str | None) -> bool:
            if not text:
                return False
            nfc = self.language.normalize_nfc(text).strip()
            if not nfc:
                return False
            fold = nfc.casefold()
            if fold in blocked_exact_forms or fold in blocked_keys:
                return True
            normalized = nfc.replace("_", " ")
            tokens: set[str] = {t.casefold() for t in _TOKEN_SCAN_RE.findall(normalized)}
            tokens.update(
                t.casefold()
                for t in self.language.build_search_aliases(normalized).split()
            )
            return bool(tokens & blocked_tokens)

        return _text_mentions_blocked

    @staticmethod
    def _era_display(
        era: LifeEra, lang_style: Literal["hindi", "hinglish", "english"]
    ) -> str:
        return _ERA_DISPLAY_LABELS.get(lang_style, _ERA_DISPLAY_LABELS["hinglish"]).get(
            era, str(era)
        )

    def plan_next_session(self, profile_id: str) -> SessionGoalPlanOut:
        with closing(get_connection(self.config.db_path)) as conn:
            profile_row = self._ensure_profile_exists(conn, profile_id)
            pref_lang = profile_row["preferred_language"] or "auto"

            session_rows = conn.execute(
                """
                SELECT id, session_number, session_goal, opening_hook, target_thread_ids_json
                FROM sessions
                WHERE profile_id = ?
                ORDER BY session_number ASC, created_at ASC
                """,
                (profile_id,),
            ).fetchall()

            session_number = max(
                len(session_rows) + 1,
                max((int(r["session_number"]) for r in session_rows), default=0) + 1,
            )
            prior_hooks = {r["opening_hook"] for r in session_rows if r["opening_hook"]}
            prior_goals = {r["session_goal"] for r in session_rows if r["session_goal"]}
            session_idx_by_id = {r["id"]: idx for idx, r in enumerate(session_rows)}
            last_session_id = session_rows[-1]["id"] if session_rows else None
            last_lead_id: str | None = None
            lead_targeted_counts: dict[str, int] = {}
            last_lead_pos: dict[str, int] = {}
            sessions_with_leads: set[str] = set()
            for idx, srow in enumerate(session_rows):
                tids = _safe_json_list(srow["target_thread_ids_json"])
                if tids:
                    sessions_with_leads.add(srow["id"])
                    lead_tid = tids[0]
                    lead_targeted_counts[lead_tid] = lead_targeted_counts.get(lead_tid, 0) + 1
                    last_lead_pos[lead_tid] = idx
                    if idx == len(session_rows) - 1:
                        last_lead_id = lead_tid

            memory_rows = conn.execute(
                """
                SELECT *
                FROM memory_items
                WHERE profile_id = ?
                ORDER BY mention_count DESC, created_at ASC, id ASC
                """,
                (profile_id,),
            ).fetchall()
            chapter_rows = conn.execute(
                "SELECT DISTINCT era FROM chapters WHERE profile_id = ?",
                (profile_id,),
            ).fetchall()
            turn_rows = conn.execute(
                """
                SELECT session_id, role, text
                FROM turns
                WHERE profile_id = ?
                ORDER BY created_at ASC, turn_index ASC
                """,
                (profile_id,),
            ).fetchall()

            memories = [self._row_to_memory(r) for r in memory_rows]
            skipped_deferred_count = sum(1 for m in memories if m.status == "deferred")
            is_entity_blocked = self._build_blocked_entity_matcher(memories)
            text_mentions_blocked = self._build_blocked_text_matcher(memories)

            chapter_eras: set[str] = {
                str(r["era"])
                for r in chapter_rows
                if r["era"] and str(r["era"]) in _ALL_LIFE_ERAS
            }
            memory_eras: set[str] = {
                str(m.era)
                for m in memories
                if m.era and str(m.era) in _ALL_LIFE_ERAS
            } | {
                str(m.canonical_key)
                for m in memories
                if m.item_type == "era" and m.canonical_key in _ALL_LIFE_ERAS
            }
            covered_or_blocked_eras = memory_eras | chapter_eras
            unexplored_eras: list[LifeEra] = [
                era for era in _ALL_LIFE_ERAS if era not in covered_or_blocked_eras
            ]

            prior_user_turn_count = sum(
                1 for r in turn_rows if r["role"] == "user" and str(r["text"]).strip()
            )

            eligible = [
                m
                for m in memories
                if m.status in ("active", "explored")
                and not is_entity_blocked(m.item_type, m.canonical_key, m.label, None)
                and not text_mentions_blocked(m.label)
            ]

            open_threads = [m for m in eligible if m.item_type == "open_thread"]
            has_any_open_thread = any(m.item_type == "open_thread" for m in memories)
            non_thread_entities = [
                m
                for m in eligible
                if m.item_type in ("person", "place", "theme", "sensory_cue", "era")
            ]

            def rotation_key(item: MemoryItemOut) -> tuple[Any, ...]:
                if last_lead_id is not None:
                    was_lead_last = int(item.id == last_lead_id)
                else:
                    was_lead_last = int(
                        last_session_id is not None
                        and item.last_prompted_session_id == last_session_id
                    )

                if item.id in lead_targeted_counts:
                    prior_lead_count = lead_targeted_counts[item.id]
                    recency = last_lead_pos[item.id]
                elif (
                    item.last_prompted_session_id is not None
                    and item.last_prompted_session_id not in sessions_with_leads
                ):
                    prior_lead_count = 1
                    recency = session_idx_by_id.get(item.last_prompted_session_id, 0)
                else:
                    prior_lead_count = 0
                    recency = -1

                status_rank = 0 if item.status == "active" else 1
                return (
                    was_lead_last,
                    prior_lead_count,
                    recency,
                    status_rank,
                    -item.mention_count,
                    item.created_at,
                    item.id,
                )

            candidate_pool = open_threads if has_any_open_thread else non_thread_entities
            pool = sorted(candidate_pool, key=rotation_key)
            targets = pool[:3]
            target_thread_ids = [t.id for t in targets]

            # Determine 3-way output language style ("hindi" | "hinglish" | "english")
            pref = (pref_lang or "hinglish").strip().lower()
            if pref == "hindi":
                lang_style: Literal["hindi", "hinglish", "english"] = "hindi"
            elif pref == "english":
                lang_style = "english"
            elif pref == "hinglish":
                lang_style = "hinglish"
            else:
                sample_text = " ".join(t.label for t in targets)
                if _DEVANAGARI_RE.search(sample_text):
                    lang_style = "hindi"
                elif (
                    sample_text.strip()
                    and self.language.resolve_adaptive_language(
                        sample_text, requested="hinglish"
                    )
                    == "english"
                ):
                    lang_style = "english"
                else:
                    lang_style = "hinglish"

            safe_bridge_eras: list[LifeEra] = [
                era
                for era in unexplored_eras
                if not text_mentions_blocked(era)
                and not text_mentions_blocked(self._era_display(era, lang_style))
            ]
            bridge_era: LifeEra | None = safe_bridge_eras[0] if safe_bridge_eras else None

            if not targets:
                return self._build_cold_start_plan(
                    profile_id=profile_id,
                    session_number=session_number,
                    lang_style=lang_style,
                    skipped_deferred_count=skipped_deferred_count,
                    prior_hooks=prior_hooks,
                    prior_goals=prior_goals,
                    unexplored_eras=unexplored_eras,
                    bridge_era=bridge_era,
                    text_mentions_blocked=text_mentions_blocked,
                )

            lead = targets[0]
            secondary = targets[1] if len(targets) > 1 else None
            cues = [
                m
                for m in eligible
                if m.item_type == "sensory_cue"
                and m.id != lead.id
                and not text_mentions_blocked(m.label)
            ]
            places = [
                m
                for m in eligible
                if m.item_type == "place"
                and m.id != lead.id
                and not text_mentions_blocked(m.label)
            ]
            people = [
                m
                for m in eligible
                if m.item_type == "person"
                and m.id != lead.id
                and not text_mentions_blocked(m.label)
            ]

            supporting_cue = cues[0].label if cues else (places[0].label if places else None)
            extra_anchor = (
                secondary.label
                if secondary is not None and not text_mentions_blocked(secondary.label)
                else (people[0].label if people else supporting_cue)
            )
            is_repeated_or_explored = (
                lead.status == "explored"
                or lead_targeted_counts.get(lead.id, 0) >= 1
            )

            session_goal = self._compose_unique_goal(
                session_number=session_number,
                lead=lead,
                extra_anchor=extra_anchor,
                lang_style=lang_style,
                prior_goals=prior_goals,
                bridge_era=bridge_era,
                is_repeated_or_explored=is_repeated_or_explored,
                text_mentions_blocked=text_mentions_blocked,
            )
            opening_hook = self._compose_unique_hook(
                session_number=session_number,
                lead=lead,
                supporting_cue=supporting_cue,
                extra_anchor=extra_anchor,
                lang_style=lang_style,
                prior_hooks=prior_hooks,
                bridge_era=bridge_era,
                is_repeated_or_explored=is_repeated_or_explored,
                has_prior_turns=prior_user_turn_count > 0,
                text_mentions_blocked=text_mentions_blocked,
            )
            suggestions = self._compose_suggestions(
                targets=targets,
                cues=cues,
                lang_style=lang_style,
                session_number=session_number,
                bridge_era=bridge_era,
                text_mentions_blocked=text_mentions_blocked,
            )

            return SessionGoalPlanOut(
                profile_id=profile_id,
                session_number=session_number,
                session_goal=session_goal,
                opening_hook=opening_hook,
                target_thread_ids=target_thread_ids,
                adaptive_suggestions=suggestions,
                skipped_deferred_count=skipped_deferred_count,
                unexplored_eras=unexplored_eras,
            )

    @classmethod
    def _build_cold_start_plan(
        cls,
        *,
        profile_id: str,
        session_number: int,
        lang_style: Literal["hindi", "hinglish", "english"],
        skipped_deferred_count: int,
        prior_hooks: set[str],
        prior_goals: set[str],
        unexplored_eras: list[LifeEra] | None = None,
        bridge_era: LifeEra | None = None,
        text_mentions_blocked: Callable[[str | None], bool] | None = None,
    ) -> SessionGoalPlanOut:
        is_blocked = text_mentions_blocked or (lambda _t: False)
        resolved_unexplored = (
            list(unexplored_eras) if unexplored_eras is not None else list(_ALL_LIFE_ERAS)
        )
        era_label = (
            cls._era_display(bridge_era, lang_style)
            if bridge_era is not None
            else None
        )

        if session_number == 1:
            if lang_style == "hindi":
                goal_candidates = [
                    f"सत्र {session_number}: परिचय, परिवार की जड़ों और आपकी जीवन-पुस्तिका की शांत शुरुआत।",
                    f"सत्र {session_number}: आपके शुरुआती दिनों, घर और परिवार की प्रिय यादों को सुनना।",
                    f"सत्र {session_number}: आपकी कहानी की सहज शुरुआत — आपका परिचय, परिवार और शुरुआती पल।",
                ]
                hook_candidates = [
                    "नमस्ते! मैं आपका जीवन-कथा साथी हूँ — हम बिल्कुल आपकी सहज गति से चलेंगे और आपकी बातों से धीरे-धीरे आपकी जीवन-पुस्तिका तैयार होगी। शुरुआत के लिए, क्या आप अपना परिचय देना चाहेंगे — आपका बचपन किस शहर या घर में बीता और परिवार में कौन-कौन थे?",
                    "नमस्ते! आपका स्वागत है — यहाँ कोई जल्दबाज़ी नहीं है, आप अपनी पसंद की गति से अपनी जीवन-पुस्तिका के पन्ने जोड़ सकते हैं। आइए आपके परिचय और जड़ों से शुरू करते हैं: आप कहाँ पले-बढ़े और घर का माहौल कैसा था?",
                    "नमस्ते! आज हम आपकी जीवन-कथा की शांत शुरुआत कर रहे हैं, जिसे हम आगे अध्यायों में संजोएंगे। पहले अपने बारे में बताइए — आपके शुरुआती साल कहाँ गुज़रे और आपके परिवार में कौन-कौन रहे?",
                ]
                suggestions = [
                    "अपना संक्षिप्त परिचय और अपने जन्मस्थान या बचपन के शहर के बारे में बताइए।",
                    "अपने बचपन के घर, आँगन और परिवार के सदस्यों के बारे में साझा कीजिए।",
                    "परिवार या शुरुआती दिनों के किस व्यक्ति का आपके जीवन पर सबसे गहरा असर रहा?",
                ]
            elif lang_style == "english":
                goal_candidates = [
                    f"Session {session_number}: Warm introduction, your roots, and beginning your life story book at your own pace.",
                    f"Session {session_number}: Getting to know your background, family home, and earliest memories.",
                    f"Session {session_number}: Opening your life story gently with your roots and early family life.",
                ]
                hook_candidates = [
                    "Welcome. I am your biographer companion, and we will move entirely at your own pace as your stories gradually take shape into a personal life book. To begin gently, could you introduce yourself and tell me where your roots are — where you grew up and who was in your family home?",
                    "Hello and welcome. There is no rush at all here; together we will gather your memories into chapters of your life book. To start, how would you like to introduce yourself, your hometown, and the household you grew up in?",
                    "Welcome to your first session. Whenever you feel comfortable, we will weave your spoken memories into your story — let us begin with your roots and earliest home.",
                ]
                suggestions = [
                    "Introduce yourself briefly — where you were born or spent your early years.",
                    "Describe your childhood home, neighborhood, and the family members around you.",
                    "Who in your early life left the deepest impression through their kindness or wisdom?",
                ]
            else:
                goal_candidates = [
                    f"Session {session_number}: Aapka parichay, parivar ki jadein aur aapki jeevan-pustika ki shant shuruat.",
                    f"Session {session_number}: Aapke shuruati dinon, ghar aur parivar ke logon ko samajhna.",
                    f"Session {session_number}: Aapki kahani ki sahaj shuruat — parichay, mool aur bachpan ki yaadein.",
                ]
                hook_candidates = [
                    "Namaste! Main aapka biographer saathi hoon — hum bilkul aapki sahaj raftar se chalenge, aur aapki baaton se dheere-dheere aapki jeevan-kahani ki kitab taiyar hogi. Shuruat ke liye, kya aap apna parichay dena chahenge — aapka bachpan kis shehar ya ghar mein beeta aur parivar mein kaun-kaun the?",
                    "Namaste! Aapka swagat hai — yahan koi jaldi nahi hai, aap apni marzi ki raftar se apni kahani ke adhyay jod sakte hain. Aaiye aapke parichay aur jadon se shuru karte hain: aap kahan pale-badhe aur ghar ka mahaul kaisa tha?",
                    "Namaste! Aaj hum aapki jeevan-katha ki shant shuruat kar rahe hain. Sabse pehle apne baare mein batayein — aapke shuruati saal kahan guzre aur parivar mein kaun-kaun log the?",
                ]
                suggestions = [
                    "Apna parichay aur apne janmasthan ya bachpan ke shehar ke baare mein batayein.",
                    "Apne bachpan ke ghar, mohalle aur parivar ke sadasyon ke baare mein saajha karein.",
                    "Shuruati dinon mein kis vyakti se aapko sabse zyada sneh aur seekh mili?",
                ]
        else:
            if lang_style == "hindi":
                era_phrase_hi = (
                    f"'{era_label}' वाले हिस्से" if era_label else "किसी नए पड़ाव"
                )
                goal_candidates = [
                    f"सत्र {session_number}: आपके जीवन के {era_phrase_hi} और अनकहे अनुभवों को आगे सुनना।",
                    f"सत्र {session_number}: आपकी जीवन-यात्रा के नए अध्यायों और यादों से जुड़ना।",
                    f"सत्र {session_number}: आपकी सुविधानुसार अगले जीवन-अनुभवों को संजोना।",
                ]
                hook_candidates = [
                    f"नमस्ते! सत्र {session_number} में हम बिल्कुल आपकी सहज गति से आगे बढ़ेंगे — आज आप अपने जीवन के {era_phrase_hi} या किसी नई याद के बारे में क्या साझा करना चाहेंगे?",
                    f"सत्र {session_number} में आपका स्वागत है। आज आप किस नए अनुभव, प्रिय मित्र या महत्वपूर्ण मोड़ की कहानी सुनाना चाहेंगे?",
                    f"आइए सत्र {session_number} में आपकी जीवन-यात्रा के एक नए पन्ने से जुड़ते हैं — कौन-सी याद आज आपके मन में सबसे ताज़ा है?",
                ]
                suggestions = [
                    f"अपने जीवन के {era_phrase_hi} से जुड़ा कोई यादगार अनुभव साझा कीजिए।",
                    "किसी पुराने मित्र, मार्गदर्शक या महत्वपूर्ण निर्णय का किस्सा बताइए।",
                    "ऐसा कोई पल जिसने आपके जीवन की दिशा या सोच को बदल दिया?",
                ]
                safe_fallback_goal = f"सत्र {session_number}: आपकी सुविधानुसार जीवन-कथा के अगले अनुभव सुनना।"
                safe_fallback_hook = f"सत्र {session_number} में हम आपकी सुविधा के अनुसार चलेंगे — आज आप किस नई बात को साझा करना चाहेंगे?"
            elif lang_style == "english":
                era_phrase_en = (
                    f"your {era_label}" if era_label else "a new chapter of your journey"
                )
                goal_candidates = [
                    f"Session {session_number}: Exploring {era_phrase_en} and fresh chapters of your life story.",
                    f"Session {session_number}: Continuing your story with new people, milestones, and reflections.",
                    f"Session {session_number}: Listening at your own pace to the next chapter you wish to share.",
                ]
                hook_candidates = [
                    f"Welcome back to Session {session_number}. Whenever you feel ready, would you like to explore {era_phrase_en} or share another memory from your journey?",
                    f"In Session {session_number}, we can share whichever path feels right to you — what story, turning point, or quiet memory comes to mind today?",
                    f"Thank you for continuing your story in Session {session_number}. Which chapter or memory would you like to share next at your own pace?",
                ]
                suggestions = [
                    f"Share a memorable moment from {era_phrase_en}.",
                    "Tell a story about an old friend, mentor, or turning point in your life.",
                    "Reflect on a quiet lesson or decision that shaped your path.",
                ]
                safe_fallback_goal = f"Session {session_number}: Continuing your life story at your own pace."
                safe_fallback_hook = f"Welcome back to Session {session_number}. At your own pace, which new memory or reflection would you like to share today?"
            else:
                era_phrase_hg = (
                    f"'{era_label}' daur" if era_label else "kisi naye padav"
                )
                goal_candidates = [
                    f"Session {session_number}: Aapke jeevan ke {era_phrase_hg} aur naye anubhavon ko aage sunna.",
                    f"Session {session_number}: Aapki kahani ke agle adhyayon aur ankahe kisson se judna.",
                    f"Session {session_number}: Aapki sahajta ke saath jeevan ke kisi naye mod ko samajhna.",
                ]
                hook_candidates = [
                    f"Namaste! Session {session_number} mein hum aapki sahaj raftar se aage badhenge — aaj aap apne jeevan ke {era_phrase_hg} ya kisi nayi yaad ke baare mein kya baantna chahenge?",
                    f"Session {session_number} mein aapka swagat hai. Aaj aap kis naye mod, purane dost ya kisi khaas faisle ka kissa sunana chahenge?",
                    f"Aaiye Session {session_number} mein aapki kahani ke ek naye panne par chalte hain — aaj kaun-si baat aapke mann mein sabse kareeb hai?",
                ]
                suggestions = [
                    f"Apne jeevan ke {era_phrase_hg} se juda koi yaadgar kissa batayein.",
                    "Kisi purane dost, mentor ya kisi ahem mod ki kahani saajha karein.",
                    "Koi aisi seekh ya anubhav jisne aapke nazariye ko gehra kiya?",
                ]
                safe_fallback_goal = f"Session {session_number}: Aapki sahajta ke saath agle anubhavon ko sunna."
                safe_fallback_hook = f"Namaste! Session {session_number} mein aap apni sahajta se koi nayi yaad ya anubhav baant sakte hain — aaj kis baat se shuru karein?"

            goal_candidates = [g for g in goal_candidates if not is_blocked(g)] or [safe_fallback_goal]
            hook_candidates = [h for h in hook_candidates if not is_blocked(h)] or [safe_fallback_hook]
            suggestions = [s for s in suggestions if not is_blocked(s)]

        goal = next((g for g in goal_candidates if g not in prior_goals), goal_candidates[0])
        hook = next((h for h in hook_candidates if h not in prior_hooks), hook_candidates[0])
        return SessionGoalPlanOut(
            profile_id=profile_id,
            session_number=session_number,
            session_goal=goal,
            opening_hook=hook,
            target_thread_ids=[],
            adaptive_suggestions=suggestions[:3],
            skipped_deferred_count=skipped_deferred_count,
            unexplored_eras=resolved_unexplored,
        )

    @classmethod
    def _compose_unique_goal(
        cls,
        *,
        session_number: int,
        lead: MemoryItemOut,
        extra_anchor: str | None,
        lang_style: Literal["hindi", "hinglish", "english"],
        prior_goals: set[str],
        bridge_era: LifeEra | None = None,
        is_repeated_or_explored: bool = False,
        text_mentions_blocked: Callable[[str | None], bool] | None = None,
    ) -> str:
        is_blocked = text_mentions_blocked or (lambda _t: False)
        safe_extra = extra_anchor if extra_anchor and not is_blocked(extra_anchor) else None
        era_hint = f" ({lead.era})" if lead.era else ""
        era_label = (
            cls._era_display(bridge_era, lang_style)
            if bridge_era is not None
            else None
        )
        is_grief = lead.emotional_valence in ("tender_grief", "grief_loss")

        priority_goal: str | None = None
        if lang_style == "hindi":
            templates = [
                f"सत्र {session_number}: '{lead.label}'{era_hint} से जुड़ी यादों को गहराई से जानना।",
                f"सत्र {session_number}: '{lead.label}' के अनछुए पहलुओं और भावनाओं को सुनना।",
                f"सत्र {session_number}: '{lead.label}' के साथ '{safe_extra or 'आपके सफ़र'}' के अनुभव जोड़ना।",
            ]
            if session_number > 1 and is_repeated_or_explored and era_label and not is_grief:
                priority_goal = f"सत्र {session_number}: '{lead.label}' की यादों को आगे बढ़ाना और '{era_label}' के दौर से जुड़ना।"
            safe_fallback = f"सत्र {session_number}: '{lead.label}' से जुड़ी यादों को सहजता से सुनना।"
        elif lang_style == "english":
            templates = [
                f"Session {session_number}: Exploring memories around '{lead.label}'{era_hint} in greater depth.",
                f"Session {session_number}: Following new threads and feelings connected to '{lead.label}'.",
                f"Session {session_number}: Connecting '{lead.label}' with '{safe_extra or 'your life journey'}'.",
            ]
            if session_number > 1 and is_repeated_or_explored and era_label and not is_grief:
                priority_goal = f"Session {session_number}: Deepening memories around '{lead.label}' and gently bridging toward your {era_label}."
            safe_fallback = f"Session {session_number}: Exploring memories around '{lead.label}' at your own pace."
        else:
            templates = [
                f"Session {session_number}: '{lead.label}'{era_hint} se judi yaadon ko gehrai se samajhna.",
                f"Session {session_number}: '{lead.label}' ke naye pehluon aur kisson ko aage badhana.",
                f"Session {session_number}: '{lead.label}' ke saath '{safe_extra or 'aapke safar'}' ke anubhav jodna.",
            ]
            if session_number > 1 and is_repeated_or_explored and era_label and not is_grief:
                priority_goal = f"Session {session_number}: '{lead.label}' ke agle pehluon ko samajhna aur '{era_label}' ki or badhna."
            safe_fallback = f"Session {session_number}: '{lead.label}' se judi yaadon ko sahajta se samajhna."

        idx = (session_number - 1) % len(templates)
        ordered = templates[idx:] + templates[:idx]
        if priority_goal is not None:
            ordered = [priority_goal, *ordered]
        filtered = [c for c in ordered if not is_blocked(c)] or [safe_fallback]
        for cand in filtered:
            if cand not in prior_goals:
                return cand
        return f"{filtered[0]} (#{session_number})"

    @classmethod
    def _compose_unique_hook(
        cls,
        *,
        session_number: int,
        lead: MemoryItemOut,
        supporting_cue: str | None,
        extra_anchor: str | None,
        lang_style: Literal["hindi", "hinglish", "english"],
        prior_hooks: set[str],
        bridge_era: LifeEra | None = None,
        is_repeated_or_explored: bool = False,
        has_prior_turns: bool = False,
        text_mentions_blocked: Callable[[str | None], bool] | None = None,
    ) -> str:
        is_blocked = text_mentions_blocked or (lambda _t: False)
        safe_cue = supporting_cue if supporting_cue and not is_blocked(supporting_cue) else None
        safe_extra = extra_anchor if extra_anchor and not is_blocked(extra_anchor) else None
        cue_part_hi = f" और '{safe_cue}'" if safe_cue else ""
        cue_part_hg = f" aur '{safe_cue}'" if safe_cue else ""
        cue_part_en = f" and '{safe_cue}'" if safe_cue else ""
        is_grief = lead.emotional_valence in ("tender_grief", "grief_loss")
        era_label = (
            cls._era_display(bridge_era, lang_style)
            if bridge_era is not None
            else None
        )

        priority_hook: str | None = None
        if lang_style == "hindi":
            if is_grief:
                templates = [
                    f"सत्र {session_number} में हम बिल्कुल आपकी गति से चलेंगे — अगर आप सहज हों, तो क्या आप '{lead.label}' से जुड़ी कोई कोमल या सुकून देने वाली याद साझा करना चाहेंगे?",
                    f"'{lead.label}' से जुड़ी भावनाएँ बहुत गहरी हैं। आप जब भी सहज महसूस करें, क्या कोई शांत पल या सीख याद करना चाहेंगे?",
                ]
            else:
                templates = [
                    f"पिछली बार आपने '{lead.label}' का ज़िक्र किया था — आज आप उससे जुड़े किस पल को सबसे पहले याद करना चाहेंगे?",
                    f"सत्र {session_number} की शुरुआत '{lead.label}'{cue_part_hi} से करते हैं: उस दौर का माहौल या कोई ख़ास बात आज भी कैसी लगती है?",
                    f"आपकी कहानी में '{lead.label}' बहुत ख़ास है{f' और {safe_extra} भी' if safe_extra else ''} — उस समय की कौन-सी छोटी-सी बात आपको आज भी याद है?",
                ]
                if session_number > 1 and is_repeated_or_explored and era_label:
                    priority_hook = f"पिछली बातचीत में '{lead.label}'{cue_part_hi} का ज़िक्र आया था — आज आप उसका कौन-सा अनकहा पल जोड़ना चाहेंगे, या अपने '{era_label}' के दौर की ओर बढ़ना चाहेंगे?"
                elif session_number > 1 and has_prior_turns:
                    priority_hook = f"पिछली बात को आगे बढ़ाते हुए — '{lead.label}'{cue_part_hi} से जुड़े किस दृश्य, आवाज़ या व्यक्ति की याद आज सबसे पहले आती है?"
            safe_fallback = f"'{lead.label}' से जुड़ी कोई सहज याद आप जब चाहें साझा कर सकते हैं।"
        elif lang_style == "english":
            if is_grief:
                templates = [
                    f"In Session {session_number}, we will go completely at your own pace — if it feels comfortable, would you like to share a gentle or comforting memory of '{lead.label}'.",
                    f"The feelings around '{lead.label}' run deep. Whenever you feel ready, is there a quiet moment or lesson from that time you would like to remember together.",
                ]
            else:
                templates = [
                    f"Last time you shared about '{lead.label}' — which memory from that part of your life comes to mind first today?",
                    f"Let us begin Session {session_number} with '{lead.label}'{cue_part_en}: what warm detail or memory from that time comes back to you?",
                    f"'{lead.label}' holds a special place in your story{f', alongside {safe_extra}' if safe_extra else ''} — what small detail from those days still stays with you?",
                ]
                if session_number > 1 and is_repeated_or_explored and era_label:
                    priority_hook = f"Earlier we touched on '{lead.label}'{cue_part_en} — is there one more specific memory you would like to share there, or would you like to explore your {era_label} today?"
                elif session_number > 1 and has_prior_turns:
                    priority_hook = f"Continuing from the memory you shared around '{lead.label}'{cue_part_en} — which scene, voice, or person from those days do you remember most clearly?"
            safe_fallback = f"Whenever you feel ready in Session {session_number}, what gentle memory around '{lead.label}' comes to mind?"
        else:
            if is_grief:
                templates = [
                    f"Session {session_number} mein hum bilkul aapki raftar se chalenge — agar aap sahaj hon, to kya aap '{lead.label}' se judi koi sukoon dene wali yaad baantna chahenge?",
                    f"'{lead.label}' se judi bhavnayein bahut gehri hain. Aap jab bhi sahaj mehsoos karein, us samay ki koi pyaari aadat ya seekh baantna chahenge?",
                ]
            else:
                templates = [
                    f"Pichhli baat-cheet mein aapne '{lead.label}' ka zikr kiya tha — aaj aap usse jude kis pal ko sabse pehle yaad karna chahenge?",
                    f"Session {session_number} ki shuruat '{lead.label}'{cue_part_hg} se karte hain: us daur ka mahaul aur koi khaas kissa aap kaise yaad karte hain?",
                    f"Aapki kahani mein '{lead.label}' bahut khaas hai{f' aur {safe_extra} bhi' if safe_extra else ''} — us samay ki kaun-si chhoti-si baat aaj bhi aapko yaad aati hai?",
                ]
                if session_number > 1 and is_repeated_or_explored and era_label:
                    priority_hook = f"Pichhli baar '{lead.label}'{cue_part_hg} ki baat hui thi — aaj aap uska koi ankaha pehlu batana chahenge, ya apne '{era_label}' ke dinon ki taraf badhna chahenge?"
                elif session_number > 1 and has_prior_turns:
                    priority_hook = f"Pichhli baat ko aage badhate hue — '{lead.label}'{cue_part_hg} ke daur ka kaun-sa khaas drishya ya vyakti aaj sabse pehle yaad aata hai?"
            safe_fallback = f"Session {session_number} mein aap jab sahaj hon, '{lead.label}' se judi koi yaad baant sakte hain?"

        idx = (session_number - 1) % len(templates)
        ordered = templates[idx:] + templates[:idx]
        if priority_hook is not None:
            ordered = [priority_hook, *ordered]
        filtered = [c for c in ordered if not is_blocked(c)] or [safe_fallback]
        for cand in filtered:
            if cand not in prior_hooks:
                return cand
        prefix = f"[सत्र {session_number}]" if lang_style == "hindi" else f"[Session {session_number}]"
        return f"{prefix} {filtered[0]}"

    @classmethod
    def _compose_suggestions(
        cls,
        *,
        targets: list[MemoryItemOut],
        cues: list[MemoryItemOut],
        lang_style: Literal["hindi", "hinglish", "english"],
        session_number: int = 1,
        bridge_era: LifeEra | None = None,
        text_mentions_blocked: Callable[[str | None], bool] | None = None,
    ) -> list[str]:
        is_blocked = text_mentions_blocked or (lambda _t: False)
        suggestions: list[str] = []
        has_grief = any(
            t.emotional_valence in ("tender_grief", "grief_loss") for t in targets[:2]
        )

        def _append_safe(text: str) -> None:
            if not is_blocked(text) and text not in suggestions:
                suggestions.append(text)

        for idx, item in enumerate(targets[:2]):
            if item.emotional_valence in ("tender_grief", "grief_loss"):
                if lang_style == "hindi":
                    _append_safe(
                        f"'{item.label}' से जुड़ी कोई शांत या स्नेह भरी याद, जिसे आप सहजता से साझा कर सकें।"
                    )
                elif lang_style == "english":
                    _append_safe(
                        f"A quiet or tender memory of '{item.label}' that feels comfortable to share at your own pace."
                    )
                else:
                    _append_safe(
                        f"'{item.label}' se judi koi shant ya sneh bhari yaad, jise aap sahajta se baant sakein."
                    )
            else:
                if lang_style == "hindi":
                    _append_safe(
                        f"'{item.label}' के बारे में कोई अनकहा किस्सा या उस समय की खास भावना बताइए।"
                    )
                elif lang_style == "english":
                    _append_safe(
                        f"Share an untold story or feeling connected to '{item.label}'."
                    )
                else:
                    _append_safe(
                        f"'{item.label}' ke baare mein koi ankaha kissa ya us samay ka ehsaas batayein."
                    )
            if idx == 0 and cues:
                cue_label = cues[0].label
                if lang_style == "hindi":
                    _append_safe(f"'{cue_label}' से जुड़ी खुशबू, स्वाद या दृश्य याद कीजिए।")
                elif lang_style == "english":
                    _append_safe(
                        f"Recall a familiar scent, taste, or scene connected with '{cue_label}'."
                    )
                else:
                    _append_safe(
                        f"'{cue_label}' se judi khushbu, swaad ya mahaul ko yaad kijiye."
                    )

        if session_number > 1 and bridge_era is not None and not has_grief and len(suggestions) < 3:
            era_label = cls._era_display(bridge_era, lang_style)
            if lang_style == "hindi":
                _append_safe(
                    f"अगर आपका मन हो, तो अपने '{era_label}' के दौर से जुड़ा कोई नया किस्सा भी साझा कर सकते हैं।"
                )
            elif lang_style == "english":
                _append_safe(
                    f"Whenever you feel ready, we could also share a story from your {era_label}."
                )
            else:
                _append_safe(
                    f"Agar aapka mann ho, to aap apne '{era_label}' ke daur se juda koi naya kissa bhi baant sakte hain."
                )

        if len(suggestions) < 3:
            if lang_style == "hindi":
                _append_safe("उस दौर में आपके साथ कौन-से लोग थे जिन्होंने आपको हिम्मत या खुशी दी?")
            elif lang_style == "english":
                _append_safe("Who stood beside you during those days and gave you strength or joy?")
            else:
                _append_safe("Us daur mein aapke saath kaun-se log the jinhone aapko himmat ya khushi di?")
        return suggestions[:3]
