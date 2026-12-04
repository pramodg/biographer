"""Conversational Hinglish & Hindi biographer orchestration engine (M5-biographer)."""

from __future__ import annotations

import inspect
import json
import re
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Literal

from app.config import (
    DEFAULT_LIVE_MODELS,
    DEFAULT_PROVIDER_MODELS,
    AppConfig,
    is_masked_hint,
    redact_secrets,
    resolve_env_key,
)
from app.db.schema import begin_immediate, get_connection
from app.schemas.api import (
    AffectTag,
    BiographerAppError,
    LanguageMode,
    LifeEra,
    MemoryItemOut,
    ProviderName,
    SessionCreate,
    SessionDetailOut,
    SessionOut,
    SessionPauseOut,
    SessionPauseRequest,
    SessionResumeOut,
    SessionResumeRequest,
    TranscriptLogOut,
    TranscriptStatus,
    TurnCreate,
    TurnOut,
    TurnPairOut,
)
from app.services.interfaces import (
    AudioServiceProtocol,
    LanguageServiceProtocol,
    LLMProviderClientProtocol,
    MemoryServiceProtocol,
    StoreProtocol,
    TranscriptLogServiceProtocol,
)
from app.services.transcript_logs import TranscriptLogService

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_DEVANAGARI_WORD_RE = re.compile(r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+")
_LATIN_LETTER_TOKEN_RE = re.compile(r"[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*")
_TOKEN_RE = re.compile(r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+|[A-Za-z0-9]+")
_YEAR_RE = re.compile(r"\b(19[3-9]\d|20[0-2]\d)\b")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[।?!.])\s+")

_ALL_LIFE_ERAS: tuple[LifeEra, ...] = (
    "bachpan",
    "youth",
    "career",
    "family",
    "milestones",
    "reflections",
)

_ERA_PROGRESSION_LABELS: dict[str, dict[LifeEra, str]] = {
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

_KEYWORD_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "aaj",
        "aap",
        "aapka",
        "aapke",
        "aapki",
        "about",
        "achha",
        "all",
        "and",
        "apna",
        "apne",
        "apni",
        "are",
        "aur",
        "baad",
        "baare",
        "baat",
        "bada",
        "bade",
        "badi",
        "bahut",
        "baje",
        "bhi",
        "bilkul",
        "but",
        "chahta",
        "chahte",
        "chaliye",
        "chhod",
        "chhodo",
        "chhota",
        "chhote",
        "chhoti",
        "chodo",
        "din",
        "dino",
        "dinon",
        "ek",
        "for",
        "from",
        "gaya",
        "gaye",
        "gayi",
        "hai",
        "hain",
        "ham",
        "hum",
        "humne",
        "hua",
        "hue",
        "hui",
        "in",
        "is",
        "itna",
        "jab",
        "jaise",
        "jaisa",
        "jise",
        "kab",
        "kabhi",
        "kaisa",
        "kaise",
        "kaisi",
        "kal",
        "kam",
        "kar",
        "karna",
        "karni",
        "karte",
        "karti",
        "kaun",
        "ke",
        "ki",
        "kisi",
        "ko",
        "koi",
        "kuch",
        "kya",
        "lagta",
        "lagte",
        "lagti",
        "liye",
        "main",
        "maine",
        "mat",
        "mein",
        "mera",
        "mere",
        "meri",
        "mil",
        "mila",
        "mili",
        "mujhe",
        "nahi",
        "nahin",
        "nhi",
        "of",
        "on",
        "padta",
        "padti",
        "par",
        "pehle",
        "pehla",
        "pehli",
        "phir",
        "raha",
        "rahe",
        "rahi",
        "rahte",
        "rehta",
        "rehte",
        "rehti",
        "sab",
        "sabse",
        "samay",
        "se",
        "si",
        "skip",
        "tab",
        "tha",
        "the",
        "thi",
        "thin",
        "this",
        "to",
        "toh",
        "unka",
        "unke",
        "unki",
        "unhone",
        "us",
        "use",
        "waqt",
        "was",
        "were",
        "with",
        "woh",
        "wo",
        "yah",
        "yahan",
        "yeh",
        "yes",
        "zyada",
        "अपने",
        "अपनी",
        "अभी",
        "आज",
        "आप",
        "आपका",
        "आपके",
        "आपकी",
        "इस",
        "उनका",
        "उनके",
        "उनकी",
        "उस",
        "एक",
        "और",
        "कम",
        "करना",
        "करनी",
        "करते",
        "कुछ",
        "के",
        "को",
        "क्या",
        "गया",
        "गई",
        "गयी",
        "गये",
        "छोटा",
        "छोटी",
        "छोटे",
        "ज़्यादा",
        "था",
        "थी",
        "थीं",
        "थे",
        "दिन",
        "नहीं",
        "पर",
        "फिर",
        "बड़ा",
        "बड़ी",
        "बड़े",
        "बहुत",
        "बात",
        "बारे",
        "भी",
        "में",
        "मेरा",
        "मेरे",
        "मेरी",
        "मैं",
        "मैंने",
        "मुझे",
        "यहाँ",
        "यह",
        "रहता",
        "रहती",
        "रहते",
        "रहा",
        "रही",
        "रहे",
        "लिए",
        "वह",
        "वो",
        "समय",
        "से",
        "हम",
        "हमें",
        "हाँ",
        "ही",
        "हुआ",
        "हुई",
        "हुए",
        "है",
        "हैं",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _has_devanagari(text: str) -> bool:
    return bool(_DEVANAGARI_RE.search(text))


def _build_blocked_memory_filter(
    language: LanguageServiceProtocol, memories: list[MemoryItemOut]
) -> tuple[set[str], set[str], set[str]]:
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
            nfc_form = language.normalize_nfc(form).strip()
            if not nfc_form:
                continue
            blocked_exact_forms.add(nfc_form.casefold())
            cand_tokens = set(_TOKEN_RE.findall(nfc_form))
            cand_tokens.update(language.build_search_aliases(nfc_form).split())
            for tok in cand_tokens:
                low = tok.casefold()
                if low in _KEYWORD_STOPWORDS:
                    continue
                if len(low) < 3 and (low.isascii() or len(low) < 2):
                    continue
                if low in _BLOCKED_WEAK_TOKENS:
                    weak_tokens.add(low)
                else:
                    strong_tokens.add(low)
        blocked_tokens.update(strong_tokens if strong_tokens else weak_tokens)

    return blocked_keys, blocked_exact_forms, blocked_tokens


def _text_mentions_blocked(
    language: LanguageServiceProtocol,
    text: str | None,
    blocked_keys: set[str],
    blocked_exact_forms: set[str],
    blocked_tokens: set[str],
) -> bool:
    if not text:
        return False
    nfc = language.normalize_nfc(text).strip()
    if not nfc:
        return False
    fold = nfc.casefold()
    if fold in blocked_exact_forms or fold in blocked_keys:
        return True

    normalized_for_tokens = nfc.replace("_", " ")
    tokens: set[str] = {t.casefold() for t in _TOKEN_RE.findall(normalized_for_tokens)}
    tokens.update(
        t.casefold()
        for t in language.build_search_aliases(normalized_for_tokens).split()
    )
    return bool(tokens & blocked_tokens)


def _is_memory_blocked(
    language: LanguageServiceProtocol,
    mem: MemoryItemOut,
    blocked_keys: set[str],
    blocked_exact_forms: set[str],
    blocked_tokens: set[str],
) -> bool:
    if mem.status in ("deferred", "resolved", "archived"):
        return True
    if mem.canonical_key and mem.canonical_key.strip().casefold() in blocked_keys:
        return True
    if _text_mentions_blocked(
        language, mem.label, blocked_keys, blocked_exact_forms, blocked_tokens
    ):
        return True
    return any(
        _text_mentions_blocked(
            language, alias, blocked_keys, blocked_exact_forms, blocked_tokens
        )
        for alias in mem.aliases
    )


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


def _extract_salient_keywords(
    text: str,
    language: LanguageServiceProtocol,
    excluded_aliases: set[str] | None = None,
) -> list[str]:
    """Extract unseen domain words/proper nouns/years for grounded local reflection."""
    nfc = language.normalize_nfc(text)
    excluded = excluded_aliases or set()
    scored: list[tuple[int, int, str]] = []
    seen_fold: set[str] = set()

    for idx, tok in enumerate(_TOKEN_RE.findall(nfc)):
        low = tok.casefold()
        if low in _KEYWORD_STOPWORDS or low in excluded or low in seen_fold:
            continue
        if len(tok) < 3 and not tok.isdigit():
            continue
        if tok.isdigit() and not _YEAR_RE.fullmatch(tok):
            continue
        seen_fold.add(low)
        priority = 1
        if tok[0].isupper() and idx > 0:
            priority = 3
        elif _YEAR_RE.fullmatch(tok):
            priority = 3
        elif len(tok) >= 5:
            priority = 2
        scored.append((priority, -idx, tok))

    scored.sort(reverse=True)
    return [item[2] for item in scored[:5]]


def _pick_non_repeating(
    candidates: list[str],
    prior_assistant_texts: list[str],
    *,
    session_turn_count: int,
) -> str:
    """Pick a reply whose opening or question stem was not already used in this session."""
    if not candidates:
        return ""
    prior_exact = {p.strip().casefold() for p in prior_assistant_texts if p.strip()}
    prior_clauses: set[str] = set()
    for prev in prior_assistant_texts:
        parts = [seg.strip().casefold() for seg in re.split(r"[।.?\n]+", prev) if seg.strip()]
        prior_clauses.update(parts)

    offset = session_turn_count % len(candidates)
    rotated = candidates[offset:] + candidates[:offset]

    # Prefer candidates with zero clause overlap with prior turns
    for cand in rotated:
        norm = cand.strip().casefold()
        if norm in prior_exact:
            continue
        cand_parts = [seg.strip().casefold() for seg in re.split(r"[।.?\n]+", cand) if seg.strip()]
        if not any(part in prior_clauses for part in cand_parts if len(part) >= 18):
            return cand

    # Fallback: prefer any non-exact candidate
    for cand in rotated:
        if cand.strip().casefold() not in prior_exact:
            return cand

    return rotated[0]


class LocalBiographerEngine:
    """Compositional, affect-aware Hinglish & Hindi conversational biographer (zero-key default)."""

    def __init__(self, language: LanguageServiceProtocol) -> None:
        self.language = language

    def compose_audio_only_reply(
        self,
        *,
        requested_lang: LanguageMode,
        prior_assistant_texts: list[str],
        session_turn_count: int,
    ) -> str:
        """Respond warmly & honestly to audio-only local turns without fabricating transcripts (INV-8)."""
        if requested_lang == "hindi":
            candidates = [
                (
                    "आपका वॉइस नोट सुरक्षित सहेज लिया गया है। अभी ऑफ़लाइन लोकल मोड में ऑडियो का स्वतः "
                    "ट्रांसक्रिप्ट नहीं बनाया जाता — अगर आप चाहें तो नीचे मुख्य शब्द या कैप्शन जोड़ सकते हैं, "
                    "या अपनी कहानी की अगली बात साझा कर सकते हैं।"
                ),
                (
                    "धन्यवाद, आपकी आवाज़ की रिकॉर्डिंग सुरक्षित जुड़ गई है। लोकल मोड में हम ऑडियो से अपने आप "
                    "शब्द नहीं गढ़ते — आप चाहें तो इसका संक्षिप्त विवरण लिख सकते हैं, या इसी याद का अगला हिस्सा "
                    "आगे बढ़ा सकते हैं।"
                ),
                (
                    "आपका यह ऑडियो संदेश संजो लिया गया है। जब आप सहज हों, आप चाहें तो इसमें एक छोटा-सा "
                    "कैप्शन जोड़ दें या किसी नई याद के बारे में बताएं।"
                ),
            ]
        elif requested_lang == "english":
            candidates = [
                (
                    "Your voice note has been saved safely. In local offline mode, audio is not automatically "
                    "transcribed into text — if you wish, you can add a brief caption below, or share the next "
                    "memory in your story."
                ),
                (
                    "Thank you, your voice recording is safely stored. Local mode never invents words from audio "
                    "recordings — feel free to type a short note to accompany it, or continue with another memory "
                    "whenever you feel ready."
                ),
                (
                    "Your audio message has been preserved safely. Whenever you feel ready, you can add a brief "
                    "caption or share another moment from your story."
                ),
            ]
        else:
            candidates = [
                (
                    "Aapka voice note surakshit save ho gaya hai. Abhi local offline mode mein audio ka "
                    "transcript apne-aap nahi banaya jata — agar aap chahein to iske saath chhota caption "
                    "jod sakte hain, ya apni kahani ki agli baat aage badha sakte hain."
                ),
                (
                    "Dhanyawad, aapki aawaz ki recording surakshit jud gayi hai. Local mode mein hum bina "
                    "transcription ke shabd nahi banate — aap chahein to mukhya shabd likh sakte hain, ya "
                    "is yaad ka agla pehlu baant sakte hain."
                ),
                (
                    "Aapka audio sandesh surakshit rakh liya gaya hai. Jab aap sahaj hon, aap chhota-sa "
                    "caption likh sakte hain ya kisi aur yaad se baat aage badha sakte hain."
                ),
            ]
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=session_turn_count,
        )

    def compose_reply(
        self,
        *,
        user_text: str,
        user_script_mode: str,
        requested_lang: LanguageMode,
        affect_tag: AffectTag,
        extracted_memories: list[MemoryItemOut],
        all_memories: list[MemoryItemOut],
        prior_turns: list[TurnOut],
        session: SessionOut,
        unexplored_eras: list[LifeEra] | None = None,
    ) -> str:
        del user_script_mode
        prior_assistant_texts = [t.text for t in prior_turns if t.role == "assistant"]
        turn_count = len(prior_turns)

        adaptive_lang = self.language.resolve_adaptive_language(
            user_text, requested_lang
        )
        if adaptive_lang == "hindi" or (
            adaptive_lang == "mixed" and requested_lang == "hindi"
        ):
            reply_style = "hindi"
        elif adaptive_lang == "mixed" and requested_lang == "auto":
            reply_style = "mixed"
        elif adaptive_lang == "english":
            reply_style = "english"
        else:
            reply_style = "hinglish"

        anchors = self._collect_anchors(
            user_text=user_text,
            extracted_memories=extracted_memories,
            all_memories=all_memories,
            reply_style=reply_style,
        )

        # Strict precedence:
        # 1. grief_loss -> 2. hesitant_skip -> 3. struggle_conflict / pride_milestone
        # -> 4. Session 1 Turn 1-2 arc (preserving {focus} when concrete anchors exist)
        # -> 5. Session 2+ progression & unexplored-era bridging
        if affect_tag == "grief_loss":
            return self._compose_grief_reply(
                reply_style=reply_style,
                anchors=anchors,
                prior_assistant_texts=prior_assistant_texts,
                turn_count=turn_count,
            )

        if affect_tag == "hesitant_skip":
            return self._compose_skip_pivot_reply(
                reply_style=reply_style,
                user_text=user_text,
                deferred_items=extracted_memories,
                all_memories=all_memories,
                prior_assistant_texts=prior_assistant_texts,
                turn_count=turn_count,
            )

        if affect_tag == "struggle_conflict":
            return self._compose_struggle_reply(
                reply_style=reply_style,
                anchors=anchors,
                prior_assistant_texts=prior_assistant_texts,
                turn_count=turn_count,
                session=session,
            )

        if affect_tag == "pride_milestone":
            return self._compose_pride_reply(
                reply_style=reply_style,
                anchors=anchors,
                prior_assistant_texts=prior_assistant_texts,
                turn_count=turn_count,
            )

        blocked_keys, blocked_exact, blocked_tokens = _build_blocked_memory_filter(
            self.language, all_memories
        )
        if unexplored_eras is None:
            covered_or_blocked_eras = {
                m.era for m in all_memories if m.era in _ALL_LIFE_ERAS
            } | {
                m.canonical_key
                for m in all_memories
                if m.item_type == "era" and m.canonical_key in _ALL_LIFE_ERAS
            }
            cand_eras: list[LifeEra] = [
                era for era in _ALL_LIFE_ERAS if era not in covered_or_blocked_eras
            ]
        else:
            cand_eras = list(unexplored_eras)

        safe_unexplored_eras: list[LifeEra] = [
            era
            for era in cand_eras
            if not _text_mentions_blocked(
                self.language, era, blocked_keys, blocked_exact, blocked_tokens
            )
            and not _text_mentions_blocked(
                self.language,
                self._era_progression_label(era, reply_style),
                blocked_keys,
                blocked_exact,
                blocked_tokens,
            )
        ]

        if affect_tag == "nostalgia_warm":
            return self._compose_nostalgia_reply(
                reply_style=reply_style,
                anchors=anchors,
                prior_assistant_texts=prior_assistant_texts,
                turn_count=turn_count,
                session=session,
                prior_turns=prior_turns,
                unexplored_eras=safe_unexplored_eras,
            )

        return self._compose_neutral_reply(
            reply_style=reply_style,
            anchors=anchors,
            prior_assistant_texts=prior_assistant_texts,
            turn_count=turn_count,
            session=session,
            prior_turns=prior_turns,
            unexplored_eras=safe_unexplored_eras,
        )

    @staticmethod
    def _era_progression_label(era: LifeEra, reply_style: str) -> str:
        style_key = "hindi" if reply_style == "hindi" else ("english" if reply_style == "english" else "hinglish")
        return _ERA_PROGRESSION_LABELS[style_key].get(era, str(era))

    @classmethod
    def _pick_unoffered_era_label(
        cls,
        unexplored_eras: list[LifeEra] | None,
        reply_style: str,
        prior_assistant_texts: list[str],
    ) -> str | None:
        if not unexplored_eras:
            return None
        for era in unexplored_eras:
            label = cls._era_progression_label(era, reply_style)
            if not any(label.casefold() in p.casefold() for p in prior_assistant_texts):
                return label
        return None

    @staticmethod
    def _has_concrete_anchor(anchors: dict[str, Any]) -> bool:
        return any(
            bool(anchors.get(k))
            for k in ("person", "place", "year", "era", "theme", "cue")
        )

    def _localize_memory_label(
        self, mem: MemoryItemOut, reply_style: str, user_text: str = ""
    ) -> str:
        label = self.language.normalize_nfc(mem.label).strip()
        if reply_style in ("hinglish", "english"):
            if not _has_devanagari(label):
                return label
            roman_aliases = [
                self.language.normalize_nfc(a).strip()
                for a in mem.aliases
                if a.strip() and not _has_devanagari(a)
            ]
            if roman_aliases:
                user_fold = user_text.casefold()
                for alias in roman_aliases:
                    if alias.casefold() in user_fold:
                        return alias
                return roman_aliases[0]
            parts: list[str] = []
            for token in label.split():
                if not _has_devanagari(token):
                    parts.append(token)
                    continue
                aliases = self.language.build_search_aliases(token).split()
                ascii_forms = [a for a in aliases if a.isascii() and a.isalnum()]
                parts.append(ascii_forms[0].capitalize() if ascii_forms else token)
            return " ".join(parts)
        if reply_style == "hindi":
            if _has_devanagari(label):
                return label
            deva_alias = next(
                (
                    self.language.normalize_nfc(a).strip()
                    for a in mem.aliases
                    if a.strip() and _has_devanagari(a)
                ),
                None,
            )
            if deva_alias:
                return deva_alias
        return label

    def _collect_anchors(
        self,
        *,
        user_text: str,
        extracted_memories: list[MemoryItemOut],
        all_memories: list[MemoryItemOut],
        reply_style: str = "hinglish",
    ) -> dict[str, Any]:
        blocked_keys, blocked_exact, blocked_tokens = _build_blocked_memory_filter(
            self.language, all_memories
        )

        people: list[str] = []
        places: list[str] = []
        cues: list[str] = []
        themes: list[str] = []
        eras: list[str] = []
        years: list[int] = []
        known_alias_tokens: set[str] = set(blocked_tokens)

        for mem in extracted_memories:
            for form in (mem.label, *mem.aliases):
                for tok in self.language.build_search_aliases(form).split():
                    known_alias_tokens.add(tok.casefold())
            if _is_memory_blocked(
                self.language, mem, blocked_keys, blocked_exact, blocked_tokens
            ):
                continue
            display_label = self._localize_memory_label(mem, reply_style, user_text)
            if mem.item_type == "person":
                people.append(display_label)
            elif mem.item_type == "place":
                places.append(display_label)
            elif mem.item_type == "sensory_cue":
                cues.append(display_label)
            elif mem.item_type == "theme":
                themes.append(display_label)
            elif mem.item_type == "era":
                eras.append(display_label)

        for yr_match in _YEAR_RE.finditer(user_text):
            yr_val = int(yr_match.group(1))
            if str(yr_val) in blocked_tokens:
                continue
            if yr_val not in years:
                years.append(yr_val)

        raw_keywords = _extract_salient_keywords(
            user_text,
            self.language,
            excluded_aliases=known_alias_tokens,
        )
        keywords = [
            kw
            for kw in raw_keywords
            if not _text_mentions_blocked(
                self.language, kw, blocked_keys, blocked_exact, blocked_tokens
            )
        ]

        # Active unrelated thread available for gentle follow-up if needed
        active_threads = [
            self._localize_memory_label(m, reply_style, user_text)
            for m in all_memories
            if m.item_type == "open_thread"
            and m.status in ("active", "explored")
            and not _is_memory_blocked(
                self.language, m, blocked_keys, blocked_exact, blocked_tokens
            )
        ]

        return {
            "person": people[0] if people else None,
            "people": people,
            "place": places[0] if places else None,
            "cue": cues[0] if cues else None,
            "theme": themes[0] if themes else None,
            "era": eras[0] if eras else None,
            "year": str(years[0]) if years else None,
            "keyword": keywords[0] if keywords else None,
            "keywords": keywords,
            "active_thread": active_threads[0] if active_threads else None,
        }

    @staticmethod
    def _anchor_phrase_hinglish(anchors: dict[str, Any], *, include_cue: bool = True) -> str:
        bits: list[str] = []
        if anchors["year"]:
            bits.append(anchors["year"])
        elif anchors["era"]:
            bits.append(anchors["era"])
        if anchors["place"]:
            bits.append(anchors["place"])
        if anchors["person"]:
            bits.append(anchors["person"])
        if include_cue and anchors["cue"]:
            bits.append(anchors["cue"])
        elif anchors["keyword"] and len(bits) < 2:
            bits.append(anchors["keyword"])

        if not bits:
            return "is yaad"
        if len(bits) == 1:
            return bits[0]
        if len(bits) == 2:
            return f"{bits[0]} aur {bits[1]}"
        return f"{bits[0]}, {bits[1]} aur {bits[2]}"

    @staticmethod
    def _localize_era_anchor(era_label: str, style: str) -> str:
        low = era_label.strip().casefold()
        if style == "hindi":
            return {
                "bachpan": "बचपन",
                "youth": "जवानी",
                "career": "करियर",
                "family": "परिवार",
                "milestones": "पड़ाव",
                "reflections": "अनुभव",
            }.get(low, era_label)
        if style == "english":
            return {
                "bachpan": "childhood",
                "youth": "youth",
                "career": "career",
                "family": "family",
                "milestones": "milestones",
                "reflections": "reflections",
            }.get(low, era_label)
        return era_label

    @staticmethod
    def _anchor_phrase_hindi(anchors: dict[str, Any], *, include_cue: bool = True) -> str:
        bits: list[str] = []
        if anchors["year"]:
            bits.append(anchors["year"])
        elif anchors["era"]:
            bits.append(
                LocalBiographerEngine._localize_era_anchor(anchors["era"], "hindi")
            )
        if anchors["place"]:
            bits.append(anchors["place"])
        if anchors["person"]:
            bits.append(anchors["person"])
        if include_cue and anchors["cue"]:
            bits.append(anchors["cue"])
        elif anchors["keyword"] and len(bits) < 2:
            bits.append(anchors["keyword"])

        if not bits:
            return "इस याद"
        if len(bits) == 1:
            return bits[0]
        if len(bits) == 2:
            return f"{bits[0]} और {bits[1]}"
        return f"{bits[0]}, {bits[1]} और {bits[2]}"

    @staticmethod
    def _anchor_phrase_english(anchors: dict[str, Any], *, include_cue: bool = True) -> str:
        bits: list[str] = []
        if anchors["year"]:
            bits.append(anchors["year"])
        elif anchors["era"]:
            bits.append(
                LocalBiographerEngine._localize_era_anchor(anchors["era"], "english")
            )
        if anchors["place"]:
            bits.append(anchors["place"])
        if anchors["person"]:
            bits.append(anchors["person"])
        if include_cue and anchors["cue"]:
            bits.append(anchors["cue"])
        elif anchors["keyword"] and len(bits) < 2:
            bits.append(anchors["keyword"])

        if not bits:
            return "this memory"
        if len(bits) == 1:
            return bits[0]
        if len(bits) == 2:
            return f"{bits[0]} and {bits[1]}"
        return f"{bits[0]}, {bits[1]}, and {bits[2]}"

    @staticmethod
    def _compose_grief_reply(
        *,
        reply_style: str,
        anchors: dict[str, Any],
        prior_assistant_texts: list[str],
        turn_count: int,
    ) -> str:
        # Strict INV/AC-1 rule: tender condolence, gentle pacing, aap register, ZERO celebratory words or '!'.
        person = anchors["person"]
        place = anchors["place"]
        if reply_style == "hindi":
            subj = f"{person} से जुड़ा " if person else ""
            person_poss = f"{person} की" if person else "उनकी"
            place_note = f" ({place} के उस समय का)" if place else ""
            candidates = [
                (
                    f"यह सुनकर मन बहुत भारी हो गया — {subj}यह दर्द शब्दों में कह पाना आसान नहीं होता{place_note}। "
                    "हमें कोई जल्दबाज़ी नहीं है, आप बिल्कुल अपनी गति से चलिए। जब आप सहज महसूस करें, "
                    "तो क्या आप उनकी कोई शांत, स्नेह भरी आदत साझा करना चाहेंगे, या हम अभी थोड़ा रुककर किसी और बात पर चलें?"
                ),
                (
                    f"आपकी भावनाओं का पूरा सम्मान है — {person or 'अपने प्रियजन'} को खोने का ग़म बहुत गहरा होता है। "
                    "आप जितना सहज महसूस करें, केवल उतना ही साझा कीजिए। क्या उनकी कोई कोमल याद या सीख आपके मन को सुकून देती है, "
                    "या आप चाहें तो हम कुछ देर किसी शांत विषय की ओर मुड़ सकते हैं?"
                ),
                (
                    f"{person_poss} कमी आज भी कितनी गहरी महसूस होती होगी, यह आपकी बात में साफ़ दिखता है। "
                    "कृपया खुद पर कोई दबाव न रखें — अगर आपका मन हो, तो उनकी किस बात को आप हमेशा दिल से लगाए रखना चाहते हैं, "
                    "या हम आज यहीं विश्राम भी ले सकते हैं?"
                ),
            ]
        elif reply_style == "english":
            subj = f"around {person} " if person else ""
            person_poss = f"The loss of {person}" if person else "That loss"
            place_note = f" during those days in {place}" if place else ""
            candidates = [
                (
                    f"My heart feels heavy hearing this — {subj}it is not easy to put such grief into words{place_note}. "
                    "There is no rush at all, so please move at your own pace. Whenever you feel comfortable, "
                    "would you like to share a gentle memory of them, or rest here and turn to another topic?"
                ),
                (
                    f"I am truly sorry for your loss — grief for {person or 'a loved one'} runs deeply. "
                    "Please share only as much as feels comfortable to you. Does a quiet memory or lesson of theirs "
                    "still bring you peace, or would you prefer to pause and speak about a different memory?"
                ),
                (
                    f"{person_poss} must still feel so heavy today, and I honor your feelings gently. "
                    "Please take your time with no pressure at all — if your heart is willing, what precious memory "
                    "of theirs do you hold closest, or would you rather pause for now?"
                ),
            ]
        else:
            subj = f"{person} se juda " if person else ""
            person_poss = f"{person} ki" if person else "Unki"
            place_note = f" ({place} ke us samay ka)" if place else ""
            candidates = [
                (
                    f"Yeh sunkar dil bhar aaya — {subj}yeh dard shabdon mein kehna aasaan nahi hota{place_note}. "
                    "Humein koi jaldi nahi hai, aap bilkul apni raftar se chaliye. Jab aap sahaj hon, "
                    "to kya aap unki koi shant aur sukoon dene wali aadat baantna chahenge, ya hum kisi aur baat par chalein?"
                ),
                (
                    f"Aapke ehsaason aur dukh ka poora sammaan hai — {person or 'kisi apne'} ko khone ka gham bahut gehra hota hai. "
                    "Aap jitna sahaj mehsoos karein, utna hi baantein. Kya unki koi komal yaad ya seekh aapko aaj bhi sahara deti hai, "
                    "ya aap chahein to hum thoda ruk kar kisi alag vishay par baat kar sakte hain?"
                ),
                (
                    f"{person_poss} kami aur us waqt ki takleef kitni bhari rahi hogi, yeh aapki baat se mehsoos hota hai. "
                    "Kripya khud par koi dabav na rakhein — agar aapka mann ho, to unki kaun-si pyaari baat aap hamesha yaad rakhna chahenge?"
                ),
            ]
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=turn_count,
        )

    def _compose_skip_pivot_reply(
        self,
        *,
        reply_style: str,
        user_text: str,
        deferred_items: list[MemoryItemOut],
        all_memories: list[MemoryItemOut],
        prior_assistant_texts: list[str],
        turn_count: int,
    ) -> str:
        # Exclude every deferred/resolved/archived item AND anything overlapping skip/deferred tokens
        blocked_keys, blocked_exact, blocked_tokens = _build_blocked_memory_filter(
            self.language, all_memories
        )
        deferred_ids = {d.id for d in deferred_items}
        skip_tokens: set[str] = set()
        deferred_forms = [
            form
            for m in all_memories
            if m.status in ("deferred", "resolved", "archived")
            for form in (m.label, *m.aliases)
        ]
        deferred_preview_forms = [
            form for d in deferred_items for form in (d.label, *d.aliases)
        ]
        for item in [user_text, *deferred_preview_forms, *deferred_forms]:
            for tok in self.language.build_search_aliases(item).split():
                if len(tok) >= 3:
                    skip_tokens.add(tok.casefold())

        pivot_label: str | None = None
        for mem in all_memories:
            if mem.id in deferred_ids:
                continue
            if mem.status not in ("active", "explored"):
                continue
            if mem.item_type not in ("open_thread", "place", "person", "era", "theme"):
                continue
            if _is_memory_blocked(
                self.language, mem, blocked_keys, blocked_exact, blocked_tokens
            ):
                continue
            mem_tokens = {
                tok.casefold()
                for form in (mem.label, *mem.aliases)
                for tok in self.language.build_search_aliases(form).split()
                if len(tok) >= 3
            }
            if skip_tokens & mem_tokens:
                continue
            pivot_label = self._localize_memory_label(mem, reply_style, user_text)
            if mem.item_type == "open_thread":
                break

        if reply_style == "hindi":
            if pivot_label:
                candidates = [
                    (
                        "बिल्कुल ठीक है, आपकी सहजता सबसे पहले है — हम इस विषय को यहीं छोड़ देते हैं। "
                        f"अगर आप चाहें, तो क्या हम '{pivot_label}' से जुड़े किसी हल्के या अलग किस्से की ओर चलें?"
                    ),
                    (
                        "आपकी मर्ज़ी का पूरा सम्मान है, इस पर बात करने की कोई ज़रूरत नहीं। "
                        f"जब आप तैयार हों, तो '{pivot_label}' के बारे में आप क्या साझा करना चाहेंगे?"
                    ),
                ]
            else:
                candidates = [
                    (
                        "बिल्कुल ठीक है, आपकी सहजता सबसे पहले है — हम इस विषय को यहीं छोड़ देते हैं। "
                        "आप अपनी मर्ज़ी से अपने बचपन, किसी पसंदीदा जगह, त्योहार या पुराने मित्र के बारे में नई बात शुरू कर सकते हैं।"
                    ),
                    (
                        "कोई बात नहीं, हम इस हिस्से को छोड़ देते हैं। "
                        "आपका मन हो तो अपने किसी अच्छे दोस्त, स्कूल के दिनों या पसंदीदा खाने से जुड़ी याद बताइए।"
                    ),
                ]
        elif reply_style == "english":
            if pivot_label:
                candidates = [
                    (
                        "Of course, your comfort comes first — we will leave that topic right here and move on gently. "
                        f"Whenever you are ready, would you like to share a different memory or story connected to '{pivot_label}'?"
                    ),
                    (
                        "Thank you for letting me know; there is no need to speak about that at all. "
                        f"At your own pace, what gentle memory around '{pivot_label}' would you feel comfortable sharing?"
                    ),
                ]
            else:
                candidates = [
                    (
                        "Of course, your comfort comes first — we will skip that gently and move on. "
                        "Whenever you are ready, feel free to share a warm memory from your childhood, a favorite place, a festival, or an old friend."
                    ),
                    (
                        "Thank you for telling me, and please take your time — we will leave that aside. "
                        "If you feel comfortable, you can share a story from your school days, a beloved city, or a lighter family memory."
                    ),
                ]
        else:
            if pivot_label:
                candidates = [
                    (
                        "Bilkul theek hai, aapki sahajta sabse pehle hai — hum is baat ko yahin chhod dete hain. "
                        f"Agar aap chahein, to kya hum '{pivot_label}' se jude kisi alag kisse ki taraf chalein?"
                    ),
                    (
                        "Aapki marzi ka poora sammaan hai, is vishay par baat karne ki koi zaroorat nahi. "
                        f"Jab aap taiyar hon, to '{pivot_label}' ke baare mein aap kya baantna chahenge?"
                    ),
                ]
            else:
                candidates = [
                    (
                        "Bilkul theek hai, aapki sahajta sabse pehle hai — hum is baat ko yahin chhod dete hain. "
                        "Aap apni marzi se kisi bhi naye daur, pasandida jagah, tyohar ya kisi purane dost ke baare mein baat shuru kar sakte hain."
                    ),
                    (
                        "Koi baat nahi, hum is hisse ko yahin chhod dete hain. "
                        "Aap chahein to apne school ke dinon, kisi pasandida shehar ya parivar ke kisi halke-phulke kisse se aage badh sakte hain."
                    ),
                ]
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=turn_count,
        )

    def _compose_struggle_reply(
        self,
        *,
        reply_style: str,
        anchors: dict[str, Any],
        prior_assistant_texts: list[str],
        turn_count: int,
        session: SessionOut,
    ) -> str:
        del session
        if reply_style == "hindi":
            focus = self._anchor_phrase_hindi(anchors, include_cue=False)
            candidates = [
                (
                    f"{focus} के उस कठिन दौर से गुज़रना आसान नहीं था — आपकी हिम्मत और मेहनत साफ दिखती है। "
                    "उस मुश्किल समय में आपको सबसे ज़्यादा सहारा किस व्यक्ति या किस विचार से मिला?"
                ),
                (
                    f"{focus} में आपने जो संघर्ष झेला, उसने आपके सफ़र को गहराई दी होगी। "
                    "उस दौर की रोज़मर्रा की सबसे बड़ी चुनौती क्या थी, और आपने उससे कैसे पार पाया?"
                ),
                (
                    f"{focus} से जुड़ी ये परेशानियाँ सुनकर लगता है कि आपने बहुत धैर्य रखा। "
                    "उस अनुभव के बाद आपकी ज़िंदगी या सोच में क्या बड़ा बदलाव आया?"
                ),
                (
                    f"{focus} के उन मुश्किल दिनों का ज़िक्र करने के लिए धन्यवाद। "
                    "अगर आप उस समय के अपने आप से आज कुछ कह पाते, तो क्या बात सबसे पहले याद दिलाते?"
                ),
            ]
        elif reply_style == "english":
            focus = self._anchor_phrase_english(anchors, include_cue=False)
            candidates = [
                (
                    f"Going through that difficult time around {focus} was not easy — your strength and hard work shine through in your story. "
                    "Who or what gave you the greatest support during those challenging days?"
                ),
                (
                    f"The struggle you carried through {focus} must have shaped your story deeply. "
                    "What do you remember as the hardest part of daily life back then, and how did you find your way forward?"
                ),
                (
                    f"Hearing these memories of hardship in {focus}, I can feel how much patience you held in your heart. "
                    "Looking back, how did coming through that chapter change your outlook on life?"
                ),
                (
                    f"Thank you for sharing those difficult memories of {focus} with me. "
                    "If you could speak a kind word to your younger self from that time, what would you remind them of first?"
                ),
            ]
        else:
            focus = self._anchor_phrase_hinglish(anchors, include_cue=False)
            if reply_style == "mixed" and anchors["keyword"]:
                focus = f"{focus} ({anchors['keyword']})"
            candidates = [
                (
                    f"{focus} ke us mushkil daur se guzarna aasaan nahi tha — aapki himmat aur mehnat saaf jhalakti hai. "
                    "Us kathin samay mein aapko sabse zyada sahara kis vyakti ya kis baat ne diya?"
                ),
                (
                    f"{focus} mein aapne jo sangharsh jhela, usne aapke safar ko ek alag mazbooti di hogi. "
                    "Us samay rozmarra ki sabse badi dikkat kya thi, aur aapne usse kaise raasta nikala?"
                ),
                (
                    f"{focus} ki yeh pareshaniyan sunkar lagta hai ki aapne bahut dhairya rakha. "
                    "Us mushkil padav ke baad aapki zindagi ya nazariye mein kya bada badlav aaya?"
                ),
                (
                    f"{focus} ke un kathin dinon ka zikr baantne ke liye shukriya. "
                    "Us daur mein kaun-sa ek chhota pal ya ummeed thi jisne aapko aage badhne ki taqat di?"
                ),
            ]
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=turn_count,
        )

    def _compose_pride_reply(
        self,
        *,
        reply_style: str,
        anchors: dict[str, Any],
        prior_assistant_texts: list[str],
        turn_count: int,
    ) -> str:
        if reply_style == "hindi":
            focus = self._anchor_phrase_hindi(anchors)
            candidates = [
                (
                    f"{focus} से जुड़ा यह पड़ाव आपके जीवन का बहुत गौरवशाली पल रहा होगा। "
                    "जब यह कामयाबी मिली, तो आपने सबसे पहले किसे खबर दी और घर का माहौल कैसा था?"
                ),
                (
                    f"{focus} पर जो सफलता और गर्व आपको मिला, वह आपकी लगातार मेहनत का फल था। "
                    "उस दिन की कौन-सी छोटी-सी बात या चेहरे की मुस्कान आपको आज भी याद है?"
                ),
                (
                    f"{focus} का यह अनुभव आपकी कहानी का एक चमकता हुआ अध्याय है। "
                    "इस उपलब्धि तक पहुँचने में किसकी दुआ या मार्गदर्शन सबसे बड़ा सहारा बना?"
                ),
                (
                    f"{focus} के इस खास मौके के बारे में जानकर बहुत अच्छा लगा। "
                    "उस पल के बाद आपके अंदर क्या नया विश्वास या सपना जागा?"
                ),
            ]
        elif reply_style == "english":
            focus = self._anchor_phrase_english(anchors)
            candidates = [
                (
                    f"That milestone around {focus} sounds like such a proud moment in your life story. "
                    "When it happened, who did you share the news with first, and how did everyone at home react?"
                ),
                (
                    f"The success and pride you felt with {focus} came from steady dedication. "
                    "What small detail or smile from that day do you still remember most warmly?"
                ),
                (
                    f"Your memory of {focus} is a bright chapter in your journey. "
                    "Whose encouragement or blessing helped carry you toward that achievement?"
                ),
                (
                    f"Thank you for sharing this wonderful milestone around {focus}. "
                    "After that day, what new confidence or dream opened up in your life?"
                ),
            ]
        else:
            focus = self._anchor_phrase_hinglish(anchors)
            candidates = [
                (
                    f"{focus} se juda yeh padav aapki zindagi ka behad garv bhara pal raha hoga. "
                    "Jab yeh kamyabi mili, to aapne sabse pehle yeh khabar kise sunayi aur sabka kya reaction tha?"
                ),
                (
                    f"{focus} par jo safalta aur garv mehsoos hua, woh aapki lagatar mehnat ka nateeja tha. "
                    "Us din ki kaun-si chhoti-si baat ya muskaan aapko aaj bhi sabse zyada yaad aati hai?"
                ),
                (
                    f"{focus} ka yeh anubhav aapki kahani ka ek roshan mod hai. "
                    "Is uplabdhi tak pahunchne mein kis ka saath ya seekh aapke liye sabse bada sahara bani?"
                ),
                (
                    f"{focus} ke is khaas mauke ke baare mein jaankar bahut achha laga. "
                    "Us pal ke baad aapke jeevan aur sapnon mein kya naya badlav aaya?"
                ),
            ]
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=turn_count,
        )

    def _compose_nostalgia_reply(
        self,
        *,
        reply_style: str,
        anchors: dict[str, Any],
        prior_assistant_texts: list[str],
        turn_count: int,
        session: SessionOut | None = None,
        prior_turns: list[TurnOut] | None = None,
        unexplored_eras: list[LifeEra] | None = None,
    ) -> str:
        user_turn_index = (
            sum(1 for t in (prior_turns or []) if t.role == "user" and t.text.strip()) + 1
        )
        session_num = session.session_number if session is not None else 1
        has_concrete = self._has_concrete_anchor(anchors)
        era_label = self._pick_unoffered_era_label(
            unexplored_eras, reply_style, prior_assistant_texts
        )

        if reply_style == "hindi":
            focus = self._anchor_phrase_hindi(anchors)
            person_poss = f"{anchors['person']} की" if anchors["person"] else "उनकी"
            candidates = [
                (
                    f"{focus} से जुड़ी आपकी यह याद बहुत अपनापन और गरमाहट लिए हुए है। "
                    "उस समय का माहौल, आवाज़ें या कोई खास खुशबू आज भी आपको किस तरह याद आती है?"
                ),
                (
                    f"{focus} के बारे में सुनकर वह पूरा दृश्य आँखों के सामने आ जाता है। "
                    f"{person_poss} कौन-सी आदत, सीख या कही हुई बात आज भी आपके दिल के सबसे करीब है?"
                ),
                (
                    f"{focus} की इन यादों में एक खूबसूरत सुकून झलकता है। "
                    "उस दौर में आपके साथ और कौन-कौन शामिल रहता था, और आपका दिन कैसे गुज़रता था?"
                ),
                (
                    f"{focus} से जुड़ा कोई छोटा-सा मज़ेदार या अनकहा किस्सा क्या आप साझा करना चाहेंगे, "
                    "जिसे सोचकर आज भी आपके चेहरे पर मुस्कान आ जाती है?"
                ),
                (
                    f"{focus} का यह समय आपके दिल में बहुत ख़ास जगह रखता है। "
                    "उन दिनों की कौन-सी परंपरा या रोज़मर्रा की रीत आप आज भी अपने जीवन में संजोए हुए हैं?"
                ),
            ]
            if session_num == 1 and user_turn_index == 1:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} से जुड़ी आपकी यह याद बहुत अपनापन लिए हुए है। "
                            "उस घर और परिवार में आपके साथ और कौन-कौन रहते थे, और शामें साथ कैसे बीतती थीं?"
                        ),
                        (
                            f"{focus} के बारे में सुनकर वह पूरा दृश्य आँखों के सामने आ जाता है। "
                            "आपके माता-पिता या परिवार के बड़ों का घर में कैसा स्नेह भरा माहौल रहता था?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "आपसे बात करके बहुत अच्छा लग रहा है — आपकी जीवन-पुस्तिका की यह शुरुआत बहुत खास है। "
                            "आपका बचपन किस घर या शहर में बीता और आपके परिवार में कौन-कौन साथ रहते थे?"
                        ),
                        (
                            "आपका परिचय जानकर बहुत खुशी हुई। आइए आपकी जड़ों से आगे बढ़ते हैं — "
                            "बचपन के उस घर और परिवार के माहौल की सबसे प्यारी बात क्या थी?"
                        ),
                    ]
            elif session_num == 1 and user_turn_index == 2:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} से जुड़ी यह बात आपके शुरुआती दिनों को बेहद सजीव बनाती है। "
                            "उन शुरुआती वर्षों में किस व्यक्ति या किस्से ने आपके मन पर सबसे गहरी छाप छोड़ी?"
                        ),
                        (
                            f"{focus} की इस याद में बहुत स्नेह झलकता है। "
                            "बचपन के उन दिनों में ऐसा कौन व्यक्ति था जिनकी सीख या प्यार आज भी आपके साथ है?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "आपके शुरुआती दिनों के बारे में सुनकर बहुत अपनापन लगता है। "
                            "बचपन या परिवार में ऐसा कौन व्यक्ति रहा जिन्होंने आपको सबसे ज़्यादा स्नेह या सीख दी?"
                        ),
                        (
                            "आपकी बात आगे बढ़ाते हुए — उन शुरुआती सालों की ऐसी कौन-सी पहली याद या व्यक्ति है "
                            "जो आज भी आपके दिल के सबसे करीब है?"
                        ),
                    ]
            elif session_num > 1 and era_label and user_turn_index >= 2:
                bridge_cand = (
                    f"{focus} की इस प्यारी याद में बहुत गरमाहट है। "
                    f"इस याद के साथ-साथ, क्या आप अपने '{era_label}' के दौर से जुड़ा कोई अनुभव भी साझा करना चाहेंगे?"
                )
                if not any(era_label.casefold() in p.casefold() for p in prior_assistant_texts):
                    return bridge_cand
                candidates.insert(0, bridge_cand)
        elif reply_style == "english":
            focus = self._anchor_phrase_english(anchors)
            person_poss = f"{anchors['person']}'s" if anchors["person"] else "their"
            candidates = [
                (
                    f"Your memory of {focus} carries so much warmth and affection. "
                    "What sights, sounds, or familiar scents from that place do you still remember vividly today?"
                ),
                (
                    f"Listening to you describe {focus} brings that whole scene to life. "
                    f"Which gentle habit, saying, or lesson of {person_poss} still stays closest to your heart?"
                ),
                (
                    f"There is a quiet peace in these memories of {focus}. "
                    "Who else was usually around you in those days, and what did an ordinary afternoon feel like?"
                ),
                (
                    f"Thank you for sharing this warm story of {focus}. "
                    "Is there a small, cherished moment from that time that still brings a smile whenever you think of it?"
                ),
                (
                    f"That chapter around {focus} clearly holds a precious place in your heart. "
                    "What small tradition or everyday custom from those days have you carried into your life today?"
                ),
            ]
            if session_num == 1 and user_turn_index == 1:
                if has_concrete:
                    candidates = [
                        (
                            f"Your memory of {focus} carries so much warmth and affection. "
                            "Who else lived in that family home with you, and what did an ordinary evening together feel like?"
                        ),
                        (
                            f"Listening to you describe {focus} brings your early roots to life. "
                            "What was the atmosphere at home like among your parents and family members?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Thank you for sharing that warm beginning — it is wonderful to start your life story with you. "
                            "Where were your family roots, and who lived together in your childhood home?"
                        ),
                        (
                            "I am so glad to hear from you as we begin your story together. "
                            "What was your family household like growing up, and who filled those early days with warmth?"
                        ),
                    ]
            elif session_num == 1 and user_turn_index == 2:
                if has_concrete:
                    candidates = [
                        (
                            f"Thank you for sharing that warm story of {focus}. "
                            "Who from those early years shaped you most, or which formative memory still stays closest to your heart?"
                        ),
                        (
                            f"Your memory of {focus} paints such a vivid picture of your early days. "
                            "Which person from your childhood or family left a lasting mark on who you became?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Thank you for painting such a gentle picture of your early family life. "
                            "Who was a formative person from those early years whose kindness or wisdom still stays with you?"
                        ),
                        (
                            "Those early roots carry so much meaning in a life story. "
                            "Is there one cherished memory or person from your growing-up years that still makes you smile today?"
                        ),
                    ]
            elif session_num > 1 and era_label and user_turn_index >= 2:
                bridge_cand = (
                    f"Your memory of {focus} carries such quiet warmth. "
                    f"Whenever you feel ready, would you also like to step gently into a story from your {era_label}?"
                )
                if not any(era_label.casefold() in p.casefold() for p in prior_assistant_texts):
                    return bridge_cand
                candidates.insert(0, bridge_cand)
        else:
            focus = self._anchor_phrase_hinglish(anchors)
            person_poss = f"{anchors['person']} ki" if anchors["person"] else "Unki"
            if reply_style == "mixed" and anchors["keyword"] and not _has_devanagari(focus):
                focus = f"{focus} — {anchors['keyword']}"
            candidates = [
                (
                    f"{focus} se judi aapki yeh yaad bahut apnapan aur garmahat liye hue hai. "
                    "Us samay ka mahaul, aawazein ya koi khaas khushbu aaj bhi aapko kaise yaad aati hai?"
                ),
                (
                    f"{focus} ke baare mein sunkar woh poora manzar aankhon ke saamne aa jata hai. "
                    f"{person_poss} kaun-si aadat, seekh ya kahi hui baat aaj bhi aapke dil ke sabse kareeb hai?"
                ),
                (
                    f"{focus} ki in yaadon mein ek pyaara sukoon jhalakta hai. "
                    "Us daur mein aapke saath aur kaun-kaun shaamil rehta tha, aur aam din kaise guzarte the?"
                ),
                (
                    f"{focus} se juda koi chhota-sa dilchasp ya ankaha kissa aap baantna chahenge, "
                    "jise yaad karke aaj bhi aapke chehre par muskaan aa jati hai?"
                ),
                (
                    f"{focus} ka yeh waqt aapki kahani mein bahut khaas jagah rakhta hai. "
                    "Un dinon ki kaun-si chhoti rasm ya aadat aapne aaj bhi apne saath rakhi hui hai?"
                ),
            ]
            if session_num == 1 and user_turn_index == 1:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} se judi aapki yeh yaad bahut apnapan aur garmahat liye hue hai. "
                            "Us ghar aur parivar mein aapke saath aur kaun-kaun rehte the, aur shaam kaise guzarti thi?"
                        ),
                        (
                            f"{focus} ke baare mein sunkar woh poora manzar aankhon ke saamne aa jata hai. "
                            "Aapke parivar aur ghar ka mahaul kaisa tha, aur sab log ek saath kaise waqt bitate the?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Aapse baat karke bahut achha lag raha hai — aapki kahani ki yeh shuruat bahut pyaari hai. "
                            "Aapka bachpan kis ghar ya shehar mein beeta aur parivar mein kaun-kaun saath rehte the?"
                        ),
                        (
                            "Aapka parichay jaankar bahut khushi hui. Aaiye aapki jadon se aage badhte hain — "
                            "bachpan ke us ghar aur parivar ke mahaul ki sabse pyaari baat kya thi?"
                        ),
                    ]
            elif session_num == 1 and user_turn_index == 2:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} ki yeh pyaari yaad aapke shuruati dinon ko zinda kar deti hai. "
                            "Un shuruati saalon mein kis vyakti ya kisse ne aapke mann par sabse gehri chhaap chhodi?"
                        ),
                        (
                            f"{focus} ke baare mein sunkar bahut sukoon milta hai. "
                            "Un bachpan ke dinon mein kaun-se aise log the jinki seekh ya sneh aaj bhi aapko yaad hai?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Aapke parivar aur shuruati dinon ke baare mein sunkar bahut apnapan mehsoos hota hai. "
                            "Bachpan mein kis khaas vyakti ki seekh ya sneh ne aapke jeevan par sabse gehra asar dala?"
                        ),
                        (
                            "Aapki kahani ke in shuruati pannon mein bahut garmahat hai. "
                            "Un dinon ki kaun-si pehli yaad ya priya vyakti aaj bhi aapke dil ke sabse kareeb hai?"
                        ),
                    ]
            elif session_num > 1 and era_label and user_turn_index >= 2:
                bridge_cand = (
                    f"{focus} ki is yaad mein bahut apnapan aur garmahat hai. "
                    f"Agar aap sahaj hon, to kya aap iske baad apne '{era_label}' ke daur ka koi kissa bhi baantna chahenge?"
                )
                if not any(era_label.casefold() in p.casefold() for p in prior_assistant_texts):
                    return bridge_cand
                candidates.insert(0, bridge_cand)
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=turn_count,
        )

    def _compose_neutral_reply(
        self,
        *,
        reply_style: str,
        anchors: dict[str, Any],
        prior_assistant_texts: list[str],
        turn_count: int,
        session: SessionOut | None = None,
        prior_turns: list[TurnOut] | None = None,
        unexplored_eras: list[LifeEra] | None = None,
    ) -> str:
        user_turn_index = (
            sum(1 for t in (prior_turns or []) if t.role == "user" and t.text.strip()) + 1
        )
        session_num = session.session_number if session is not None else 1
        has_concrete = self._has_concrete_anchor(anchors)
        era_label = self._pick_unoffered_era_label(
            unexplored_eras, reply_style, prior_assistant_texts
        )

        if reply_style == "hindi":
            focus = self._anchor_phrase_hindi(anchors)
            candidates = [
                (
                    f"{focus} के बारे में आपने जो जानकारी दी, उससे आपकी कहानी का एक स्पष्ट संदर्भ मिलता है। "
                    "उस समय आपकी रोज़मर्रा की दिनचर्या कैसी थी और सबसे यादगार अनुभव क्या रहा?"
                ),
                (
                    f"{focus} का यह प्रसंग आपकी जीवन-यात्रा का एक अहम हिस्सा लगता है। "
                    "उस दौर में किन लोगों का साथ आपके लिए सबसे महत्वपूर्ण था?"
                ),
                (
                    f"{focus} से जुड़ी यह बात आगे की कहानी समझने के लिए बहुत उपयोगी है। "
                    "वहाँ का माहौल कैसा था और उस समय आपके मन में क्या मुख्य विचार चल रहे थे?"
                ),
                (
                    f"{focus} के बारे में सुनकर उत्सुकता होती है — उस पड़ाव के बाद आपकी कहानी किस नए मोड़ पर पहुँची?"
                ),
            ]
            if session_num == 1 and user_turn_index == 1:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} के बारे में आपने जो बताया, उससे आपकी शुरुआती कहानी का सुंदर संदर्भ मिलता है। "
                            "उस समय आपके घर और परिवार में कौन-कौन साथ रहते थे?"
                        ),
                        (
                            f"{focus} का यह ज़िक्र आपकी जड़ों को समझने में मदद करता है। "
                            "उस दौर में घर का माहौल कैसा था और परिवार के साथ दिन कैसे बीतते थे?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "आपका परिचय पाकर बहुत अच्छा लगा — हम बिल्कुल आराम से आपकी कहानी की शुरुआत करेंगे। "
                            "आप अपने किस शहर, बचपन के घर और परिवार के बारे में पहले बताना चाहेंगे?"
                        ),
                        (
                            "अपनी बात साझा करने के लिए धन्यवाद। आइए आपकी जड़ों से शुरुआत करते हैं — "
                            "आपका बचपन कहाँ बीता और आपके परिवार में कौन-कौन थे?"
                        ),
                    ]
            elif session_num == 1 and user_turn_index == 2:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} से जुड़ी यह जानकारी आपकी जीवन-कथा का एक महत्वपूर्ण आधार है। "
                            "उन शुरुआती दिनों में किन लोगों या अनुभवों ने आपको सबसे अधिक प्रेरित किया?"
                        ),
                        (
                            f"{focus} के बारे में जानकर अच्छा लगा — "
                            "उन दिनों का कौन-सा व्यक्ति या पहली याद आज भी आपके मन में बसी है?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "आपके परिवार और शुरुआती पृष्ठभूमि के बारे में सुनकर बहुत अच्छा लगा। "
                            "बचपन या युवावस्था के किस व्यक्ति या याद ने आपके जीवन पर सबसे गहरा प्रभाव डाला?"
                        ),
                        (
                            "आपकी कहानी धीरे-धीरे सुंदर रूप ले रही है। "
                            "अपने शुरुआती सालों के किस प्रिय व्यक्ति या छोटे-से अनुभव से आप आगे बढ़ना चाहेंगे?"
                        ),
                    ]
            elif session_num > 1 and era_label and user_turn_index >= 2:
                bridge_cand = (
                    f"{focus} से जुड़ी यह बात आपकी कहानी को और स्पष्ट करती है। "
                    f"इस पहलू के बाद, क्या आप अपने '{era_label}' के दौर से जुड़ी कोई बात साझा करना चाहेंगे?"
                )
                if not any(era_label.casefold() in p.casefold() for p in prior_assistant_texts):
                    return bridge_cand
                candidates.insert(0, bridge_cand)
        elif reply_style == "english":
            focus = self._anchor_phrase_english(anchors)
            candidates = [
                (
                    f"Thank you for sharing that detail about {focus}; it gives a clear window into your story. "
                    "What did your daily routine look like around then, and what moment stands out most in your memory?"
                ),
                (
                    f"That memory around {focus} feels like a meaningful part of your life journey. "
                    "Who were the people you spent the most time with during those years?"
                ),
                (
                    f"Thank you for adding this piece about {focus} to your story. "
                    "What was the atmosphere like there, and what was most on your mind at that time?"
                ),
                (
                    f"Thank you for sharing about {focus} — after that milestone, where did your story take you next?"
                ),
            ]
            if session_num == 1 and user_turn_index == 1:
                if has_concrete:
                    candidates = [
                        (
                            f"Thank you for sharing that detail about {focus}; it gives a clear window into your early roots. "
                            "Who lived in your household with your family back then, and what was daily life at home like?"
                        ),
                        (
                            f"Hearing about {focus} helps set the scene for your life story. "
                            "What do you remember most about your family and home during those early years?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Thank you for introducing yourself — I am honored to help gather your life story at your own pace. "
                            "Where are your roots, and who was part of your family home growing up?"
                        ),
                        (
                            "It is wonderful to begin this conversation with you. "
                            "Could you tell me a little about where you grew up and what your family household was like?"
                        ),
                    ]
            elif session_num == 1 and user_turn_index == 2:
                if has_concrete:
                    candidates = [
                        (
                            f"Thank you for adding this detail about {focus} to your story. "
                            "Which formative person or early memory from those years stayed with you longest?"
                        ),
                        (
                            f"That detail around {focus} adds warm depth to your beginning story chapters. "
                            "Who in your early life do you remember most fondly for their kindness or example?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Thank you for sharing those early background details for your story. "
                            "Who was a formative person or what early memory stands out most from your childhood years?"
                        ),
                        (
                            "That gives such a warm sense of where your journey began. "
                            "Which person or early memory from those days would you like to remember next?"
                        ),
                    ]
            elif session_num > 1 and era_label and user_turn_index >= 2:
                bridge_cand = (
                    f"Thank you for sharing that detail about {focus}; it adds real clarity to your story. "
                    f"When you feel ready, would you also like to explore a memory from your {era_label}?"
                )
                if not any(era_label.casefold() in p.casefold() for p in prior_assistant_texts):
                    return bridge_cand
                candidates.insert(0, bridge_cand)
        else:
            focus = self._anchor_phrase_hinglish(anchors)
            candidates = [
                (
                    f"{focus} ke baare mein aapne ek mahatvapurna shuruat batayi hai. "
                    "Us samay aapki rozmarra ki zindagi kaisi thi aur wahan ka sabse yaadgar anubhav kya raha?"
                ),
                (
                    f"{focus} ka yeh zikr aapke jeevan ke safar ka ek ahem hissa lagta hai. "
                    "Us daur mein kin logon ke saath aapne sabse zyada waqt bitaya?"
                ),
                (
                    f"{focus} se judi yeh baat aage ki kahani samajhne ke liye bahut zaroori hai. "
                    "Us jagah aur samay ka mahaul kaisa tha, aur aapke mann mein kya khayal rehte the?"
                ),
                (
                    f"{focus} ke baare mein jaankar utsukta hoti hai — is padav ke baad aapki kahani kis naye mod par aayi?"
                ),
            ]
            if session_num == 1 and user_turn_index == 1:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} ke baare mein aapne ek pyaari shuruat batayi hai. "
                            "Us samay aapke ghar aur parivar mein kaun-kaun rehte the, aur ghar ka mahaul kaisa tha?"
                        ),
                        (
                            f"{focus} ka yeh zikr aapki jadon aur shuruati dinon ko dikhata hai. "
                            "Aapke parivar mein sab log ek saath kaise waqt bitate the?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Aapka parichay sunkar bahut achha laga — hum bilkul sahajta se aapki kahani ki shuruat karenge. "
                            "Aapka bachpan kis shehar ya ghar mein beeta aur parivar mein kaun-kaun the?"
                        ),
                        (
                            "Apne baare mein batane ke liye shukriya. Aaiye aapki jadon se shuru karte hain — "
                            "aap kahan pale-badhe aur aapke parivar ke baare mein aap kya batana chahenge?"
                        ),
                    ]
            elif session_num == 1 and user_turn_index == 2:
                if has_concrete:
                    candidates = [
                        (
                            f"{focus} se judi yeh baat aapki kahani ki shuruat ko aur mazboot karti hai. "
                            "Un shuruati dinon mein kis khaas vyakti ya yaad ne aap par sabse gehra asar chhoda?"
                        ),
                        (
                            f"{focus} ke baare mein jaankar bahut achha laga — "
                            "un dinon ke kaun-se log ya chhoti yaadein aaj bhi aapke dil ke kareeb hain?"
                        ),
                    ]
                else:
                    candidates = [
                        (
                            "Aapke parivar aur shuruati dinon ke baare mein jaankar bahut achha laga. "
                            "Un shuruati saalon mein kis vyakti ki seekh ya yaad aapke dil ke sabse kareeb rahi?"
                        ),
                        (
                            "Aapki kahani ke shuruati panne bahut sundar ban rahe hain. "
                            "Bachpan ke kis priya vyakti ya yaadgar pal ke baare mein aap aage batana chahenge?"
                        ),
                    ]
            elif session_num > 1 and era_label and user_turn_index >= 2:
                bridge_cand = (
                    f"{focus} se judi yeh baat aapki kahani ko aage badhati hai. "
                    f"Agar aap chahein, to kya hum iske saath aapke '{era_label}' ke daur ki kisi yaad ki taraf bhi chalein?"
                )
                if not any(era_label.casefold() in p.casefold() for p in prior_assistant_texts):
                    return bridge_cand
                candidates.insert(0, bridge_cand)
        return _pick_non_repeating(
            candidates,
            prior_assistant_texts,
            session_turn_count=turn_count,
        )


class SessionLockRegistry:
    """Shared per-session_id threading.RLock registry synchronizing REST & WS mutations."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    def get_lock(self, session_id: str) -> threading.RLock:
        with self._guard:
            lock = self._locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[session_id] = lock
            return lock

    @contextmanager
    def acquire(self, session_id: str) -> Iterator[None]:
        lock = self.get_lock(session_id)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()


class BiographerEngine:
    """Orchestrates empathetic interview sessions using Local or live LLM providers."""

    def __init__(
        self,
        config: AppConfig,
        store: StoreProtocol,
        audio: AudioServiceProtocol,
        language: LanguageServiceProtocol,
        llm_client: LLMProviderClientProtocol,
        memory: MemoryServiceProtocol,
        transcript_logs: TranscriptLogServiceProtocol | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.audio = audio
        self.language = language
        self.llm_client = llm_client
        self.memory = memory
        self.transcript_logs: TranscriptLogServiceProtocol = (
            transcript_logs
            if transcript_logs is not None
            else TranscriptLogService(config=config, language=language)
        )
        self._local_engine = LocalBiographerEngine(language=language)
        self.lock_registry = SessionLockRegistry()

    def _supports_extract_provenance_kwargs(self) -> bool:
        try:
            sig = inspect.signature(self.memory.extract_and_upsert)
        except (TypeError, ValueError):
            return False
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return True
        return {
            "turn_id",
            "transcript_log_id",
            "source_quote",
            "source_timestamp",
            "source_timestamp_ms",
        }.issubset(params.keys())

    def _attach_memory_provenance(
        self,
        *,
        profile_id: str,
        session_id: str,
        memories: list[MemoryItemOut],
        turn_id: str,
        transcript_log_id: str,
        audio_id: str | None,
        source_quote: str,
        source_timestamp: str,
        source_timestamp_ms: int,
    ) -> None:
        clean_quote = redact_secrets(source_quote[:280])
        targets: list[tuple[str, str]] = []
        seen_mem_ids: set[str] = set()
        for mem in memories:
            if mem.id not in seen_mem_ids:
                seen_mem_ids.add(mem.id)
                targets.append((mem.id, mem.label[:160]))

        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    unlinked_rows = conn.execute(
                        """
                        SELECT DISTINCT target_id, target_excerpt
                        FROM provenance_links
                        WHERE profile_id = ?
                          AND target_type = 'memory_item'
                          AND session_id = ?
                          AND turn_id IS NULL
                          AND transcript_log_id IS NULL
                          AND source_quote = ?
                        """,
                        (profile_id, session_id, clean_quote),
                    ).fetchall()
                    for row in unlinked_rows:
                        tid = str(row["target_id"])
                        if tid not in seen_mem_ids:
                            seen_mem_ids.add(tid)
                            targets.append((tid, str(row["target_excerpt"] or "")[:160]))

                    if not targets:
                        return

                    for target_id, target_excerpt in targets:
                        existing = conn.execute(
                            """
                            SELECT 1
                            FROM provenance_links
                            WHERE profile_id = ?
                              AND target_type = 'memory_item'
                              AND target_id = ?
                              AND session_id = ?
                              AND turn_id = ?
                              AND transcript_log_id = ?
                            LIMIT 1
                            """,
                            (profile_id, target_id, session_id, turn_id, transcript_log_id),
                        ).fetchone()
                        conn.execute(
                            """
                            DELETE FROM provenance_links
                            WHERE profile_id = ?
                              AND target_type = 'memory_item'
                              AND target_id = ?
                              AND session_id = ?
                              AND turn_id IS NULL
                              AND transcript_log_id IS NULL
                              AND source_quote = ?
                            """,
                            (profile_id, target_id, session_id, clean_quote),
                        )
                        if existing is not None:
                            continue
                        batch.stage_provenance_in_tx(
                            conn,
                            profile_id=profile_id,
                            target_type="memory_item",
                            target_id=target_id,
                            source_kind="turn",
                            target_excerpt=target_excerpt,
                            session_id=session_id,
                            turn_id=turn_id,
                            transcript_log_id=transcript_log_id,
                            audio_id=audio_id,
                            source_quote=clean_quote,
                            source_timestamp=source_timestamp,
                            source_timestamp_ms=source_timestamp_ms,
                        )
            batch.flush_after_commit()

    def _extract_memories_with_provenance(
        self,
        *,
        profile_id: str,
        session_id: str,
        text: str,
        affect_tag: AffectTag,
        turn_id: str | None = None,
        transcript_log_id: str | None = None,
        audio_id: str | None = None,
        source_quote: str | None = None,
        source_timestamp: str | None = None,
        source_timestamp_ms: int | None = None,
    ) -> list[MemoryItemOut]:
        quote = (source_quote if source_quote is not None else text)[:280]
        if self._supports_extract_provenance_kwargs():
            return self.memory.extract_and_upsert(
                profile_id,
                session_id,
                text,
                affect_tag,
                turn_id=turn_id,
                transcript_log_id=transcript_log_id,
                source_quote=quote,
                source_timestamp=source_timestamp,
                source_timestamp_ms=source_timestamp_ms,
            )
        extracted = self.memory.extract_and_upsert(
            profile_id,
            session_id,
            text,
            affect_tag,
        )
        if (
            extracted
            and turn_id is not None
            and transcript_log_id is not None
            and source_timestamp is not None
            and source_timestamp_ms is not None
        ):
            self._attach_memory_provenance(
                profile_id=profile_id,
                session_id=session_id,
                memories=extracted,
                turn_id=turn_id,
                transcript_log_id=transcript_log_id,
                audio_id=audio_id,
                source_quote=quote,
                source_timestamp=source_timestamp,
                source_timestamp_ms=source_timestamp_ms,
            )
        return extracted

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> SessionOut:
        keys = set(row.keys())
        return SessionOut(
            id=row["id"],
            profile_id=row["profile_id"],
            session_number=int(row["session_number"]),
            title=row["title"],
            language_mode=row["language_mode"],
            session_goal=row["session_goal"],
            opening_hook=row["opening_hook"],
            status=row["status"],
            paused_at=row["paused_at"] if "paused_at" in keys else None,
            pause_summary=row["pause_summary"] if "pause_summary" in keys and row["pause_summary"] is not None else "",
            active_thread_snapshot=(
                _safe_json_dict(row["active_thread_snapshot_json"])
                if "active_thread_snapshot_json" in keys and row["active_thread_snapshot_json"]
                else {}
            ),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_turn(row: sqlite3.Row) -> TurnOut:
        return TurnOut(
            id=row["id"],
            session_id=row["session_id"],
            profile_id=row["profile_id"],
            turn_index=int(row["turn_index"]),
            role=row["role"],
            text=row["text"],
            script_mode=row["script_mode"],
            affect_tag=row["affect_tag"],
            audio_id=row["audio_id"],
            transcript_status=row["transcript_status"],
            engine_used=row["engine_used"],
            provider=row["provider"],
            model=row["model"],
            tts_hints=_safe_json_dict(row["tts_hints_json"]),
            created_at=row["created_at"],
        )

    def _build_focus_framing(
        self,
        *,
        session_number: int,
        language_mode: LanguageMode,
        focus_chapter: sqlite3.Row | None,
        focus_annotation: sqlite3.Row | None,
        prior_hooks: set[str],
        prior_goals: set[str],
    ) -> tuple[str, str]:
        use_hindi = language_mode == "hindi"
        use_english = language_mode == "english"
        chapter_title = focus_chapter["title"] if focus_chapter is not None else None
        chapter_era = focus_chapter["era"] if focus_chapter is not None else None

        if focus_annotation is not None:
            quote = self.language.normalize_nfc(focus_annotation["selected_quote"]).strip()
            note = self.language.normalize_nfc(focus_annotation["note_text"]).strip()
            has_audio = bool(focus_annotation["audio_id"])
            if use_hindi:
                goal_base = (
                    f"सत्र {session_number}: अध्याय '{chapter_title or 'आपकी कहानी'}' में चिह्नित अंश "
                    f"\"{quote[:60]}\" पर गहराई से विस्तार करना।"
                )
                if note:
                    hook_base = (
                        f"आपने '{chapter_title or 'अपने अध्याय'}' में \"{quote}\" को चिह्नित करते हुए लिखा है: "
                        f"\"{note}\" — आइए इसी हिस्से को और विस्तार से सुनते हैं, उस समय का कौन-सा पहलू आप जोड़ना चाहेंगे?"
                    )
                elif has_audio:
                    hook_base = (
                        f"आपने '{chapter_title or 'अपने अध्याय'}' में \"{quote}\" अंश पर अपना वॉइस नोट जोड़ा है — "
                        "आइए इस हिस्से पर और बात करते हैं, आप इस याद में कौन-सी नई बात जोड़ना चाहेंगे?"
                    )
                else:
                    hook_base = (
                        f"आइए '{chapter_title or 'आपके अध्याय'}' के इस खास अंश \"{quote}\" पर थोड़ा और विस्तार से बात करते हैं — "
                        "उस समय से जुड़ी कौन-सी बात आपको सबसे ज़्यादा याद आती है?"
                    )
            elif use_english:
                goal_base = (
                    f"Session {session_number}: Exploring the highlighted passage "
                    f"\"{quote[:60]}\" in chapter '{chapter_title or 'your story'}' in greater depth."
                )
                if note:
                    hook_base = (
                        f"In '{chapter_title or 'your chapter'}', you highlighted \"{quote}\" and noted: "
                        f"\"{note}\" — let us explore this moment more deeply. What else would you like to add to that memory?"
                    )
                elif has_audio:
                    hook_base = (
                        f"In '{chapter_title or 'your chapter'}', you added a voice note on \"{quote}\" — "
                        "let us continue from here. What new detail would you like to share about this memory?"
                    )
                else:
                    hook_base = (
                        f"Let us explore this passage \"{quote}\" from '{chapter_title or 'your chapter'}' more closely — "
                        "what memory from that time comes back most vividly?"
                    )
            else:
                goal_base = (
                    f"Session {session_number}: Chapter '{chapter_title or 'aapki kahani'}' ke hisse "
                    f"\"{quote[:60]}\" par aur gehrai se baat karna."
                )
                if note:
                    hook_base = (
                        f"Aapne '{chapter_title or 'apne chapter'}' mein \"{quote}\" highlight karke likha hai: "
                        f"\"{note}\" — aaiye is hisse ko aur vistar se samajhte hain, us pal ke baare mein aap aur kya batana chahenge?"
                    )
                elif has_audio:
                    hook_base = (
                        f"Aapne '{chapter_title or 'apne chapter'}' mein \"{quote}\" hisse par apna voice note joda hai — "
                        "aaiye is par aur baat karte hain, aap is yaad mein kaun-sa naya pehlu jodna chahenge?"
                    )
                else:
                    hook_base = (
                        f"Aaiye '{chapter_title or 'aapke chapter'}' ke is khaas hisse \"{quote}\" ko aur gehrai se dekhte hain — "
                        "us samay ki kaun-si baat aap aur vistar se baantna chahenge?"
                    )
        else:
            title_label = chapter_title or ("your story" if use_english else "aapki kahani")
            era_note = f" ({chapter_era})" if chapter_era else ""
            if use_hindi:
                goal_base = f"सत्र {session_number}: अध्याय '{title_label}'{era_note} की यादों को और विस्तार देना।"
                hook_base = (
                    f"आइए आपके अध्याय '{title_label}' को थोड़ा और गहराई से आगे बढ़ाते हैं — "
                    "इस अध्याय से जुड़ा कौन-सा अनकहा किस्सा या व्यक्ति आज आप जोड़ना चाहेंगे?"
                )
            elif use_english:
                goal_base = f"Session {session_number}: Deepening the memories in chapter '{title_label}'{era_note}."
                hook_base = (
                    f"Let us step gently into your chapter '{title_label}' — "
                    "which untold story or person from this time would you like to add today?"
                )
            else:
                goal_base = f"Session {session_number}: Chapter '{title_label}'{era_note} ki yaadon ko aur vistar dena."
                hook_base = (
                    f"Aaiye aapke chapter '{title_label}' ko aur gehrai se aage badhate hain — "
                    "is adhyay se juda kaun-sa ankaha kissa ya vyakti aaj aap jodna chahenge?"
                )

        goal = goal_base if goal_base not in prior_goals else f"{goal_base} (#{session_number})"
        hook = hook_base if hook_base not in prior_hooks else f"[Session {session_number}] {hook_base}"
        return goal, hook

    def create_session(self, profile_id: str, payload: SessionCreate) -> SessionOut:
        profile = self.store.get_profile(profile_id)
        language_mode: LanguageMode = payload.language_mode or profile.preferred_language or "hinglish"

        focus_chapter: sqlite3.Row | None = None
        focus_annotation: sqlite3.Row | None = None
        prior_hooks: set[str] = set()
        prior_goals: set[str] = set()

        with closing(get_connection(self.config.db_path)) as conn:
            if payload.focus_chapter_id:
                focus_chapter = conn.execute(
                    """
                    SELECT id, profile_id, title, era
                    FROM chapters
                    WHERE id = ? AND profile_id = ?
                    """,
                    (payload.focus_chapter_id, profile_id),
                ).fetchone()
                if focus_chapter is None:
                    raise BiographerAppError(
                        404,
                        "CHAPTER_NOT_FOUND",
                        f"Chapter '{payload.focus_chapter_id}' was not found.",
                    )

            if payload.focus_annotation_id:
                focus_annotation = conn.execute(
                    """
                    SELECT id, chapter_id, profile_id, selected_quote, note_text, audio_id, intent
                    FROM annotations
                    WHERE id = ? AND profile_id = ?
                    """,
                    (payload.focus_annotation_id, profile_id),
                ).fetchone()
                if focus_annotation is None:
                    raise BiographerAppError(
                        404,
                        "ANNOTATION_NOT_FOUND",
                        f"Annotation '{payload.focus_annotation_id}' was not found.",
                    )
                if (
                    payload.focus_chapter_id
                    and focus_annotation["chapter_id"] != payload.focus_chapter_id
                ):
                    raise BiographerAppError(
                        422,
                        "ANNOTATION_CHAPTER_MISMATCH",
                        "Annotation does not belong to the specified chapter.",
                    )
                if focus_chapter is None:
                    focus_chapter = conn.execute(
                        """
                        SELECT id, profile_id, title, era
                        FROM chapters
                        WHERE id = ? AND profile_id = ?
                        """,
                        (focus_annotation["chapter_id"], profile_id),
                    ).fetchone()

            prior_rows = conn.execute(
                """
                SELECT session_goal, opening_hook
                FROM sessions
                WHERE profile_id = ?
                """,
                (profile_id,),
            ).fetchall()
            prior_hooks = {r["opening_hook"] for r in prior_rows if r["opening_hook"]}
            prior_goals = {r["session_goal"] for r in prior_rows if r["session_goal"]}

        plan = self.memory.plan_next_session(profile_id)
        session_goal = plan.session_goal
        opening_hook = plan.opening_hook
        target_thread_ids = list(plan.target_thread_ids)

        if focus_chapter is not None or focus_annotation is not None:
            session_goal, opening_hook = self._build_focus_framing(
                session_number=plan.session_number,
                language_mode=language_mode,
                focus_chapter=focus_chapter,
                focus_annotation=focus_annotation,
                prior_hooks=prior_hooks,
                prior_goals=prior_goals,
            )
        elif payload.language_mode == "hindi" and (
            profile.preferred_language != "hindi"
            or not _has_devanagari(opening_hook)
            or not _has_devanagari(session_goal)
            or self.language.resolve_adaptive_language(opening_hook, requested="hinglish") != "hindi"
        ):
            # Honor explicit Hindi session override even if profile preferred_language was 'auto'/'hinglish'
            override_memories = self.memory.list_memories(profile_id)
            blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
                override_memories
            )
            unexplored = list(getattr(plan, "unexplored_eras", []) or [])
            safe_bridges_hi = [
                _ERA_PROGRESSION_LABELS["hindi"].get(e, e)
                for e in unexplored
                if not self._text_mentions_blocked(e, blocked_keys, blocked_exact, blocked_tokens)
                and not self._text_mentions_blocked(
                    _ERA_PROGRESSION_LABELS["hindi"].get(e, e),
                    blocked_keys,
                    blocked_exact,
                    blocked_tokens,
                )
            ]
            bridge_hi = safe_bridges_hi[0] if safe_bridges_hi else None
            if not target_thread_ids:
                if plan.session_number == 1:
                    hindi_hooks = [
                        "नमस्ते! मैं आपका जीवन-कथा साथी हूँ — हम बिल्कुल आपकी सहज गति से चलेंगे और आपकी बातों से धीरे-धीरे आपकी जीवन-पुस्तिका तैयार होगी। शुरुआत के लिए, क्या आप अपना परिचय देना चाहेंगे — आपका बचपन किस शहर या घर में बीता और परिवार में कौन-कौन थे?",
                        "नमस्ते! आपका स्वागत है — यहाँ कोई जल्दबाज़ी नहीं है, आप अपनी पसंद की गति से अपनी जीवन-पुस्तिका के पन्ने जोड़ सकते हैं। आइए आपके परिचय और जड़ों से शुरू करते हैं: आप कहाँ पले-बढ़े और घर का माहौल कैसा था?",
                        "नमस्ते! आज हम आपकी जीवन-कथा की शांत शुरुआत कर रहे हैं, जिसे हम आगे अध्यायों में संजोएंगे। पहले अपने बारे में बताइए — आपके शुरुआती साल कहाँ गुज़रे और आपके परिवार में कौन-कौन रहे?",
                    ]
                    hindi_goal = f"सत्र {plan.session_number}: परिचय, परिवार की जड़ों और आपकी जीवन-पुस्तिका की शांत शुरुआत।"
                else:
                    era_phrase_hi = f"'{bridge_hi}' वाले हिस्से" if bridge_hi else "किसी नए पड़ाव"
                    hindi_hooks = [
                        f"नमस्ते! सत्र {plan.session_number} में हम बिल्कुल आपकी सहज गति से आगे बढ़ेंगे — आज आप अपने जीवन के {era_phrase_hi} या किसी नई याद के बारे में क्या साझा करना चाहेंगे?",
                        f"सत्र {plan.session_number} में आपका स्वागत है। आज आप किस नए अनुभव, प्रिय मित्र या महत्वपूर्ण मोड़ की कहानी सुनाना चाहेंगे?",
                        f"आइए सत्र {plan.session_number} में आपकी जीवन-यात्रा के एक नए पहलू से जुड़ते हैं — कौन-सी याद आज आपके मन में सबसे ताज़ा है?",
                    ]
                    hindi_goal = f"सत्र {plan.session_number}: आपके जीवन के {era_phrase_hi} और अनकहे अनुभवों को आगे सुनना।"
                hindi_hooks = [
                    h
                    for h in hindi_hooks
                    if not self._text_mentions_blocked(h, blocked_keys, blocked_exact, blocked_tokens)
                ] or [f"सत्र {plan.session_number} में हम आपकी सुविधा के अनुसार चलेंगे — आज आप किस नई बात को साझा करना चाहेंगे?"]
                opening_hook = next((h for h in hindi_hooks if h not in prior_hooks), f"[सत्र {plan.session_number}] {hindi_hooks[0]}")
                if self._text_mentions_blocked(hindi_goal, blocked_keys, blocked_exact, blocked_tokens):
                    hindi_goal = f"सत्र {plan.session_number}: आपकी सुविधानुसार जीवन-कथा के अगले अनुभव सुनना।"
                session_goal = hindi_goal if hindi_goal not in prior_goals else f"{hindi_goal} (#{plan.session_number})"
            else:
                lead_label, lead_valence = self._lookup_memory_display(
                    profile_id, target_thread_ids[0], prefer_script="hindi"
                )
                display_lead = lead_label or "आपकी पिछली याद"
                if lead_valence in ("tender_grief", "grief_loss"):
                    hook_candidates = [
                        f"सत्र {plan.session_number} में हम बिल्कुल आपकी गति से चलेंगे — अगर आप सहज हों, तो क्या आप '{display_lead}' से जुड़ी कोई कोमल या सुकून देने वाली याद साझा करना चाहेंगे?",
                        f"'{display_lead}' से जुड़ी भावनाएँ बहुत गहरी हैं। आप जब भी सहज महसूस करें, क्या कोई शांत पल या सीख याद करना चाहेंगे?",
                    ]
                else:
                    hook_candidates = [
                        f"पिछली बार आपने '{display_lead}' का ज़िक्र किया था — आज आप उससे जुड़े किस पल को सबसे पहले साझा करना चाहेंगे?",
                        f"सत्र {plan.session_number} की शुरुआत '{display_lead}' से करते हैं — उस समय की कौन-सी बात आपको आज भी याद है?",
                    ]
                    if plan.session_number > 1 and bridge_hi:
                        hook_candidates.append(
                            f"पिछली बातचीत में '{display_lead}' का ज़िक्र आया था — आज आप उसका कोई अनकहा किस्सा जोड़ना चाहेंगे, या अपने '{bridge_hi}' के दौर की ओर बढ़ना चाहेंगे?"
                        )
                hook_candidates = [
                    h
                    for h in hook_candidates
                    if not self._text_mentions_blocked(h, blocked_keys, blocked_exact, blocked_tokens)
                ] or [f"'{display_lead}' से जुड़ी कोई सहज याद आप जब चाहें साझा कर सकते हैं।"]
                opening_hook = next(
                    (h for h in hook_candidates if h not in prior_hooks),
                    f"[सत्र {plan.session_number}] {hook_candidates[0]}",
                )
                cand_goal = f"सत्र {plan.session_number}: '{display_lead}' से जुड़ी यादों को गहराई से जानना।"
                session_goal = cand_goal if cand_goal not in prior_goals else f"{cand_goal} (#{plan.session_number})"
        elif payload.language_mode == "hinglish" and (
            profile.preferred_language != "hinglish"
            or _has_devanagari(opening_hook)
            or _has_devanagari(session_goal)
            or self.language.resolve_adaptive_language(opening_hook, requested="hinglish") == "english"
        ):
            # Honor explicit Hinglish session override across cold-start AND Session 2+ threads
            override_memories = self.memory.list_memories(profile_id)
            blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
                override_memories
            )
            unexplored = list(getattr(plan, "unexplored_eras", []) or [])
            safe_bridges_hg = [
                _ERA_PROGRESSION_LABELS["hinglish"].get(e, e)
                for e in unexplored
                if not self._text_mentions_blocked(e, blocked_keys, blocked_exact, blocked_tokens)
                and not self._text_mentions_blocked(
                    _ERA_PROGRESSION_LABELS["hinglish"].get(e, e),
                    blocked_keys,
                    blocked_exact,
                    blocked_tokens,
                )
            ]
            bridge_hg = safe_bridges_hg[0] if safe_bridges_hg else None
            if not target_thread_ids:
                if plan.session_number == 1:
                    hinglish_hooks = [
                        "Namaste! Main aapka biographer saathi hoon — hum bilkul aapki sahaj raftar se chalenge, aur aapki baaton se dheere-dheere aapki jeevan-kahani ki kitab taiyar hogi. Shuruat ke liye, kya aap apna parichay dena chahenge — aapka bachpan kis shehar ya ghar mein beeta aur parivar mein kaun-kaun the?",
                        "Namaste! Aapka swagat hai — yahan koi jaldi nahi hai, aap apni marzi ki raftar se apni kahani ke adhyay jod sakte hain. Aaiye aapke parichay aur jadon se shuru karte hain: aap kahan pale-badhe aur ghar ka mahaul kaisa tha?",
                        "Namaste! Aaj hum aapki jeevan-katha ki shant shuruat kar rahe hain. Sabse pehle apne baare mein batayein — aapke shuruati saal kahan guzre aur parivar mein kaun-kaun log the?",
                    ]
                    hinglish_goal = f"Session {plan.session_number}: Aapka parichay, parivar ki jadein aur aapki jeevan-pustika ki shant shuruat."
                else:
                    era_phrase_hg = f"'{bridge_hg}' daur" if bridge_hg else "kisi naye padav"
                    hinglish_hooks = [
                        f"Namaste! Session {plan.session_number} mein hum aapki sahaj raftar se aage badhenge — aaj aap apne jeevan ke {era_phrase_hg} ya kisi nayi yaad ke baare mein kya baantna chahenge?",
                        f"Session {plan.session_number} mein aapka swagat hai. Aaj aap kis naye mod, purane dost ya kisi khaas faisle ka kissa sunana chahenge?",
                        f"Aaiye Session {plan.session_number} mein aapki kahani ke ek naye panne par chalte hain — aaj kaun-si baat aapke mann mein sabse kareeb hai?",
                    ]
                    hinglish_goal = f"Session {plan.session_number}: Aapke jeevan ke {era_phrase_hg} aur naye anubhavon ko aage sunna."
                hinglish_hooks = [
                    h
                    for h in hinglish_hooks
                    if not self._text_mentions_blocked(h, blocked_keys, blocked_exact, blocked_tokens)
                ] or [f"Namaste! Session {plan.session_number} mein aap apni sahajta se koi nayi yaad ya anubhav baant sakte hain — aaj kis baat se shuru karein?"]
                opening_hook = next((h for h in hinglish_hooks if h not in prior_hooks), f"[Session {plan.session_number}] {hinglish_hooks[0]}")
                if self._text_mentions_blocked(hinglish_goal, blocked_keys, blocked_exact, blocked_tokens):
                    hinglish_goal = f"Session {plan.session_number}: Aapki sahajta ke saath agle anubhavon ko sunna."
                session_goal = hinglish_goal if hinglish_goal not in prior_goals else f"{hinglish_goal} (#{plan.session_number})"
            else:
                lead_label, lead_valence = self._lookup_memory_display(
                    profile_id, target_thread_ids[0], prefer_script="hinglish"
                )
                display_lead = lead_label or "aapki pichhli yaad"
                if lead_valence in ("tender_grief", "grief_loss"):
                    hook_candidates = [
                        f"Session {plan.session_number} mein hum bilkul aapki raftar se chalenge — agar aap sahaj hon, to kya aap '{display_lead}' se judi koi sukoon dene wali yaad baantna chahenge?",
                        f"'{display_lead}' se judi bhavnayein bahut gehri hain. Aap jab bhi sahaj mehsoos karein, us samay ki koi pyaari aadat ya seekh baantna chahenge?",
                    ]
                else:
                    hook_candidates = [
                        f"Pichhli baat-cheet mein aapne '{display_lead}' ka zikr kiya tha — aaj aap usse jude kis pal ko sabse pehle yaad karna chahenge?",
                        f"Session {plan.session_number} ki shuruat '{display_lead}' se karte hain: us daur ka mahaul aur koi khaas kissa aap kaise yaad karte hain?",
                        f"Aapki kahani mein '{display_lead}' bahut khaas hai — us samay ki kaun-si chhoti-si baat aaj bhi aapko yaad aati hai?",
                    ]
                    if plan.session_number > 1 and bridge_hg:
                        hook_candidates.append(
                            f"Pichhli baar '{display_lead}' ki baat hui thi — aaj aap uska koi ankaha pehlu batana chahenge, ya apne '{bridge_hg}' ke dinon ki taraf badhna chahenge?"
                        )
                hook_candidates = [
                    h
                    for h in hook_candidates
                    if not self._text_mentions_blocked(h, blocked_keys, blocked_exact, blocked_tokens)
                ] or [f"Session {plan.session_number} mein aap jab sahaj hon, '{display_lead}' se judi koi yaad baant sakte hain?"]
                opening_hook = next(
                    (h for h in hook_candidates if h not in prior_hooks),
                    f"[Session {plan.session_number}] {hook_candidates[0]}",
                )
                cand_goal = f"Session {plan.session_number}: '{display_lead}' se judi yaadon ko gehrai se samajhna."
                session_goal = cand_goal if cand_goal not in prior_goals else f"{cand_goal} (#{plan.session_number})"
        elif payload.language_mode == "english" and (
            profile.preferred_language != "english"
            or _has_devanagari(opening_hook)
            or _has_devanagari(session_goal)
            or self.language.resolve_adaptive_language(opening_hook, requested="hinglish") != "english"
        ):
            # Honor explicit English session override across cold-start AND Session 2+ threads
            override_memories = self.memory.list_memories(profile_id)
            blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
                override_memories
            )
            unexplored = list(getattr(plan, "unexplored_eras", []) or [])
            safe_bridges_en = [
                _ERA_PROGRESSION_LABELS["english"].get(e, e)
                for e in unexplored
                if not self._text_mentions_blocked(e, blocked_keys, blocked_exact, blocked_tokens)
                and not self._text_mentions_blocked(
                    _ERA_PROGRESSION_LABELS["english"].get(e, e),
                    blocked_keys,
                    blocked_exact,
                    blocked_tokens,
                )
            ]
            bridge_en = safe_bridges_en[0] if safe_bridges_en else None
            if not target_thread_ids:
                if plan.session_number == 1:
                    english_hooks = [
                        "Welcome. I am your biographer companion, and we will move entirely at your own pace as your stories gradually take shape into a personal life book. To begin gently, could you introduce yourself and tell me where your roots are — where you grew up and who was in your family home?",
                        "Hello and welcome. There is no rush at all here; together we will gather your memories into chapters of your life book. To start, how would you like to introduce yourself, your hometown, and the household you grew up in?",
                        "Welcome to your first session. Whenever you feel comfortable, we will weave your spoken memories into your story — let us begin with your roots and earliest home.",
                    ]
                    english_goal = f"Session {plan.session_number}: Warm introduction, your roots, and beginning your life story book at your own pace."
                else:
                    era_phrase_en = f"your {bridge_en}" if bridge_en else "a new chapter of your journey"
                    english_hooks = [
                        f"Welcome back to Session {plan.session_number}. Whenever you feel ready, would you like to explore {era_phrase_en} or share another memory from your journey?",
                        f"In Session {plan.session_number}, we can share whichever path feels right to you — what story, turning point, or quiet memory comes to mind today?",
                        f"Thank you for continuing your story in Session {plan.session_number}. Which chapter or memory would you like to share next at your own pace?",
                    ]
                    english_goal = f"Session {plan.session_number}: Exploring {era_phrase_en} and fresh chapters of your life story."
                english_hooks = [
                    h
                    for h in english_hooks
                    if not self._text_mentions_blocked(h, blocked_keys, blocked_exact, blocked_tokens)
                ] or [f"Welcome back to Session {plan.session_number}. At your own pace, which new memory or reflection would you like to share today?"]
                opening_hook = next((h for h in english_hooks if h not in prior_hooks), f"[Session {plan.session_number}] {english_hooks[0]}")
                if self._text_mentions_blocked(english_goal, blocked_keys, blocked_exact, blocked_tokens):
                    english_goal = f"Session {plan.session_number}: Continuing your life story at your own pace."
                session_goal = english_goal if english_goal not in prior_goals else f"{english_goal} (#{plan.session_number})"
            else:
                lead_label, lead_valence = self._lookup_memory_display(
                    profile_id, target_thread_ids[0], prefer_script="english"
                )
                display_lead = lead_label or "your earlier memory"
                if lead_valence in ("tender_grief", "grief_loss"):
                    hook_candidates = [
                        f"In Session {plan.session_number}, we will move entirely at your own pace — if you feel comfortable, would you like to share a gentle memory connected to '{display_lead}'?",
                        f"Feelings around '{display_lead}' run deeply. Whenever you feel ready, would you care to share a quiet, comforting memory from that time?",
                    ]
                else:
                    hook_candidates = [
                        f"Earlier, you shared about '{display_lead}' — which memory from that time would you like to remember first today?",
                        f"Let us begin Session {plan.session_number} with '{display_lead}' — what warm detail or memory from those days comes back to you most clearly?",
                        f"'{display_lead}' holds a special place in your story — what small, meaningful memory from that chapter comes to mind today?",
                    ]
                    if plan.session_number > 1 and bridge_en:
                        hook_candidates.append(
                            f"Earlier we touched on '{display_lead}' — is there one more specific memory you would like to share there, or would you like to explore your {bridge_en} today?"
                        )
                hook_candidates = [
                    h
                    for h in hook_candidates
                    if not self._text_mentions_blocked(h, blocked_keys, blocked_exact, blocked_tokens)
                ] or [f"Whenever you feel ready in Session {plan.session_number}, what gentle memory around '{display_lead}' comes to mind?"]
                opening_hook = next(
                    (h for h in hook_candidates if h not in prior_hooks),
                    f"[Session {plan.session_number}] {hook_candidates[0]}",
                )
                cand_goal = f"Session {plan.session_number}: Exploring memories around '{display_lead}' in greater depth."
                session_goal = cand_goal if cand_goal not in prior_goals else f"{cand_goal} (#{plan.session_number})"

        clean_title = self.language.normalize_nfc(payload.title).strip() if payload.title else ""

        session_id = str(uuid.uuid4())
        greeting_turn_id = str(uuid.uuid4())
        now = _utc_now()

        try:
            with self.transcript_logs.profile_write_guard(profile_id) as batch:
                with closing(get_connection(self.config.db_path)) as conn:
                    with begin_immediate(conn):
                        max_row = conn.execute(
                            "SELECT COALESCE(MAX(session_number), 0) AS max_num FROM sessions WHERE profile_id = ?",
                            (profile_id,),
                        ).fetchone()
                        actual_session_number = max(
                            plan.session_number,
                            int(max_row["max_num"]) + 1 if max_row else 1,
                        )
                        if clean_title:
                            final_title = clean_title
                        elif focus_chapter is not None:
                            final_title = (
                                f"अध्याय चर्चा: {focus_chapter['title']}"
                                if language_mode == "hindi"
                                else f"Explore: {focus_chapter['title']}"
                            )
                        else:
                            final_title = (
                                f"सत्र {actual_session_number}"
                                if language_mode == "hindi"
                                else f"Session {actual_session_number}"
                            )

                        conn.execute(
                            """
                            INSERT INTO sessions (
                                id, profile_id, session_number, title, language_mode,
                                session_goal, opening_hook, target_thread_ids_json,
                                status, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                            """,
                            (
                                session_id,
                                profile_id,
                                actual_session_number,
                                final_title,
                                language_mode,
                                session_goal,
                                opening_hook,
                                json.dumps(target_thread_ids),
                                now,
                                now,
                            ),
                        )

                        # Guardrail 1: Lead-only tracking — set last_prompted_session_id ONLY on lead target
                        greeting_affect: AffectTag = "nostalgia_warm"
                        if target_thread_ids and focus_chapter is None and focus_annotation is None:
                            lead_id = target_thread_ids[0]
                            conn.execute(
                                """
                                UPDATE memory_items
                                SET last_prompted_session_id = ?, updated_at = ?
                                WHERE id = ? AND profile_id = ?
                                """,
                                (session_id, now, lead_id, profile_id),
                            )
                            lead_row = conn.execute(
                                "SELECT emotional_valence FROM memory_items WHERE id = ? AND profile_id = ?",
                                (lead_id, profile_id),
                            ).fetchone()
                            if lead_row is not None and lead_row["emotional_valence"] in (
                                "tender_grief",
                                "grief_loss",
                            ):
                                greeting_affect = "grief_loss"

                        greeting_script = self.language.resolve_adaptive_language(
                            opening_hook, language_mode
                        )
                        greeting_tts = self.language.build_tts_hints(
                            opening_hook, greeting_script, greeting_affect
                        )
                        conn.execute(
                            """
                            INSERT INTO turns (
                                id, session_id, profile_id, turn_index, role, text,
                                script_mode, affect_tag, audio_id, transcript_status,
                                engine_used, provider, model, tts_hints_json, created_at
                            ) VALUES (?, ?, ?, 0, 'assistant', ?, ?, ?, NULL, 'none', 'local', 'local', ?, ?, ?)
                            """,
                            (
                                greeting_turn_id,
                                session_id,
                                profile_id,
                                opening_hook,
                                greeting_script,
                                greeting_affect,
                                DEFAULT_PROVIDER_MODELS["local"],
                                json.dumps(greeting_tts),
                                now,
                            ),
                        )

                        greeting_meta: dict[str, Any] = {
                            "session_number": actual_session_number,
                            "language_mode": language_mode,
                            "affect_tag": greeting_affect,
                            "turn_index": 0,
                        }
                        if payload.focus_chapter_id:
                            greeting_meta["focus_chapter_id"] = payload.focus_chapter_id
                        elif focus_chapter is not None:
                            greeting_meta["focus_chapter_id"] = focus_chapter["id"]
                        if payload.focus_annotation_id:
                            greeting_meta["focus_annotation_id"] = payload.focus_annotation_id

                        batch.stage_in_tx(
                            conn,
                            profile_id=profile_id,
                            session_id=session_id,
                            chapter_id=focus_chapter["id"] if focus_chapter is not None else None,
                            speaker="assistant",
                            source="local",
                            event_type="session.greeting",
                            is_final=True,
                            language=language_mode,
                            raw_text=opening_hook,
                            turn_id=greeting_turn_id,
                            annotation_id=(
                                focus_annotation["id"] if focus_annotation is not None else None
                            ),
                            metadata=greeting_meta,
                            created_at=now,
                        )
                        created = conn.execute(
                            "SELECT * FROM sessions WHERE id = ? AND profile_id = ?",
                            (session_id, profile_id),
                        ).fetchone()
                        assert created is not None
                        session_out = self._row_to_session(created)
                batch.flush_after_commit()
                return session_out
        except sqlite3.IntegrityError as exc:
            raise BiographerAppError(
                409,
                "SESSION_CONFLICT",
                "Concurrent session creation conflict; please retry.",
            ) from exc

    def _romanize_label(self, label: str) -> str:
        parts: list[str] = []
        for token in label.split():
            if not _has_devanagari(token):
                parts.append(token)
                continue
            aliases = self.language.build_search_aliases(token).split()
            ascii_forms = [a for a in aliases if a.isascii() and a.isalnum()]
            if ascii_forms:
                # Pick shortest clean canonical form or first sorted match and capitalize
                parts.append(ascii_forms[0].capitalize())
            else:
                parts.append(token)
        return " ".join(parts)

    def _lookup_memory_display(
        self, profile_id: str, item_id: str, *, prefer_script: str
    ) -> tuple[str | None, str]:
        with closing(get_connection(self.config.db_path)) as conn:
            row = conn.execute(
                "SELECT label, aliases_json, emotional_valence FROM memory_items WHERE id = ? AND profile_id = ?",
                (item_id, profile_id),
            ).fetchone()
            if row is None:
                return None, "neutral"
            label = str(row["label"])
            aliases = _safe_json_list(row["aliases_json"])
            valence = str(row["emotional_valence"] or "neutral")
            if prefer_script in ("hinglish", "english"):
                roman_alias = next((a for a in aliases if not _has_devanagari(a)), None)
                if roman_alias:
                    return roman_alias, valence
                return (self._romanize_label(label) if _has_devanagari(label) else label), valence
            if prefer_script == "hindi":
                deva_alias = next((a for a in aliases if _has_devanagari(a)), None)
                if deva_alias:
                    return deva_alias, valence
            return label, valence

    def list_sessions(self, profile_id: str) -> list[SessionOut]:
        self.store.get_profile(profile_id)
        with closing(get_connection(self.config.db_path)) as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM sessions
                WHERE profile_id = ?
                ORDER BY session_number DESC, created_at DESC, id DESC
                """,
                (profile_id,),
            ).fetchall()
            return [self._row_to_session(row) for row in rows]

    def get_session_detail(self, session_id: str) -> SessionDetailOut:
        with closing(get_connection(self.config.db_path)) as conn:
            sess_row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if sess_row is None:
                raise BiographerAppError(
                    404,
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' was not found.",
                )
            session = self._row_to_session(sess_row)
            turn_rows = conn.execute(
                """
                SELECT *
                FROM turns
                WHERE session_id = ? AND profile_id = ?
                ORDER BY turn_index ASC, id ASC
                """,
                (session_id, session.profile_id),
            ).fetchall()
            turns = [self._row_to_turn(row) for row in turn_rows]

        memories = self.memory.list_memories(session.profile_id)
        unexplored_eras = self._compute_unexplored_eras(session.profile_id, memories)
        latest_affect: AffectTag = turns[-1].affect_tag if turns else "neutral_detail"
        suggestions = self._build_adaptive_suggestions(
            memories=memories,
            language_mode=session.language_mode,
            latest_affect=latest_affect,
            session_number=session.session_number,
            unexplored_eras=unexplored_eras,
        )
        return SessionDetailOut(
            session=session,
            turns=turns,
            adaptive_suggestions=suggestions,
        )

    def _build_adaptive_suggestions(
        self,
        *,
        memories: list[MemoryItemOut],
        language_mode: LanguageMode,
        latest_affect: AffectTag,
        session_number: int = 1,
        unexplored_eras: list[LifeEra] | None = None,
    ) -> list[str]:
        use_hindi = language_mode == "hindi"
        use_english = language_mode == "english"
        style_key = "hindi" if use_hindi else ("english" if use_english else "hinglish")
        blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
            memories
        )

        def _append_safe(target: list[str], text: str) -> None:
            if (
                not self._text_mentions_blocked(
                    text, blocked_keys, blocked_exact, blocked_tokens
                )
                and text not in target
            ):
                target.append(text)

        eligible = [
            m
            for m in memories
            if m.status in ("active", "explored")
            and not self._is_memory_blocked(m, blocked_keys, blocked_exact, blocked_tokens)
        ]
        threads = [m for m in eligible if m.item_type == "open_thread"]
        cues = [m for m in eligible if m.item_type == "sensory_cue"]
        pool = threads if threads else [m for m in eligible if m.item_type in ("person", "place", "era", "theme")]

        suggestions: list[str] = []
        for item in pool[:2]:
            if latest_affect == "grief_loss" or item.emotional_valence in ("tender_grief", "grief_loss"):
                if use_hindi:
                    _append_safe(
                        suggestions,
                        f"'{item.label}' से जुड़ी कोई शांत या स्नेह भरी याद, जिसे आप सहजता से साझा कर सकें।",
                    )
                elif use_english:
                    _append_safe(
                        suggestions,
                        f"A gentle, comforting memory connected to '{item.label}' that feels easy to share.",
                    )
                else:
                    _append_safe(
                        suggestions,
                        f"'{item.label}' se judi koi shant ya sneh bhari yaad, jise aap sahajta se baant sakein.",
                    )
            else:
                if use_hindi:
                    _append_safe(
                        suggestions,
                        f"'{item.label}' से जुड़ा कोई अनकहा किस्सा या उस दौर का अनुभव बताइए।",
                    )
                elif use_english:
                    _append_safe(
                        suggestions,
                        f"Share an untold story or moment connected to '{item.label}'.",
                    )
                else:
                    _append_safe(
                        suggestions,
                        f"'{item.label}' ke baare mein koi ankaha kissa ya us daur ka ehsaas batayein.",
                    )

        if cues and latest_affect != "grief_loss":
            cue_label = cues[0].label
            if use_hindi:
                _append_safe(suggestions, f"'{cue_label}' की खुशबू, स्वाद या उससे जुड़ा दृश्य याद कीजिए।")
            elif use_english:
                _append_safe(suggestions, f"Recall a familiar scent, taste, or quiet scene around '{cue_label}'.")
            else:
                _append_safe(suggestions, f"'{cue_label}' ki khushbu, swaad ya usse juda mahaul yaad kijiye.")

        if session_number > 1 and unexplored_eras and latest_affect != "grief_loss" and len(suggestions) < 3:
            for era in unexplored_eras:
                era_label = _ERA_PROGRESSION_LABELS[style_key].get(era, str(era))
                if self._text_mentions_blocked(
                    era, blocked_keys, blocked_exact, blocked_tokens
                ) or self._text_mentions_blocked(
                    era_label, blocked_keys, blocked_exact, blocked_tokens
                ):
                    continue
                if use_hindi:
                    _append_safe(
                        suggestions,
                        f"अगर आपका मन हो, तो अपने '{era_label}' के दौर से जुड़ा कोई नया किस्सा भी साझा कर सकते हैं।",
                    )
                elif use_english:
                    _append_safe(
                        suggestions,
                        f"Whenever you feel ready, we could also share a story from your {era_label}.",
                    )
                else:
                    _append_safe(
                        suggestions,
                        f"Agar aapka mann ho, to aap apne '{era_label}' ke daur se juda koi naya kissa bhi baant sakte hain.",
                    )
                break

        if not suggestions:
            if latest_affect == "grief_loss":
                if use_hindi:
                    _append_safe(suggestions, "आप बिना किसी दबाव के किसी शांत और सुकून देने वाली याद पर बात कर सकते हैं।")
                    _append_safe(suggestions, "अगर आप चाहें, तो हम अभी थोड़ा रुककर किसी हल्के विषय की ओर बढ़ सकते हैं।")
                elif use_english:
                    _append_safe(suggestions, "Share a quiet, comforting memory at your own pace, with no pressure at all.")
                    _append_safe(suggestions, "If you would like, we can pause for a moment or turn gently to another topic.")
                else:
                    _append_safe(suggestions, "Aap bina kisi dabav ke kisi shant aur sukoon dene wali yaad par baat kar sakte hain.")
                    _append_safe(suggestions, "Agar aap chahein, to hum abhi thoda ruk kar kisi halke vishay par ja sakte hain.")
            elif use_hindi:
                _append_safe(suggestions, "बचपन के घर या मोहल्ले की कोई खास याद साझा कीजिए।")
                _append_safe(suggestions, "परिवार या मित्रों में किस व्यक्ति का आपके जीवन पर गहरा असर रहा?")
            elif use_english:
                _append_safe(suggestions, "Share a favorite memory from your childhood home or neighborhood.")
                _append_safe(suggestions, "Which family member or friend left the deepest impression on your life?")
            else:
                _append_safe(suggestions, "Apne bachpan ke ghar ya mohalle ki koi khaas yaad batayein.")
                _append_safe(suggestions, "Parivar ya doston mein kis vyakti ka aapke jeevan par gehra asar raha?")
        return suggestions[:3]

    def _compute_unexplored_eras(
        self,
        profile_id: str,
        memories: list[MemoryItemOut],
        *,
        chapter_eras: set[str] | None = None,
    ) -> list[LifeEra]:
        if chapter_eras is None:
            with closing(get_connection(self.config.db_path)) as conn:
                rows = conn.execute(
                    "SELECT DISTINCT era FROM chapters WHERE profile_id = ?",
                    (profile_id,),
                ).fetchall()
                resolved_chapter_eras = {
                    str(r["era"])
                    for r in rows
                    if r["era"] and str(r["era"]) in _ALL_LIFE_ERAS
                }
        else:
            resolved_chapter_eras = set(chapter_eras)

        memory_eras: set[str] = {
            str(m.era)
            for m in memories
            if m.era and str(m.era) in _ALL_LIFE_ERAS
        } | {
            str(m.canonical_key)
            for m in memories
            if m.item_type == "era" and m.canonical_key in _ALL_LIFE_ERAS
        }
        covered_or_blocked_eras = memory_eras | resolved_chapter_eras
        blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
            memories
        )
        return [
            era
            for era in _ALL_LIFE_ERAS
            if era not in covered_or_blocked_eras
            and not self._text_mentions_blocked(
                era, blocked_keys, blocked_exact, blocked_tokens
            )
        ]

    def _build_live_system_prompt(
        self,
        *,
        session: SessionOut,
        requested_lang: LanguageMode,
        user_affect: AffectTag,
        memories: list[MemoryItemOut],
        unexplored_eras: list[LifeEra] | None = None,
    ) -> str:
        blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
            memories
        )
        active_anchors = [
            f"{m.item_type}: {m.label}"
            for m in memories
            if m.status in ("active", "explored")
            and not self._is_memory_blocked(m, blocked_keys, blocked_exact, blocked_tokens)
        ][:8]
        excluded_labels: list[str] = []
        seen_excluded: set[str] = set()
        for mem in memories:
            if mem.status in ("deferred", "resolved", "archived"):
                label_clean = self.language.normalize_nfc(mem.label).strip()
                if label_clean and label_clean.casefold() not in seen_excluded:
                    seen_excluded.add(label_clean.casefold())
                    excluded_labels.append(label_clean)

        lang_guidance = {
            "hindi": "Respond in warm, natural Devanagari Hindi, adapting naturally if the user clearly switches to English or Hinglish.",
            "hinglish": "Respond in warm, natural Romanized Hinglish by default, and seamlessly mirror pure English or Devanagari Hindi if the user writes or speaks in it.",
            "english": "Respond in warm, clear, respectful English, adapting seamlessly if the user switches to Hinglish or Devanagari Hindi.",
            "auto": "Match the user's language and script smoothly (English, Hinglish, Devanagari Hindi, or code-mixed).",
        }.get(
            requested_lang,
            "Match the user's language and script smoothly (English, Hinglish, Devanagari Hindi, or code-mixed).",
        )

        affect_guidance = {
            "grief_loss": (
                "The user is sharing grief or loss. Offer tender condolence, gentle pacing, and "
                "ZERO celebratory or upbeat phrasing."
            ),
            "hesitant_skip": (
                "The user wants to skip or defer this topic. Respect the boundary immediately without "
                "probing further, and gently pivot to an unrelated topic."
            ),
            "struggle_conflict": (
                "The user is describing hardship or struggle. Validate their resilience warmly without minimizing."
            ),
            "pride_milestone": (
                "The user is sharing a proud milestone. Appreciate it warmly in respectful 'aap' register."
            ),
            "nostalgia_warm": (
                "The user is sharing a warm memory. Reflect sensory/emotional details and ask one focused follow-up."
            ),
            "neutral_detail": (
                "Acknowledge the concrete details warmly and ask one focused, curious follow-up question."
            ),
        }[user_affect]

        lines = [
            "You are an empathetic, culturally attuned Indian life biographer.",
            "ALWAYS use respectful 'aap' honorific register (never 'tum' or 'tu').",
            lang_guidance,
            affect_guidance,
            f"Current session goal: {session.session_goal}",
            "Keep replies concise (2-4 sentences) ending with at most one gentle question, never repeating earlier questions.",
        ]
        if session.session_number == 1:
            lines.append(
                "Session 1 introductory arc: warmly orient the storyteller on the calm pace and life-book purpose, "
                "and guide gently from introduction and roots -> family and household -> formative people and early memories, "
                "always reflecting concrete user details first."
            )
        elif session.session_number > 1 and unexplored_eras:
            safe_eras = [
                era
                for era in unexplored_eras
                if not self._text_mentions_blocked(
                    era, blocked_keys, blocked_exact, blocked_tokens
                )
            ]
            if safe_eras:
                lines.append(
                    f"Session {session.session_number} progression: deepen prior threads with concrete follow-ups and, "
                    f"when natural, gently bridge toward unexplored life eras ({', '.join(safe_eras[:3])})."
                )
        if active_anchors:
            lines.append("Known profile memories: " + "; ".join(active_anchors))
        if excluded_labels:
            lines.append(
                "DO NOT bring up, mention, or ask about these deferred, resolved, or archived topics: "
                + "; ".join(excluded_labels)
            )
        return "\n".join(lines)

    @staticmethod
    def _session_not_active_error(status: str, session_id: str) -> BiographerAppError:
        if status == "completed":
            return BiographerAppError(
                409,
                "SESSION_COMPLETED",
                f"Session '{session_id}' is already completed.",
            )
        return BiographerAppError(
            409,
            "SESSION_PAUSED",
            f"Session '{session_id}' is paused. Resume before adding turns.",
        )

    def _insert_turn_pair_and_logs_locked(
        self,
        *,
        session_id: str,
        profile_id: str,
        user_text: str,
        user_script_mode: str,
        user_affect: AffectTag,
        audio_id: str | None,
        transcript_status: TranscriptStatus,
        user_tts: dict[str, Any],
        assistant_text: str,
        assistant_script_mode: str,
        assistant_affect: AffectTag,
        assistant_tts: dict[str, Any],
        engine_used: str,
        provider: ProviderName,
        model: str | None,
        requested_language: str = "auto",
        stt_transcript_text: str | None = None,
        assistant_interrupted: bool = False,
        channel: str = "rest",
    ) -> tuple[TurnOut, TurnOut, TranscriptLogOut]:
        now = _utc_now()
        user_turn_id = str(uuid.uuid4())
        assistant_turn_id = str(uuid.uuid4())

        try:
            with self.transcript_logs.profile_write_guard(profile_id) as batch:
                with closing(get_connection(self.config.db_path)) as conn:
                    with begin_immediate(conn):
                        fresh_sess = conn.execute(
                            "SELECT profile_id, status FROM sessions WHERE id = ?",
                            (session_id,),
                        ).fetchone()
                        if fresh_sess is None or fresh_sess["profile_id"] != profile_id:
                            raise BiographerAppError(
                                404,
                                "SESSION_NOT_FOUND",
                                f"Session '{session_id}' was not found.",
                            )
                        if fresh_sess["status"] != "active":
                            raise self._session_not_active_error(
                                str(fresh_sess["status"]), session_id
                            )

                        max_row = conn.execute(
                            "SELECT COALESCE(MAX(turn_index), -1) AS max_idx FROM turns WHERE session_id = ?",
                            (session_id,),
                        ).fetchone()
                        next_idx = int(max_row["max_idx"]) + 1 if max_row is not None else 0
                        user_idx = next_idx
                        assistant_idx = next_idx + 1

                        conn.execute(
                            """
                            INSERT INTO turns (
                                id, session_id, profile_id, turn_index, role, text,
                                script_mode, affect_tag, audio_id, transcript_status,
                                engine_used, provider, model, tts_hints_json, created_at
                            ) VALUES (?, ?, ?, ?, 'user', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                user_turn_id,
                                session_id,
                                profile_id,
                                user_idx,
                                user_text,
                                user_script_mode,
                                user_affect,
                                audio_id,
                                transcript_status,
                                engine_used,
                                provider,
                                model,
                                json.dumps(user_tts),
                                now,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT INTO turns (
                                id, session_id, profile_id, turn_index, role, text,
                                script_mode, affect_tag, audio_id, transcript_status,
                                engine_used, provider, model, tts_hints_json, created_at
                            ) VALUES (?, ?, ?, ?, 'assistant', ?, ?, ?, NULL, 'none', ?, ?, ?, ?, ?)
                            """,
                            (
                                assistant_turn_id,
                                session_id,
                                profile_id,
                                assistant_idx,
                                assistant_text,
                                assistant_script_mode,
                                assistant_affect,
                                engine_used,
                                provider,
                                model,
                                json.dumps(assistant_tts),
                                now,
                            ),
                        )
                        conn.execute(
                            "UPDATE sessions SET updated_at = ? WHERE id = ? AND profile_id = ?",
                            (now, session_id, profile_id),
                        )

                        if stt_transcript_text:
                            batch.stage_in_tx(
                                conn,
                                profile_id=profile_id,
                                session_id=session_id,
                                speaker="user",
                                source=provider,
                                event_type="turn.user_transcribed",
                                is_final=True,
                                language=requested_language,
                                raw_text=stt_transcript_text,
                                audio_id=audio_id,
                                turn_id=user_turn_id,
                                metadata={
                                    "status": "succeeded",
                                    "provider": provider,
                                    "model": model,
                                    "channel": channel,
                                },
                                created_at=now,
                            )

                        user_log = batch.stage_in_tx(
                            conn,
                            profile_id=profile_id,
                            session_id=session_id,
                            speaker="user",
                            source=provider,
                            event_type="turn.user",
                            is_final=True,
                            language=requested_language,
                            raw_text=user_text,
                            audio_id=audio_id,
                            turn_id=user_turn_id,
                            metadata={
                                "turn_index": user_idx,
                                "script_mode": user_script_mode,
                                "affect_tag": user_affect,
                                "transcript_status": transcript_status,
                                "engine_used": engine_used,
                                "model": model,
                                "channel": channel,
                            },
                            created_at=now,
                        )
                        batch.stage_in_tx(
                            conn,
                            profile_id=profile_id,
                            session_id=session_id,
                            speaker="assistant",
                            source=provider,
                            event_type="turn.assistant",
                            is_final=True,
                            language=requested_language,
                            raw_text=assistant_text,
                            turn_id=assistant_turn_id,
                            metadata={
                                "turn_index": assistant_idx,
                                "script_mode": assistant_script_mode,
                                "affect_tag": assistant_affect,
                                "engine_used": engine_used,
                                "model": model,
                                "assistant_interrupted": bool(assistant_interrupted),
                                "channel": channel,
                            },
                            created_at=now,
                        )

                        u_row = conn.execute(
                            "SELECT * FROM turns WHERE id = ?",
                            (user_turn_id,),
                        ).fetchone()
                        a_row = conn.execute(
                            "SELECT * FROM turns WHERE id = ?",
                            (assistant_turn_id,),
                        ).fetchone()
                        assert u_row is not None and a_row is not None
                        user_turn_out = self._row_to_turn(u_row)
                        assistant_turn_out = self._row_to_turn(a_row)
                batch.flush_after_commit()
                return user_turn_out, assistant_turn_out, user_log
        except sqlite3.IntegrityError as exc:
            raise BiographerAppError(
                409,
                "TURN_CONFLICT",
                "Concurrent turn submission conflict; please retry.",
            ) from exc

    def _insert_turn_pair_locked(
        self,
        *,
        session_id: str,
        profile_id: str,
        user_text: str,
        user_script_mode: str,
        user_affect: AffectTag,
        audio_id: str | None,
        transcript_status: TranscriptStatus,
        user_tts: dict[str, Any],
        assistant_text: str,
        assistant_script_mode: str,
        assistant_affect: AffectTag,
        assistant_tts: dict[str, Any],
        engine_used: str,
        provider: ProviderName,
        model: str | None,
    ) -> tuple[TurnOut, TurnOut]:
        user_turn_out, assistant_turn_out, _user_log = self._insert_turn_pair_and_logs_locked(
            session_id=session_id,
            profile_id=profile_id,
            user_text=user_text,
            user_script_mode=user_script_mode,
            user_affect=user_affect,
            audio_id=audio_id,
            transcript_status=transcript_status,
            user_tts=user_tts,
            assistant_text=assistant_text,
            assistant_script_mode=assistant_script_mode,
            assistant_affect=assistant_affect,
            assistant_tts=assistant_tts,
            engine_used=engine_used,
            provider=provider,
            model=model,
        )
        return user_turn_out, assistant_turn_out

    def _record_failed_reply_stt(
        self,
        *,
        profile_id: str,
        session_id: str,
        provider: ProviderName,
        model: str | None,
        audio_id: str | None,
        language: str,
        transcribed_text: str,
        error_code: str,
    ) -> None:
        if not transcribed_text:
            return
        with self.lock_registry.acquire(session_id):
            with self.transcript_logs.profile_write_guard(profile_id) as batch:
                with closing(get_connection(self.config.db_path)) as conn:
                    with begin_immediate(conn):
                        batch.stage_in_tx(
                            conn,
                            profile_id=profile_id,
                            session_id=session_id,
                            speaker="user",
                            source=provider,
                            event_type="turn.user_transcribed",
                            is_final=True,
                            language=language,
                            raw_text=transcribed_text,
                            audio_id=audio_id,
                            metadata={
                                "status": "failed_reply",
                                "error_code": error_code,
                                "provider": provider,
                                "model": model,
                                "channel": "rest",
                            },
                        )
                batch.flush_after_commit()

    def submit_turn(
        self,
        session_id: str,
        payload: TurnCreate,
        ephemeral_provider: ProviderName | None = None,
        ephemeral_api_key: str | None = None,
        ephemeral_model: str | None = None,
    ) -> TurnPairOut:
        with closing(get_connection(self.config.db_path)) as conn:
            sess_row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if sess_row is None:
                raise BiographerAppError(
                    404,
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' was not found.",
                )
            session = self._row_to_session(sess_row)
            if session.status != "active":
                raise self._session_not_active_error(session.status, session_id)
            turn_rows = conn.execute(
                """
                SELECT *
                FROM turns
                WHERE session_id = ? AND profile_id = ?
                ORDER BY turn_index ASC, id ASC
                """,
                (session_id, session.profile_id),
            ).fetchall()
            prior_turns = [self._row_to_turn(r) for r in turn_rows]

        profile = self.store.get_profile(session.profile_id)
        requested_lang: LanguageMode = (
            payload.language_mode or session.language_mode or profile.preferred_language or "hinglish"
        )

        # TL INV-2 Watchpoint: strictly verify audio_id belongs to session.profile_id
        audio_id = payload.audio_id.strip() if payload.audio_id and payload.audio_id.strip() else None
        audio_meta = None
        if audio_id is not None:
            audio_meta = self.audio.get_asset_meta(audio_id)
            if audio_meta.profile_id != session.profile_id:
                raise BiographerAppError(
                    404,
                    "AUDIO_NOT_FOUND",
                    f"Audio asset '{audio_id}' was not found.",
                )

        raw_user_text = self.language.normalize_nfc(payload.user_text).strip() if payload.user_text else ""
        if not raw_user_text and audio_id is None:
            raise BiographerAppError(
                422,
                "EMPTY_TURN",
                "Either user_text or audio_id must be provided.",
            )

        # Resolve provider precedence: ephemeral header -> payload -> stored settings -> local
        stored = self.store.get_settings_with_secret(session.profile_id)
        resolved_provider: ProviderName = (
            ephemeral_provider or payload.provider or stored.provider or "local"
        )
        if resolved_provider == "anthropic" and audio_id is not None:
            raise BiographerAppError(
                422,
                "UNSUPPORTED_AUDIO_PROVIDER",
                "Anthropic does not support audio attachments or transcription; please send text only or select Gemini/OpenAI/Local.",
                details={"provider": "anthropic"},
            )
        clean_ephemeral_model = (
            ephemeral_model.strip() if ephemeral_model and ephemeral_model.strip() else None
        )
        clean_payload_model = (
            payload.model.strip() if payload.model and payload.model.strip() else None
        )
        resolved_model: str = (
            clean_ephemeral_model
            or clean_payload_model
            or (stored.model if stored.provider == resolved_provider else None)
            or DEFAULT_PROVIDER_MODELS[resolved_provider]
        )

        resolved_api_key: str | None = None
        resolved_base_url: str | None = None
        if resolved_provider != "local":
            clean_ephemeral_key = (
                ephemeral_api_key.strip()
                if ephemeral_api_key and ephemeral_api_key.strip() and not is_masked_hint(ephemeral_api_key)
                else None
            )
            stored_key = stored.api_key if stored.provider == resolved_provider else None
            resolved_api_key = clean_ephemeral_key or stored_key or resolve_env_key(resolved_provider)
            if not resolved_api_key:
                raise BiographerAppError(
                    401,
                    "LLM_AUTH_ERROR",
                    f"API key is required for live provider '{resolved_provider}'.",
                    details={"provider": resolved_provider},
                )
            resolved_base_url = stored.base_url if stored.provider == resolved_provider else None

        # Pre-check audio bytes if live provider needs audio payload (always close handle via try/finally)
        audio_bytes: bytes | None = None
        audio_mime: str | None = None
        if resolved_provider != "local" and audio_id is not None and audio_meta is not None:
            _status, _headers, fp, _offset, _length = self.audio.open_range_stream(audio_id, None)
            try:
                audio_bytes = fp.read()
            finally:
                fp.close()
            audio_mime = audio_meta.mime_type

        extracted_memories: list[MemoryItemOut] = []
        effective_user_text = raw_user_text
        effective_transcript_status: TranscriptStatus

        if resolved_provider == "local":
            engine_used = "local"
            with self.lock_registry.acquire(session_id):
                with closing(get_connection(self.config.db_path)) as conn:
                    fresh_row = conn.execute(
                        "SELECT * FROM sessions WHERE id = ?",
                        (session_id,),
                    ).fetchone()
                    if fresh_row is None:
                        raise BiographerAppError(
                            404,
                            "SESSION_NOT_FOUND",
                            f"Session '{session_id}' was not found.",
                        )
                    session = self._row_to_session(fresh_row)
                    if session.status != "active":
                        raise self._session_not_active_error(session.status, session_id)
                    fresh_turn_rows = conn.execute(
                        """
                        SELECT *
                        FROM turns
                        WHERE session_id = ? AND profile_id = ?
                        ORDER BY turn_index ASC, id ASC
                        """,
                        (session_id, session.profile_id),
                    ).fetchall()
                    prior_turns = [self._row_to_turn(r) for r in fresh_turn_rows]

                if not raw_user_text and audio_id is not None:
                    # Guardrail 3 & INV-8: Never fabricate transcript text for local audio-only turns
                    effective_user_text = ""
                    effective_transcript_status = "none"
                    user_script_mode = self.language.detect_script_mode("", requested_lang)
                    user_affect: AffectTag = "neutral_detail"
                    assistant_text = self._local_engine.compose_audio_only_reply(
                        requested_lang=requested_lang,
                        prior_assistant_texts=[t.text for t in prior_turns if t.role == "assistant"],
                        session_turn_count=len(prior_turns),
                    )
                    assistant_script_mode = self.language.detect_script_mode(
                        assistant_text, requested_lang
                    )
                    assistant_affect: AffectTag = "neutral_detail"
                else:
                    effective_transcript_status = (
                        payload.transcript_status
                        if payload.transcript_status is not None
                        else ("user_edited" if audio_id is not None else "none")
                    )
                    user_script_mode = self.language.resolve_adaptive_language(
                        effective_user_text, requested_lang
                    )
                    user_affect = self.language.classify_affect(effective_user_text)
                    extracted_memories = self.memory.extract_and_upsert(
                        session.profile_id,
                        session_id,
                        effective_user_text,
                        user_affect,
                    )
                    fresh_memories = self.memory.list_memories(session.profile_id)
                    unexplored_eras = self._compute_unexplored_eras(
                        session.profile_id, fresh_memories
                    )
                    assistant_text = self._local_engine.compose_reply(
                        user_text=effective_user_text,
                        user_script_mode=user_script_mode,
                        requested_lang=requested_lang,
                        affect_tag=user_affect,
                        extracted_memories=extracted_memories,
                        all_memories=fresh_memories,
                        prior_turns=prior_turns,
                        session=session,
                        unexplored_eras=unexplored_eras,
                    )
                    assistant_script_mode = self.language.resolve_adaptive_language(
                        assistant_text, requested_lang
                    )
                    assistant_affect = user_affect

                user_tts = self.language.build_tts_hints(
                    effective_user_text, user_script_mode, user_affect
                )
                assistant_tts = self.language.build_tts_hints(
                    assistant_text, assistant_script_mode, assistant_affect
                )
                user_turn_out, assistant_turn_out, user_log = (
                    self._insert_turn_pair_and_logs_locked(
                        session_id=session_id,
                        profile_id=session.profile_id,
                        user_text=effective_user_text,
                        user_script_mode=user_script_mode,
                        user_affect=user_affect,
                        audio_id=audio_id,
                        transcript_status=effective_transcript_status,
                        user_tts=user_tts,
                        assistant_text=assistant_text,
                        assistant_script_mode=assistant_script_mode,
                        assistant_affect=assistant_affect,
                        assistant_tts=assistant_tts,
                        engine_used=engine_used,
                        provider=resolved_provider,
                        model=resolved_model,
                        requested_language=requested_lang,
                        channel="rest",
                    )
                )
                if effective_user_text:
                    self._attach_memory_provenance(
                        profile_id=session.profile_id,
                        session_id=session_id,
                        memories=extracted_memories,
                        turn_id=user_turn_out.id,
                        transcript_log_id=user_log.id,
                        audio_id=audio_id,
                        source_quote=effective_user_text[:280],
                        source_timestamp=user_log.created_at,
                        source_timestamp_ms=user_log.timestamp_ms,
                    )
        else:
            assert resolved_api_key is not None
            engine_used = "live_llm"
            memories_snapshot = self.memory.list_memories(session.profile_id)
            stt_transcript_text: str | None = None

            if not raw_user_text and audio_id is not None:
                assert audio_bytes is not None and audio_mime is not None
                if resolved_provider == "anthropic":
                    # Anthropic does not support audio transcription -> raises 422 UNSUPPORTED_AUDIO_PROVIDER
                    try:
                        self.llm_client.transcribe_audio(
                            provider="anthropic",
                            api_key=resolved_api_key,
                            model=resolved_model,
                            audio_bytes=audio_bytes,
                            audio_mime=audio_mime,
                            language_hint=requested_lang,
                            base_url=resolved_base_url,
                        )
                    except BiographerAppError:
                        raise
                    except Exception as exc:
                        raise BiographerAppError(
                            502,
                            "LLM_UPSTREAM_ERROR",
                            redact_secrets(
                                f"Live provider '{resolved_provider}' failed: {exc}",
                                [resolved_api_key],
                            ),
                        ) from exc
                if resolved_provider == "gemini":
                    try:
                        tx = self.llm_client.transcribe_audio(
                            provider="gemini",
                            api_key=resolved_api_key,
                            model=resolved_model,
                            audio_bytes=audio_bytes,
                            audio_mime=audio_mime,
                            language_hint=requested_lang,
                            base_url=resolved_base_url,
                        )
                    except BiographerAppError:
                        raise
                    except Exception as exc:
                        raise BiographerAppError(
                            502,
                            "LLM_UPSTREAM_ERROR",
                            redact_secrets(
                                f"Live provider '{resolved_provider}' failed: {exc}",
                                [resolved_api_key],
                            ),
                        ) from exc
                    effective_user_text = self.language.normalize_nfc(tx.text).strip()
                    effective_transcript_status = "transcribed" if effective_user_text else "none"
                    if effective_user_text:
                        stt_transcript_text = effective_user_text
                else:
                    effective_transcript_status = "none"
            else:
                effective_transcript_status = (
                    payload.transcript_status
                    if payload.transcript_status is not None
                    else ("user_edited" if audio_id is not None else "none")
                )

            user_script_mode = (
                self.language.resolve_adaptive_language(effective_user_text, requested_lang)
                if effective_user_text
                else self.language.detect_script_mode("", requested_lang)
            )
            user_affect = self.language.classify_affect(effective_user_text)
            unexplored_eras = self._compute_unexplored_eras(
                session.profile_id, memories_snapshot
            )
            system_prompt = self._build_live_system_prompt(
                session=session,
                requested_lang=requested_lang,
                user_affect=user_affect,
                memories=memories_snapshot,
                unexplored_eras=unexplored_eras,
            )
            messages: list[dict[str, str]] = [
                {"role": t.role, "content": t.text}
                for t in prior_turns
                if t.text.strip()
            ]
            if effective_user_text:
                messages.append({"role": "user", "content": effective_user_text})
            elif resolved_provider == "openai":
                messages.append({"role": "user", "content": ""})

            send_audio_bytes: bytes | None = None
            send_audio_mime: str | None = None
            if audio_bytes is not None and (
                (resolved_provider == "openai" and not raw_user_text)
                or (resolved_provider == "gemini" and (bool(raw_user_text) or not effective_user_text))
            ):
                send_audio_bytes = audio_bytes
                send_audio_mime = audio_mime

            try:
                provider_res = self.llm_client.generate_reply(
                    provider=resolved_provider,
                    api_key=resolved_api_key,
                    model=resolved_model,
                    system_prompt=system_prompt,
                    messages=messages,
                    audio_bytes=send_audio_bytes,
                    audio_mime=send_audio_mime,
                    base_url=resolved_base_url,
                )
            except BiographerAppError as exc:
                if stt_transcript_text:
                    self._record_failed_reply_stt(
                        profile_id=session.profile_id,
                        session_id=session_id,
                        provider=resolved_provider,
                        model=resolved_model,
                        audio_id=audio_id,
                        language=requested_lang,
                        transcribed_text=stt_transcript_text,
                        error_code=exc.code,
                    )
                raise
            except Exception as exc:  # pragma: no cover - defensive secret scrub
                if stt_transcript_text:
                    self._record_failed_reply_stt(
                        profile_id=session.profile_id,
                        session_id=session_id,
                        provider=resolved_provider,
                        model=resolved_model,
                        audio_id=audio_id,
                        language=requested_lang,
                        transcribed_text=stt_transcript_text,
                        error_code="LLM_UPSTREAM_ERROR",
                    )
                raise BiographerAppError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    redact_secrets(
                        f"Live provider '{resolved_provider}' failed: {exc}",
                        [resolved_api_key],
                    ),
                ) from exc

            if (
                resolved_provider == "openai"
                and not raw_user_text
                and provider_res.transcript_text
            ):
                effective_user_text = self.language.normalize_nfc(
                    provider_res.transcript_text
                ).strip()
                effective_transcript_status = (
                    "transcribed" if effective_user_text else "none"
                )
                if effective_user_text:
                    stt_transcript_text = effective_user_text
                user_script_mode = self.language.resolve_adaptive_language(
                    effective_user_text, requested_lang
                )
                user_affect = self.language.classify_affect(effective_user_text)

            assistant_text = self.language.normalize_nfc(provider_res.text).strip()
            resolved_model = provider_res.model or resolved_model
            assistant_script_mode = self.language.resolve_adaptive_language(
                assistant_text, requested_lang
            )
            assistant_affect = user_affect

            user_tts = self.language.build_tts_hints(
                effective_user_text, user_script_mode, user_affect
            )
            assistant_tts = self.language.build_tts_hints(
                assistant_text, assistant_script_mode, assistant_affect
            )
            with self.lock_registry.acquire(session_id):
                user_turn_out, assistant_turn_out, user_log = (
                    self._insert_turn_pair_and_logs_locked(
                        session_id=session_id,
                        profile_id=session.profile_id,
                        user_text=effective_user_text,
                        user_script_mode=user_script_mode,
                        user_affect=user_affect,
                        audio_id=audio_id,
                        transcript_status=effective_transcript_status,
                        user_tts=user_tts,
                        assistant_text=assistant_text,
                        assistant_script_mode=assistant_script_mode,
                        assistant_affect=assistant_affect,
                        assistant_tts=assistant_tts,
                        engine_used=engine_used,
                        provider=resolved_provider,
                        model=resolved_model,
                        requested_language=requested_lang,
                        stt_transcript_text=stt_transcript_text,
                        channel="rest",
                    )
                )
                # Extract memories after committing turns when live provider produced/received text
                if effective_user_text:
                    extracted_memories = self._extract_memories_with_provenance(
                        profile_id=session.profile_id,
                        session_id=session_id,
                        text=effective_user_text,
                        affect_tag=user_affect,
                        turn_id=user_turn_out.id,
                        transcript_log_id=user_log.id,
                        audio_id=audio_id,
                        source_quote=effective_user_text[:280],
                        source_timestamp=user_log.created_at,
                        source_timestamp_ms=user_log.timestamp_ms,
                    )

        updated_memories = self.memory.list_memories(session.profile_id)
        updated_unexplored = self._compute_unexplored_eras(
            session.profile_id, updated_memories
        )
        suggestions = self._build_adaptive_suggestions(
            memories=updated_memories,
            language_mode=requested_lang,
            latest_affect=user_affect,
            session_number=session.session_number,
            unexplored_eras=updated_unexplored,
        )
        return TurnPairOut(
            session_id=session_id,
            user_turn=user_turn_out,
            assistant_turn=assistant_turn_out,
            extracted_memories=extracted_memories,
            adaptive_suggestions=suggestions,
            session_goal=session.session_goal,
        )

    def _build_blocked_memory_filter(
        self, memories: list[MemoryItemOut]
    ) -> tuple[set[str], set[str], set[str]]:
        return _build_blocked_memory_filter(self.language, memories)

    def _text_mentions_blocked(
        self,
        text: str | None,
        blocked_keys: set[str],
        blocked_exact_forms: set[str],
        blocked_tokens: set[str],
    ) -> bool:
        return _text_mentions_blocked(
            self.language, text, blocked_keys, blocked_exact_forms, blocked_tokens
        )

    def _is_memory_blocked(
        self,
        mem: MemoryItemOut,
        blocked_keys: set[str],
        blocked_exact_forms: set[str],
        blocked_tokens: set[str],
    ) -> bool:
        return _is_memory_blocked(
            self.language, mem, blocked_keys, blocked_exact_forms, blocked_tokens
        )

    def _extract_last_question(self, text: str) -> str | None:
        nfc = self.language.normalize_nfc(text).strip()
        if not nfc:
            return None
        sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(nfc) if s.strip()]
        chosen = ""
        for sent in reversed(sentences):
            if "?" in sent:
                chosen = sent
                break
        if not chosen:
            chosen = sentences[-1] if sentences else nfc
        if len(chosen) > 180:
            chosen = chosen[:177].rstrip() + "..."
        return chosen

    def _resolve_reply_language(
        self, session: SessionOut, turns: list[TurnOut]
    ) -> Literal["hindi", "hinglish", "english"]:
        if session.language_mode == "hindi":
            return "hindi"
        if session.language_mode == "english":
            return "english"
        if session.language_mode == "hinglish":
            for turn in reversed(turns):
                if turn.role == "user" and turn.text.strip():
                    detected = self.language.resolve_adaptive_language(
                        turn.text, requested="hinglish"
                    )
                    if detected == "english":
                        return "english"
                    if detected == "hindi":
                        return "hindi"
                    return "hinglish"
            return "hinglish"
        for turn in reversed(turns):
            if turn.role == "user" and turn.text.strip():
                if turn.script_mode == "hindi":
                    return "hindi"
                if turn.script_mode == "mixed":
                    nfc = self.language.normalize_nfc(turn.text)
                    deva_tokens = _DEVANAGARI_WORD_RE.findall(nfc)
                    latin_tokens = _LATIN_LETTER_TOKEN_RE.findall(nfc)
                    return "hindi" if len(deva_tokens) > len(latin_tokens) else "hinglish"
                detected = self.language.resolve_adaptive_language(
                    turn.text, requested="auto"
                )
                if detected == "english":
                    return "english"
                return "hinglish"
        return "hinglish"

    def _resolve_use_hindi(
        self, session: SessionOut, turns: list[TurnOut]
    ) -> bool:
        return self._resolve_reply_language(session, turns) == "hindi"

    def _build_thread_snapshot(
        self,
        *,
        turns: list[TurnOut],
        memories: list[MemoryItemOut],
        draft_user_text: str | None = None,
        interrupted_assistant_text: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        blocked_keys, blocked_exact, blocked_tokens = self._build_blocked_memory_filter(
            memories
        )
        eligible = [
            m
            for m in memories
            if m.status in ("active", "explored")
            and not self._is_memory_blocked(m, blocked_keys, blocked_exact, blocked_tokens)
        ]

        seen_labels: set[str] = set()
        open_threads: list[str] = []
        entity_threads: list[str] = []
        for mem in eligible:
            clean_label = self.language.normalize_nfc(mem.label).strip()
            if not clean_label:
                continue
            fold = clean_label.casefold()
            if mem.item_type == "open_thread":
                if fold not in seen_labels:
                    seen_labels.add(fold)
                    open_threads.append(clean_label)
            elif mem.item_type in ("person", "place", "era", "theme"):
                if fold not in seen_labels:
                    seen_labels.add(fold)
                    entity_threads.append(clean_label)

        active_threads = (open_threads[:3] if open_threads else entity_threads[:3])

        paused_affect: AffectTag = "neutral_detail"
        saw_skip_user_turn = False
        for turn in reversed(turns):
            if turn.role == "user":
                if turn.affect_tag == "hesitant_skip":
                    saw_skip_user_turn = True
                    continue
                paused_affect = turn.affect_tag
                break
        else:
            if saw_skip_user_turn:
                paused_affect = "hesitant_skip"
            elif turns:
                paused_affect = turns[-1].affect_tag

        last_user_snippet: str | None = None
        for turn in reversed(turns):
            if turn.role != "user":
                continue
            if turn.affect_tag == "hesitant_skip":
                continue
            txt = self.language.normalize_nfc(turn.text).strip()
            if not txt:
                continue
            if self._text_mentions_blocked(
                txt, blocked_keys, blocked_exact, blocked_tokens
            ):
                continue
            last_user_snippet = txt[:157].rstrip() + "..." if len(txt) > 160 else txt
            break

        last_biographer_question: str | None = None
        for turn in reversed(turns):
            if turn.role != "assistant":
                continue
            txt = self.language.normalize_nfc(turn.text).strip()
            if not txt:
                continue
            if self._text_mentions_blocked(
                txt, blocked_keys, blocked_exact, blocked_tokens
            ):
                continue
            last_biographer_question = self._extract_last_question(txt)
            if last_biographer_question:
                break

        last_topic_label: str | None = None
        if last_user_snippet:
            snippet_tokens = {
                t.casefold()
                for t in self.language.build_search_aliases(last_user_snippet).split()
            }
            for pool in (
                [m for m in eligible if m.item_type == "open_thread"],
                [
                    m
                    for m in eligible
                    if m.item_type in ("person", "place", "era", "theme")
                ],
            ):
                for mem in pool:
                    mem_tokens = {
                        t.casefold()
                        for t in self.language.build_search_aliases(mem.label).split()
                        if t.casefold() not in _KEYWORD_STOPWORDS
                    }
                    if snippet_tokens & mem_tokens:
                        last_topic_label = self.language.normalize_nfc(mem.label).strip()
                        break
                if last_topic_label:
                    break
        if not last_topic_label and active_threads:
            last_topic_label = active_threads[0]

        safe_draft: str | None = None
        if draft_user_text is not None:
            cand = self.language.normalize_nfc(draft_user_text).strip()
            if cand and not self._text_mentions_blocked(
                cand, blocked_keys, blocked_exact, blocked_tokens
            ):
                safe_draft = cand

        safe_interrupted: str | None = None
        if interrupted_assistant_text is not None:
            cand_int = self.language.normalize_nfc(interrupted_assistant_text).strip()
            if cand_int and not self._text_mentions_blocked(
                cand_int, blocked_keys, blocked_exact, blocked_tokens
            ):
                safe_interrupted = cand_int

        snapshot: dict[str, Any] = {
            "last_topic_label": last_topic_label,
            "last_user_snippet": last_user_snippet,
            "last_biographer_question": last_biographer_question,
            "active_threads": active_threads,
            "draft_user_text": safe_draft,
            "interrupted_assistant_text": safe_interrupted,
            "paused_affect": paused_affect,
        }
        if reason is not None:
            clean_reason = self.language.normalize_nfc(reason).strip()
            if clean_reason and not self._text_mentions_blocked(
                clean_reason, blocked_keys, blocked_exact, blocked_tokens
            ):
                snapshot["reason"] = clean_reason
        return snapshot

    @staticmethod
    def _compose_pause_summary(
        *,
        use_hindi: bool = False,
        lang_style: Literal["hindi", "hinglish", "english"] | None = None,
        paused_affect: AffectTag,
        topic: str | None,
        has_draft: bool,
    ) -> str:
        style = lang_style or ("hindi" if use_hindi else "hinglish")
        if paused_affect == "grief_loss":
            if style == "hindi":
                if topic:
                    return (
                        f"हमने '{topic}' से जुड़ी आपकी संवेदनशील बातचीत को यहीं सुरक्षित विराम दिया है। "
                        "आप बिल्कुल अपनी गति से विश्राम कीजिए — जब आप सहज महसूस करें, हम यहीं से शांति से आगे बढ़ेंगे।"
                    )
                return (
                    "हमने आपकी इस संवेदनशील बातचीत को यहीं सुरक्षित विराम दिया है। "
                    "आप बिना किसी जल्दबाज़ी के विश्राम कीजिए — जब आप सहज हों, हम यहीं से शांति से आगे बढ़ेंगे।"
                )
            if style == "english":
                if topic:
                    return (
                        f"We have safely paused your tender conversation around '{topic}' right here. "
                        "Please take all the time you need — whenever you feel ready, we will continue gently from here."
                    )
                return (
                    "We have safely paused your sensitive conversation right here. "
                    "Please rest without any rush — whenever you feel comfortable, we will continue gently from here."
                )
            if topic:
                return (
                    f"Humne '{topic}' se judi aapki sanvedansheel baat ko yahin surakshit vishram diya hai. "
                    "Aap bilkul apni raftar se samay lijiye — jab aap sahaj mehsoos karein, hum yahin se shanti se aage badhenge."
                )
            return (
                "Humne aapki is sanvedansheel baat-cheet ko yahin surakshit save kar liya hai. "
                "Aap bina kisi jaldi ke vishram kijiye — jab aap sahaj hon, hum yahin se shanti se aage badhenge."
            )

        if style == "hindi":
            if topic and has_draft:
                return (
                    f"आपकी बातचीत '{topic}' के पास सुरक्षित सहेज ली गई है और आपका अधूरा संदेश भी संजोया गया है। "
                    "जब आप लौटेंगे, हम यहीं से आपकी कहानी आगे बढ़ाएंगे।"
                )
            if topic:
                return (
                    f"आपकी कहानी '{topic}' के पास सुरक्षित सहेज ली गई है। "
                    "जब आप तैयार हों, हम यहीं से आगे बढ़ेंगे।"
                )
            return (
                "आपकी बातचीत सुरक्षित सहेज ली गई है। "
                "जब आप तैयार हों, हम यहीं से आपकी कहानी आगे बढ़ाएंगे।"
            )
        if style == "english":
            if topic and has_draft:
                return (
                    f"Your conversation around '{topic}' has been saved safely along with your unfinished draft. "
                    "Whenever you return, we will continue your story right from here."
                )
            if topic:
                return (
                    f"Your story around '{topic}' has been saved safely. "
                    "Whenever you are ready, we will continue from here."
                )
            return (
                "Your conversation has been saved safely. "
                "Whenever you are ready, we will continue your story from here."
            )

        if topic and has_draft:
            return (
                f"Aapki baat-cheet '{topic}' ke paas surakshit save ho gayi hai aur aapka adhoora sandesh bhi surakshit hai. "
                "Jab aap lautenge, hum yahin se aapki kahani aage badhayenge."
            )
        if topic:
            return (
                f"Aapki kahani '{topic}' ke paas surakshit save ho gayi hai. "
                "Jab aap taiyar hon, hum yahin se aage badhenge."
            )
        return (
            "Aapki baat-cheet surakshit save ho gayi hai. "
            "Jab aap taiyar hon, hum yahin se aapki kahani aage badhayenge."
        )

    @staticmethod
    def _compose_resume_recap(
        *,
        use_hindi: bool = False,
        lang_style: Literal["hindi", "hinglish", "english"] | None = None,
        paused_affect: AffectTag,
        topic: str | None,
        last_user_snippet: str | None,
        last_question: str | None,
        draft_user_text: str | None,
    ) -> str:
        style = lang_style or ("hindi" if use_hindi else "hinglish")
        if paused_affect == "grief_loss":
            if style == "hindi":
                if topic:
                    return (
                        f"वापस जुड़ने के लिए धन्यवाद — हम बिल्कुल आपकी गति से चलेंगे। पिछली बार हम '{topic}' के बारे में बात कर रहे थे। "
                        "जब आप सहज हों, क्या आप इसी से जुड़ी कोई शांत और स्नेह भरी बात साझा करना चाहेंगे, या हम किसी हल्के विषय पर चलें?"
                    )
                return (
                    "वापस जुड़ने के लिए धन्यवाद — आप बिल्कुल अपनी गति से चलिए। "
                    "जब आप सहज महसूस करें, हम किसी शांत या सुकून देने वाली याद से आगे बढ़ सकते हैं।"
                )
            if style == "english":
                if topic:
                    return (
                        f"Thank you for returning — we will move entirely at your own pace. Earlier, we were speaking about '{topic}'. "
                        "Whenever you feel comfortable, would you like to share a gentle memory connected to this, or turn to another topic?"
                    )
                return (
                    "Thank you for returning — please move at your own pace. "
                    "Whenever you feel comfortable, we can continue gently with a quiet, comforting memory."
                )
            if topic:
                return (
                    f"Wapas judne ke liye shukriya — hum bilkul aapki raftar se chalenge. Pichhli baar hum '{topic}' ke baare mein baat kar rahe the. "
                    "Jab aap sahaj hon, kya aap isse judi koi shant aur sukoon dene wali baat baantna chahenge, ya kisi alag vishay par chalein?"
                )
            return (
                "Wapas judne ke liye shukriya — aap bilkul apni raftar se chaliye. "
                "Jab aap sahaj mehsoos karein, hum kisi shant ya sukoon dene wali yaad se aage badh sakte hain."
            )

        punct = "." if style == "english" else "।"
        safe_u = (
            last_user_snippet.replace("!", punct).strip() if last_user_snippet else None
        )
        safe_q = last_question.replace("!", punct).strip() if last_question else None
        safe_d = draft_user_text.replace("!", punct).strip() if draft_user_text else None

        if style == "hindi":
            if topic and safe_u:
                base = (
                    f"वापसी पर आपका स्वागत है — पिछली बार आप '{topic}' के बारे में साझा कर रहे थे (\"{safe_u[:80]}\")। "
                    "आइए यहीं से अपनी कहानी आगे बढ़ाते हैं, आप आगे क्या जोड़ना चाहेंगे?"
                )
            elif topic and safe_q:
                base = f"वापसी पर आपका स्वागत है — हम '{topic}' के प्रसंग पर थे। {safe_q}"
            elif topic:
                base = (
                    f"वापसी पर आपका स्वागत है — आइए '{topic}' से जुड़ी अपनी कहानी को यहीं से आगे बढ़ाते हैं। "
                    "इस बारे में आप आगे क्या बताना चाहेंगे?"
                )
            elif safe_u:
                base = (
                    f"वापसी पर आपका स्वागत है — पिछली बार आपने साझा किया था: \"{safe_u[:80]}\"। "
                    "आइए यहीं से आगे बढ़ते हैं, उस समय की कौन-सी बात आप आगे जोड़ना चाहेंगे?"
                )
            else:
                base = (
                    "वापसी पर आपका स्वागत है — आइए अपनी बातचीत यहीं से आगे बढ़ाते हैं। "
                    "अभी आपके मन में कौन-सी याद आ रही है?"
                )
            if safe_d:
                base = f"{base} आपका अधूरा संदेश (\"{safe_d[:60]}\") भी तैयार है।"
            return base

        if style == "english":
            if topic and safe_u:
                base = (
                    f"Welcome back — last time you were sharing about '{topic}' (\"{safe_u[:80]}\"). "
                    "Let us continue your story from here; what would you like to add next?"
                )
            elif topic and safe_q:
                base = f"Welcome back — we were talking about '{topic}'. {safe_q}"
            elif topic:
                base = (
                    f"Welcome back — let us continue your story around '{topic}' right from here. "
                    "What memory from that time would you like to share next?"
                )
            elif safe_u:
                base = (
                    f"Welcome back — last time you shared: \"{safe_u[:80]}\". "
                    "Let us pick up gently from here; what else comes to mind from that moment?"
                )
            else:
                base = (
                    "Welcome back — let us continue our conversation from here. "
                    "Which memory is coming to mind right now?"
                )
            if safe_d:
                base = f"{base} Your unfinished draft (\"{safe_d[:60]}\") is also ready."
            return base

        if topic and safe_u:
            base = (
                f"Wapas aane par aapka swagat hai — pichhli baar aap '{topic}' ke baare mein bata rahe the (\"{safe_u[:80]}\"). "
                "Aaiye yahin se apni kahani aage badhate hain, aap is yaad mein aage kya jodna chahenge?"
            )
        elif topic and safe_q:
            base = f"Wapas aane par aapka swagat hai — hum '{topic}' ke baare mein baat kar rahe the. {safe_q}"
        elif topic:
            base = (
                f"Wapas aane par aapka swagat hai — aaiye '{topic}' se judi aapki kahani ko yahin se aage badhate hain. "
                "Iske baare mein aap aage kya batana chahenge?"
            )
        elif safe_u:
            base = (
                f"Wapas aane par aapka swagat hai — pichhli baar aapne bataya tha: \"{safe_u[:80]}\". "
                "Aaiye yahin se aage badhte hain, aap iske baare mein aage kya jodna chahenge?"
            )
        else:
            base = (
                "Wapas aane par aapka swagat hai — aaiye apni baat-cheet yahin se aage badhate hain. "
                "Abhi aapke mann mein kaun-si yaad aa rahi hai?"
            )
        if safe_d:
            base = f"{base} Aapka adhoora sandesh (\"{safe_d[:60]}\") bhi taiyar hai."
        return base

    @staticmethod
    def _build_resume_chips(
        *,
        active_threads: list[str],
        use_hindi: bool = False,
        lang_style: Literal["hindi", "hinglish", "english"] | None = None,
        paused_affect: AffectTag,
    ) -> list[str]:
        if active_threads:
            return active_threads[:3]
        style = lang_style or ("hindi" if use_hindi else "hinglish")
        if paused_affect == "grief_loss":
            if style == "hindi":
                return [
                    "कोई शांत या सुकून देने वाली याद",
                    "उनकी कोई कोमल आदत या सीख",
                ]
            if style == "english":
                return [
                    "A quiet, comforting memory",
                    "A gentle habit or lesson they shared",
                ]
            return [
                "Koi shant ya sukoon dene wali yaad",
                "Unki koi komal aadat ya seekh",
            ]
        if style == "hindi":
            return [
                "बचपन के घर की कोई याद",
                "परिवार या मित्रों का कोई किस्सा",
                "स्कूल या कॉलेज के दिन",
            ]
        if style == "english":
            return [
                "A memory from your childhood home",
                "A story about family or friends",
                "School or college days",
            ]
        return [
            "Bachpan ke ghar ki koi yaad",
            "Parivar ya doston ka koi kissa",
            "School ya college ke din",
        ]

    def pause_session(
        self, session_id: str, payload: SessionPauseRequest
    ) -> SessionPauseOut:
        with self.lock_registry.acquire(session_id):
            with closing(get_connection(self.config.db_path)) as conn:
                sess_row = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if sess_row is None or sess_row["profile_id"] != payload.profile_id:
                    raise BiographerAppError(
                        404,
                        "SESSION_NOT_FOUND",
                        f"Session '{session_id}' was not found.",
                    )
                if sess_row["status"] == "completed":
                    raise BiographerAppError(
                        409,
                        "SESSION_COMPLETED",
                        f"Session '{session_id}' is already completed.",
                    )
                session = self._row_to_session(sess_row)
                turn_rows = conn.execute(
                    """
                    SELECT *
                    FROM turns
                    WHERE session_id = ? AND profile_id = ?
                    ORDER BY turn_index ASC, id ASC
                    """,
                    (session_id, session.profile_id),
                ).fetchall()
                turns = [self._row_to_turn(r) for r in turn_rows]

            memories = self.memory.list_memories(session.profile_id)
            prev_snapshot = session.active_thread_snapshot
            draft_input = (
                payload.draft_user_text
                if "draft_user_text" in payload.model_fields_set
                else prev_snapshot.get("draft_user_text")
            )
            interrupted_input = (
                payload.interrupted_assistant_text
                if "interrupted_assistant_text" in payload.model_fields_set
                else prev_snapshot.get("interrupted_assistant_text")
            )
            reason_input = (
                payload.reason
                if "reason" in payload.model_fields_set
                else prev_snapshot.get("reason")
            )
            snapshot = self._build_thread_snapshot(
                turns=turns,
                memories=memories,
                draft_user_text=draft_input,
                interrupted_assistant_text=interrupted_input,
                reason=reason_input,
            )
            reply_lang = self._resolve_reply_language(session, turns)
            paused_affect: AffectTag = snapshot["paused_affect"]
            pause_summary = self._compose_pause_summary(
                lang_style=reply_lang,
                paused_affect=paused_affect,
                topic=snapshot["last_topic_label"],
                has_draft=bool(snapshot["draft_user_text"]),
            )
            now = _utc_now()

            with self.transcript_logs.profile_write_guard(payload.profile_id) as batch:
                with closing(get_connection(self.config.db_path)) as conn:
                    with begin_immediate(conn):
                        fresh_row = conn.execute(
                            "SELECT * FROM sessions WHERE id = ? AND profile_id = ?",
                            (session_id, payload.profile_id),
                        ).fetchone()
                        if fresh_row is None:
                            raise BiographerAppError(
                                404,
                                "SESSION_NOT_FOUND",
                                f"Session '{session_id}' was not found.",
                            )
                        if fresh_row["status"] == "completed":
                            raise BiographerAppError(
                                409,
                                "SESSION_COMPLETED",
                                f"Session '{session_id}' is already completed.",
                            )
                        paused_at = (
                            str(fresh_row["paused_at"])
                            if fresh_row["status"] == "paused" and fresh_row["paused_at"]
                            else now
                        )
                        conn.execute(
                            """
                            UPDATE sessions
                            SET status = 'paused',
                                paused_at = ?,
                                pause_summary = ?,
                                active_thread_snapshot_json = ?,
                                updated_at = ?
                            WHERE id = ? AND profile_id = ?
                            """,
                            (
                                paused_at,
                                pause_summary,
                                json.dumps(snapshot, ensure_ascii=False),
                                now,
                                session_id,
                                payload.profile_id,
                            ),
                        )
                        batch.stage_in_tx(
                            conn,
                            profile_id=payload.profile_id,
                            session_id=session_id,
                            speaker="system",
                            source="api",
                            event_type="session.pause",
                            is_final=True,
                            language=session.language_mode or "auto",
                            raw_text=pause_summary,
                            metadata={
                                "draft_user_text": snapshot.get("draft_user_text"),
                                "interrupted_assistant_text": snapshot.get(
                                    "interrupted_assistant_text"
                                ),
                                "reason": snapshot.get("reason"),
                                "paused_at": paused_at,
                                "paused_affect": paused_affect,
                            },
                            created_at=now,
                        )
                        updated_row = conn.execute(
                            "SELECT * FROM sessions WHERE id = ? AND profile_id = ?",
                            (session_id, payload.profile_id),
                        ).fetchone()
                        assert updated_row is not None
                        updated_session = self._row_to_session(updated_row)
                batch.flush_after_commit()

            return SessionPauseOut(
                session=updated_session,
                pause_summary=pause_summary,
                thread_snapshot=snapshot,
                paused_at=paused_at,
            )

    def resume_session(
        self, session_id: str, payload: SessionResumeRequest
    ) -> SessionResumeOut:
        with self.lock_registry.acquire(session_id):
            with closing(get_connection(self.config.db_path)) as conn:
                sess_row = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if sess_row is None or sess_row["profile_id"] != payload.profile_id:
                    raise BiographerAppError(
                        404,
                        "SESSION_NOT_FOUND",
                        f"Session '{session_id}' was not found.",
                    )
                if sess_row["status"] == "completed":
                    raise BiographerAppError(
                        409,
                        "SESSION_COMPLETED",
                        f"Session '{session_id}' is already completed.",
                    )
                session = self._row_to_session(sess_row)
                turn_rows = conn.execute(
                    """
                    SELECT *
                    FROM turns
                    WHERE session_id = ? AND profile_id = ?
                    ORDER BY turn_index ASC, id ASC
                    """,
                    (session_id, session.profile_id),
                ).fetchall()
                turns = [self._row_to_turn(r) for r in turn_rows]

            memories = self.memory.list_memories(session.profile_id)
            blocked_keys, blocked_exact, blocked_tokens = (
                self._build_blocked_memory_filter(memories)
            )
            prev_snapshot = session.active_thread_snapshot
            snapshot = self._build_thread_snapshot(
                turns=turns,
                memories=memories,
                draft_user_text=prev_snapshot.get("draft_user_text"),
                interrupted_assistant_text=prev_snapshot.get("interrupted_assistant_text"),
                reason=prev_snapshot.get("reason"),
            )

            safe_selected_thread: str | None = None
            if payload.selected_thread:
                cand_selected = self.language.normalize_nfc(
                    payload.selected_thread
                ).strip()
                if cand_selected and not self._text_mentions_blocked(
                    cand_selected, blocked_keys, blocked_exact, blocked_tokens
                ):
                    safe_selected_thread = cand_selected

            reply_lang = self._resolve_reply_language(session, turns)
            paused_affect: AffectTag = snapshot["paused_affect"]
            active_threads: list[str] = list(snapshot["active_threads"])
            chosen_topic = (
                safe_selected_thread
                or snapshot["last_topic_label"]
                or (active_threads[0] if active_threads else None)
            )
            resume_prompt = self._compose_resume_recap(
                lang_style=reply_lang,
                paused_affect=paused_affect,
                topic=chosen_topic,
                last_user_snippet=snapshot["last_user_snippet"],
                last_question=snapshot["last_biographer_question"],
                draft_user_text=snapshot["draft_user_text"],
            )
            resume_chips = self._build_resume_chips(
                active_threads=active_threads,
                lang_style=reply_lang,
                paused_affect=paused_affect,
            )

            requested_lang: LanguageMode = session.language_mode or "hinglish"
            recap_script = self.language.resolve_adaptive_language(
                resume_prompt, requested_lang
            )
            recap_affect: AffectTag = paused_affect
            tts_hints = self.language.build_tts_hints(
                resume_prompt, recap_script, recap_affect
            )

            now = _utc_now()
            was_paused = False
            resume_turn: TurnOut | None = None
            resume_turn_id = str(uuid.uuid4())

            with self.transcript_logs.profile_write_guard(payload.profile_id) as batch:
                with closing(get_connection(self.config.db_path)) as conn:
                    with begin_immediate(conn):
                        cur = conn.execute(
                            """
                            UPDATE sessions
                            SET status = 'active', updated_at = ?
                            WHERE id = ? AND profile_id = ? AND status = 'paused'
                            """,
                            (now, session_id, payload.profile_id),
                        )
                        if cur.rowcount == 1:
                            was_paused = True
                            max_row = conn.execute(
                                "SELECT COALESCE(MAX(turn_index), -1) AS max_idx FROM turns WHERE session_id = ?",
                                (session_id,),
                            ).fetchone()
                            next_idx = (
                                int(max_row["max_idx"]) + 1 if max_row is not None else 0
                            )
                            conn.execute(
                                """
                                INSERT INTO turns (
                                    id, session_id, profile_id, turn_index, role, text,
                                    script_mode, affect_tag, audio_id, transcript_status,
                                    engine_used, provider, model, tts_hints_json, created_at
                                ) VALUES (?, ?, ?, ?, 'assistant', ?, ?, ?, NULL, 'none', 'local', 'local', ?, ?, ?)
                                """,
                                (
                                    resume_turn_id,
                                    session_id,
                                    session.profile_id,
                                    next_idx,
                                    resume_prompt,
                                    recap_script,
                                    recap_affect,
                                    DEFAULT_PROVIDER_MODELS["local"],
                                    json.dumps(tts_hints),
                                    now,
                                ),
                            )
                            t_row = conn.execute(
                                "SELECT * FROM turns WHERE id = ?",
                                (resume_turn_id,),
                            ).fetchone()
                            assert t_row is not None
                            resume_turn = self._row_to_turn(t_row)

                            batch.stage_in_tx(
                                conn,
                                profile_id=payload.profile_id,
                                session_id=session_id,
                                speaker="system",
                                source="local",
                                event_type="session.resume",
                                is_final=True,
                                language=requested_lang,
                                raw_text=resume_prompt,
                                turn_id=resume_turn.id,
                                metadata={
                                    "was_paused": True,
                                    "selected_thread": safe_selected_thread,
                                    "paused_affect": paused_affect,
                                    "resume_turn_id": resume_turn.id,
                                },
                                created_at=now,
                            )

                        updated_row = conn.execute(
                            "SELECT * FROM sessions WHERE id = ? AND profile_id = ?",
                            (session_id, payload.profile_id),
                        ).fetchone()
                        assert updated_row is not None
                        updated_session = self._row_to_session(updated_row)
                if was_paused:
                    batch.flush_after_commit()

            return SessionResumeOut(
                session=updated_session,
                resume_prompt=resume_prompt,
                resume_chips=resume_chips,
                thread_snapshot=snapshot,
                resume_turn=resume_turn,
                was_paused=was_paused,
            )

    def commit_live_turn(
        self,
        session_id: str,
        *,
        profile_id: str,
        user_text: str = "",
        audio_id: str | None = None,
        transcript_status: TranscriptStatus = "none",
        assistant_text: str = "",
        assistant_interrupted: bool = False,
        language_mode: LanguageMode | None = None,
        provider: ProviderName = "local",
        model: str | None = None,
    ) -> TurnPairOut:
        with self.lock_registry.acquire(session_id):
            with closing(get_connection(self.config.db_path)) as conn:
                sess_row = conn.execute(
                    "SELECT * FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if sess_row is None or sess_row["profile_id"] != profile_id:
                    raise BiographerAppError(
                        404,
                        "SESSION_NOT_FOUND",
                        f"Session '{session_id}' was not found.",
                    )
                session = self._row_to_session(sess_row)
                if session.status != "active":
                    raise self._session_not_active_error(session.status, session_id)

            clean_audio_id = (
                audio_id.strip() if audio_id and audio_id.strip() else None
            )
            if clean_audio_id is not None:
                audio_meta = self.audio.get_asset_meta(clean_audio_id)
                if audio_meta.profile_id != profile_id:
                    raise BiographerAppError(
                        404,
                        "AUDIO_NOT_FOUND",
                        f"Audio asset '{clean_audio_id}' was not found.",
                    )

            clean_assistant_text = (
                self.language.normalize_nfc(assistant_text).strip()
                if assistant_text
                else ""
            )
            if not clean_assistant_text:
                raise BiographerAppError(
                    422,
                    "EMPTY_ASSISTANT_TURN",
                    "Assistant response text must not be empty.",
                )

            clean_user_text = (
                self.language.normalize_nfc(user_text).strip() if user_text else ""
            )

            profile = self.store.get_profile(profile_id)
            requested_lang: LanguageMode = (
                language_mode
                or session.language_mode
                or profile.preferred_language
                or "hinglish"
            )

            if not clean_user_text:
                effective_transcript_status: TranscriptStatus = "none"
                user_script_mode = self.language.detect_script_mode("", requested_lang)
                user_affect: AffectTag = "neutral_detail"
            else:
                effective_transcript_status = transcript_status
                user_script_mode = self.language.resolve_adaptive_language(
                    clean_user_text, requested_lang
                )
                user_affect = self.language.classify_affect(clean_user_text)

            assistant_script_mode = self.language.resolve_adaptive_language(
                clean_assistant_text, requested_lang
            )
            assistant_affect: AffectTag = (
                user_affect if clean_user_text else "neutral_detail"
            )

            user_tts = self.language.build_tts_hints(
                clean_user_text, user_script_mode, user_affect
            )
            assistant_tts = self.language.build_tts_hints(
                clean_assistant_text, assistant_script_mode, assistant_affect
            )
            if assistant_interrupted:
                assistant_tts["interrupted"] = True

            engine_used = "local" if provider == "local" else "live_llm"
            resolved_model: str | None = (
                model.strip()
                if model and model.strip()
                else DEFAULT_LIVE_MODELS.get(provider)
                or DEFAULT_PROVIDER_MODELS.get(provider)
            )

            user_turn_out, assistant_turn_out, user_log = (
                self._insert_turn_pair_and_logs_locked(
                    session_id=session_id,
                    profile_id=profile_id,
                    user_text=clean_user_text,
                    user_script_mode=user_script_mode,
                    user_affect=user_affect,
                    audio_id=clean_audio_id,
                    transcript_status=effective_transcript_status,
                    user_tts=user_tts,
                    assistant_text=clean_assistant_text,
                    assistant_script_mode=assistant_script_mode,
                    assistant_affect=assistant_affect,
                    assistant_tts=assistant_tts,
                    engine_used=engine_used,
                    provider=provider,
                    model=resolved_model,
                    requested_language=requested_lang,
                    assistant_interrupted=bool(assistant_interrupted),
                    channel="live_ws",
                )
            )

            extracted_memories: list[MemoryItemOut] = []
            if clean_user_text:
                extracted_memories = self._extract_memories_with_provenance(
                    profile_id=profile_id,
                    session_id=session_id,
                    text=clean_user_text,
                    affect_tag=user_affect,
                    turn_id=user_turn_out.id,
                    transcript_log_id=user_log.id,
                    audio_id=clean_audio_id,
                    source_quote=clean_user_text[:280],
                    source_timestamp=user_log.created_at,
                    source_timestamp_ms=user_log.timestamp_ms,
                )

            updated_memories = self.memory.list_memories(profile_id)
            suggestions = self._build_adaptive_suggestions(
                memories=updated_memories,
                language_mode=requested_lang,
                latest_affect=user_affect,
            )
            return TurnPairOut(
                session_id=session_id,
                user_turn=user_turn_out,
                assistant_turn=assistant_turn_out,
                extracted_memories=extracted_memories,
                adaptive_suggestions=suggestions,
                session_goal=session.session_goal,
            )
