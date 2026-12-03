"""Timeline + Thematic Book compiler, FTS5 search, highlights & revisions (M6-book)."""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
import unicodedata
import uuid
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Literal

from app.config import AppConfig, is_masked_hint, redact_secrets, resolve_env_key
from app.db.schema import begin_immediate, get_connection
from app.schemas.api import (
    AnnotationCreate,
    AnnotationOut,
    AnnotationUpdate,
    BiographerAppError,
    BookCompileOut,
    BookCompileRequest,
    BookExportOut,
    ChapterDetailOut,
    ChapterExpandRequest,
    ChapterProvenanceOut,
    ChapterRestoreRequest,
    ChapterRevisionOut,
    ChapterSummaryOut,
    LifeEra,
    MemoryItemOut,
    ProviderName,
    RevisionDiffOut,
    SearchHitOut,
    SearchOut,
    StoryEntryOut,
    TimelineOut,
    TranscriptLogOut,
)
from app.services.interfaces import (
    LanguageServiceProtocol,
    LLMProviderClientProtocol,
    MemoryServiceProtocol,
    StoreProtocol,
    TranscriptLogServiceProtocol,
    TranscriptWriteBatchProtocol,
)
from app.services.transcript_logs import TranscriptLogService

_VALID_ERAS: tuple[LifeEra, ...] = (
    "bachpan",
    "youth",
    "career",
    "family",
    "milestones",
    "reflections",
)
_ERA_RANK: dict[str, int] = {era: idx for idx, era in enumerate(_VALID_ERAS)}

_CHAPTER_TEMPLATES: dict[LifeEra, dict[str, str]] = {
    "bachpan": {
        "slug": "bachpan-roots",
        "title_hinglish": "Bachpan & Early Roots",
        "title_hindi": "बचपन और शुरुआती यादें",
        "title_english": "Childhood & Early Roots",
        "intro_hinglish": "Shuruati dinon ki woh yaadein, jahan ghar, aangan aur apno ke sneh ne zindagi ki pehli neenv rakhi.",
        "intro_hindi": "शुरुआती दिनों की वे यादें, जहाँ घर, आँगन और अपनों के स्नेह ने जीवन की पहली नींव रखी।",
        "intro_english": "Memories of those earliest days, when home, courtyard, and the affection of loved ones laid the first foundation of life.",
    },
    "youth": {
        "slug": "youth-formative-years",
        "title_hinglish": "Youth & Formative Years",
        "title_hindi": "जवानी और पढ़ाई के दिन",
        "title_english": "Youth & Formative Years",
        "intro_hinglish": "Seekhne, dosti aur naye sapnon ke woh saal, jab duniya ko apne nazariye se dekhna shuru hua.",
        "intro_hindi": "सीखने, दोस्ती और नए सपनों के वे साल, जब दुनिया को अपने नज़रिए से देखना शुरू हुआ।",
        "intro_english": "Years of learning, friendship, and quiet dreams, when the wider world first began to unfold through your own eyes.",
    },
    "career": {
        "slug": "career-craft-struggle",
        "title_hinglish": "Career, Craft & Struggle",
        "title_hindi": "करियर, मेहनत और संघर्ष",
        "title_english": "Career, Craft & Struggle",
        "intro_hinglish": "Kaam, zimmedari aur sangharsh ke woh daur, jinhone himmat aur pehchan dono ko ghadha.",
        "intro_hindi": "काम, ज़िम्मेदारी और संघर्ष के वे दौर, जिन्होंने हिम्मत और पहचान दोनों को गढ़ा।",
        "intro_english": "Chapters of work, responsibility, and perseverance that tested your resolve and shaped your life's calling.",
    },
    "family": {
        "slug": "family-home-bonds",
        "title_hinglish": "Family, Home & Bonds",
        "title_hindi": "परिवार और अपने लोग",
        "title_english": "Family, Home & Bonds",
        "intro_hinglish": "Rishton, parivar aur saath nibhane ke woh kisse, jo har mod par sahara bane rahe.",
        "intro_hindi": "रिश्तों, परिवार और साथ निभाने के वे किस्से, जो हर मोड़ पर सहारा बने रहे।",
        "intro_english": "Stories of kinship, family, and steadfast companionship that offered warmth and shelter at every turn.",
    },
    "milestones": {
        "slug": "milestones-turning-points",
        "title_hinglish": "Milestones & Turning Points",
        "title_hindi": "जीवन के ख़ास पड़ाव",
        "title_english": "Milestones & Turning Points",
        "intro_hinglish": "Zindagi ke woh ahem padaav aur kamyabiyan, jahan mehnat ne ek nayi disha dikhayi.",
        "intro_hindi": "ज़िंदगी के वे अहम पड़ाव और कामयाबियाँ, जहाँ मेहनत ने एक नई दिशा दिखाई।",
        "intro_english": "Defining turning points and hard-won accomplishments where steady effort opened a bright new path.",
    },
    "reflections": {
        "slug": "reflections-wisdom",
        "title_hinglish": "Reflections & Life Wisdom",
        "title_hindi": "ज़िंदगी के अनुभव और सीख",
        "title_english": "Reflections & Life Wisdom",
        "intro_hinglish": "Waqt ke saath samjhi gayi baatein, gehre ehsaas aur dil ke kareeb rahi seekh.",
        "intro_hindi": "वक़्त के साथ समझी गई बातें, गहरे एहसास और दिल के करीब रही सीख।",
        "intro_english": "Reflections gathered gently over time — quiet truths, deep feelings, and wisdom kept close to the heart.",
    },
}

_TOKEN_SCAN_RE = re.compile(
    r"[\u0900-\u0963\u0966-\u096F\u0971-\u097F]+|[A-Za-z0-9]+"
)
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_YEAR_RE = re.compile(r"\b(18\d{2}|19\d{2}|20[0-2]\d)\b")

_ERA_TRIGGER_MAP: dict[str, LifeEra] = {
    "bachpan": "bachpan",
    "childhood": "bachpan",
    "school": "bachpan",
    "skool": "bachpan",
    "nani": "bachpan",
    "nana": "bachpan",
    "dadi": "bachpan",
    "dada": "bachpan",
    "aangan": "bachpan",
    "angan": "bachpan",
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
    "mehnat": "career",
    "sangharsh": "career",
    "struggle": "career",
    "shadi": "family",
    "shaadi": "family",
    "vivah": "family",
    "wedding": "family",
    "parivar": "family",
    "parivaar": "family",
    "family": "family",
    "maa": "family",
    "ma": "family",
    "papa": "family",
    "pitaji": "family",
    "mataji": "family",
    "beti": "family",
    "beta": "family",
    "safalta": "milestones",
    "award": "milestones",
    "medal": "milestones",
    "graduation": "milestones",
    "degree": "milestones",
    "promotion": "milestones",
    "garv": "milestones",
    "proud": "milestones",
    "achievement": "milestones",
    "zindagi": "reflections",
    "jindagi": "reflections",
    "safar": "reflections",
    "umeed": "reflections",
}

_PERSON_TRIGGERS: frozenset[str] = frozenset(
    {
        "nani",
        "nana",
        "dadi",
        "dada",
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
        "gaon",
        "gaav",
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

_TOPIC_TRIGGERS: frozenset[str] = frozenset(
    {
        "bachpan",
        "jawani",
        "jawaani",
        "naukri",
        "mehnat",
        "sangharsh",
        "struggle",
        "safalta",
        "garv",
        "pyar",
        "pyaar",
        "yaad",
        "yaadein",
        "tyohar",
        "diwali",
        "holi",
        "eid",
        "chhutti",
        "chutti",
        "aam",
        "chai",
        "mithai",
        "kheer",
        "khushbu",
        "khushboo",
        "barish",
        "baarish",
        "garmi",
        "garmiyon",
        "sardi",
        "kahani",
        "kahaniyan",
        "dosti",
        "shiksha",
        "padhai",
        "shadi",
        "shaadi",
        "parivar",
        "family",
    }
)

_PROPER_STOPWORDS: frozenset[str] = frozenset(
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
        "garmi",
        "ghar",
        "hindi",
        "hinglish",
        "india",
        "is",
        "jab",
        "kal",
        "kuch",
        "main",
        "mein",
        "mera",
        "mere",
        "meri",
        "mujhe",
        "namaste",
        "naukri",
        "par",
        "parivar",
        "phir",
        "school",
        "tab",
        "unka",
        "unke",
        "unki",
        "yah",
        "yahan",
        "आज",
        "आप",
        "और",
        "कुछ",
        "घर",
        "जब",
        "तब",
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
        "हाँ",
        "हम",
    }
)

_LATIN_PERSON_AFTER_RE = re.compile(
    r"\b([A-Z][a-z]{2,20})\s+(?:ji|uncle|aunty|auntie|sir|madam|bhai|bhaiya|didi|chacha|mama|baba)\b"
)
_DEVA_PERSON_AFTER_RE = re.compile(
    r"([\u0900-\u097F]{2,20})\s+(?:जी|अंकल|आंटी|भाई|भैया|दीदी|चाचा|मामा|बाबा)"
)
_LATIN_PLACE_RE = re.compile(
    r"\b([A-Z][a-z]{2,24})\s+(?:mein|me|se|city|town|village)\b|\b(?:in|from|at)\s+([A-Z][a-z]{2,24})\b"
)
_DEVA_PLACE_RE = re.compile(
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


def _find_all_occurrences(haystack: str, needle: str) -> list[int]:
    if not needle:
        return []
    positions: list[int] = []
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        positions.append(idx)
        start = idx + 1
    return positions


def _strip_markdown_syntax(text: str) -> str:
    """Ensure rendered chapter prose stays NFC plain paragraphs without Markdown markup."""
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        heading_match = re.match(r"^#{1,6}\s+(.*)$", line)
        if heading_match:
            line = heading_match.group(1).strip()
        if line.startswith("> "):
            line = line[2:].strip()
        line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        line = re.sub(r"__(.+?)__", r"\1", line)
        cleaned_lines.append(line)
    # Collapse excess blank lines to clean \n\n paragraph separators
    paragraphs: list[str] = []
    buf: list[str] = []
    for line in cleaned_lines:
        if not line:
            if buf:
                paragraphs.append(" ".join(buf))
                buf = []
        else:
            buf.append(line)
    if buf:
        paragraphs.append(" ".join(buf))
    return "\n\n".join(paragraphs)


def _ensure_sentence_end(text: str, use_hindi: bool) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    if stripped[-1] in ".!?।…":
        return stripped
    return stripped + ("।" if use_hindi else ".")


def _redact_json_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, list):
        return [_redact_json_strings(item) for item in obj]
    if isinstance(obj, dict):
        return {
            (redact_secrets(k) if isinstance(k, str) else k): _redact_json_strings(v)
            for k, v in obj.items()
        }
    return obj


_TEMPLATE_INTRO_NFC_SET: frozenset[str] = frozenset(
    unicodedata.normalize("NFC", val).strip()
    for tmpl in _CHAPTER_TEMPLATES.values()
    for key, val in tmpl.items()
    if key.startswith("intro_")
)


class BookService:
    """Compiles interview turns into hybrid timeline entries and versioned book chapters."""

    def __init__(
        self,
        config: AppConfig,
        store: StoreProtocol,
        language: LanguageServiceProtocol,
        llm_client: LLMProviderClientProtocol,
        memory: MemoryServiceProtocol,
        transcript_logs: TranscriptLogServiceProtocol | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.language = language
        self.llm_client = llm_client
        self.memory = memory
        self.transcript_logs: TranscriptLogServiceProtocol = (
            transcript_logs
            if transcript_logs is not None
            else TranscriptLogService(config=self.config, language=self.language)
        )

    def _split_paragraphs_nfc(self, content: str) -> list[str]:
        nfc = self.language.normalize_nfc(content or "")
        return [p for p in nfc.split("\n\n") if p.strip()]

    def _is_template_intro(self, paragraph: str) -> bool:
        return self.language.normalize_nfc(paragraph).strip() in _TEMPLATE_INTRO_NFC_SET

    @staticmethod
    def _lookup_turn_transcript_log(
        conn: sqlite3.Connection, profile_id: str, turn_id: str | None
    ) -> tuple[str | None, str | None, int | None]:
        if not turn_id:
            return None, None, None
        row = conn.execute(
            """
            SELECT id, created_at, timestamp_ms
            FROM transcript_logs
            WHERE profile_id = ? AND turn_id = ?
            ORDER BY CASE event_type
                WHEN 'turn.user' THEN 0
                WHEN 'turn.user_transcribed' THEN 1
                ELSE 2
            END ASC,
            seq DESC
            LIMIT 1
            """,
            (profile_id, turn_id),
        ).fetchone()
        if row is None:
            return None, None, None
        return row["id"], row["created_at"], int(row["timestamp_ms"])

    def _resolve_story_entry_source(
        self,
        conn: sqlite3.Connection,
        profile_id: str,
        entry: StoryEntryOut,
    ) -> dict[str, Any]:
        session_id: str | None = None
        turn_id: str | None = entry.source_turn_id
        audio_id: str | None = entry.source_audio_id
        source_quote = self.language.normalize_nfc(entry.narrative_text)[:280]
        source_timestamp: str | None = entry.created_at
        source_timestamp_ms: int | None = None
        transcript_log_id: str | None = None

        if turn_id:
            t_row = conn.execute(
                """
                SELECT id, session_id, audio_id, text, created_at
                FROM turns
                WHERE id = ? AND profile_id = ?
                """,
                (turn_id, profile_id),
            ).fetchone()
            if t_row is not None:
                session_id = t_row["session_id"]
                audio_id = audio_id or t_row["audio_id"]
                if t_row["text"]:
                    source_quote = self.language.normalize_nfc(t_row["text"])[:280]
                source_timestamp = t_row["created_at"] or source_timestamp
            tl_id, tl_ts, tl_ts_ms = self._lookup_turn_transcript_log(
                conn, profile_id, turn_id
            )
            transcript_log_id = tl_id
            if tl_ts:
                source_timestamp = tl_ts
            if tl_ts_ms is not None:
                source_timestamp_ms = tl_ts_ms

        return {
            "session_id": session_id,
            "turn_id": turn_id,
            "transcript_log_id": transcript_log_id,
            "audio_id": audio_id,
            "source_quote": source_quote,
            "source_timestamp": source_timestamp,
            "source_timestamp_ms": source_timestamp_ms,
        }

    def _paragraph_similarity(self, a: str, b: str) -> float:
        a_norm = self.language.normalize_nfc(a).strip().casefold()
        b_norm = self.language.normalize_nfc(b).strip().casefold()
        if not a_norm or not b_norm:
            return 0.0
        if a_norm == b_norm:
            return 1.0
        seq_ratio = difflib.SequenceMatcher(None, a_norm, b_norm).ratio()
        a_toks = {t for t in _TOKEN_SCAN_RE.findall(a_norm) if t}
        b_toks = {t for t in _TOKEN_SCAN_RE.findall(b_norm) if t}
        if a_toks and b_toks:
            jaccard = len(a_toks & b_toks) / len(a_toks | b_toks)
        else:
            jaccard = 0.0
        return 0.55 * seq_ratio + 0.45 * jaccard

    def _align_paragraphs(
        self, base_paras: list[str], new_paras: list[str]
    ) -> dict[int, int]:
        """Map new paragraph index -> base paragraph index via SequenceMatcher + token overlap."""
        if not base_paras or not new_paras:
            return {}
        alignment: dict[int, int] = {}
        matched_base: set[int] = set()
        replace_hunks: list[tuple[int, int, int, int]] = []

        sm = difflib.SequenceMatcher(None, base_paras, new_paras, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                for offset in range(i2 - i1):
                    b_idx = i1 + offset
                    n_idx = j1 + offset
                    alignment[n_idx] = b_idx
                    matched_base.add(b_idx)
            elif tag == "replace":
                replace_hunks.append((i1, i2, j1, j2))

        for i1, i2, j1, j2 in replace_hunks:
            candidates: list[tuple[float, int, int, int]] = []
            for b_idx in range(i1, i2):
                if b_idx in matched_base:
                    continue
                for n_idx in range(j1, j2):
                    if n_idx in alignment:
                        continue
                    score = self._paragraph_similarity(base_paras[b_idx], new_paras[n_idx])
                    if score >= 0.35:
                        rel_dist = abs((b_idx - i1) - (n_idx - j1))
                        candidates.append((score, -rel_dist, b_idx, n_idx))
            candidates.sort(reverse=True)
            for _score, _neg_dist, b_idx, n_idx in candidates:
                if b_idx in matched_base or n_idx in alignment:
                    continue
                alignment[n_idx] = b_idx
                matched_base.add(b_idx)

        rem_base = [b_idx for b_idx in range(len(base_paras)) if b_idx not in matched_base]
        rem_new = [n_idx for n_idx in range(len(new_paras)) if n_idx not in alignment]
        if rem_base and rem_new:
            move_candidates: list[tuple[float, int, int, int]] = []
            for b_idx in rem_base:
                for n_idx in rem_new:
                    score = self._paragraph_similarity(base_paras[b_idx], new_paras[n_idx])
                    if score >= 0.55:
                        move_candidates.append((score, -abs(b_idx - n_idx), b_idx, n_idx))
            move_candidates.sort(reverse=True)
            for _score, _neg_dist, b_idx, n_idx in move_candidates:
                if b_idx in matched_base or n_idx in alignment:
                    continue
                alignment[n_idx] = b_idx
                matched_base.add(b_idx)

        return alignment

    def _synthesize_legacy_para_sources(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str,
        chapter_id: str,
        paras: list[str],
    ) -> dict[int, list[dict[str, Any]]]:
        """Fallback alignment to story_entries when a base revision predates provenance_links."""
        if not paras:
            return {}
        entry_rows = conn.execute(
            """
            SELECT *
            FROM story_entries
            WHERE profile_id = ? AND chapter_id = ?
            ORDER BY COALESCE(year_start, 9999) ASC, created_at ASC, id ASC
            """,
            (profile_id, chapter_id),
        ).fetchall()
        if not entry_rows:
            return {}
        entries = [self._row_to_story_entry(r) for r in entry_rows]
        if any(_DEVANAGARI_RE.search(p) for p in paras):
            lang_style: Literal["hindi", "hinglish", "english"] = "hindi"
        elif any(
            self.language.resolve_adaptive_language(p, requested="hinglish") == "english"
            for p in paras
        ):
            lang_style = "english"
        else:
            lang_style = "hinglish"
        entry_paras = [
            _strip_markdown_syntax(
                self._format_entry_paragraph(e, use_hindi=(lang_style == "hindi"), lang_style=lang_style)
            )
            for e in entries
        ]
        # Alignment returns new_idx(paras) -> base_idx(entry_paras)
        matched = self._align_paragraphs(entry_paras, paras)
        out: dict[int, list[dict[str, Any]]] = {}
        for p_idx, e_idx in matched.items():
            if self._is_template_intro(paras[p_idx]):
                continue
            src = self._resolve_story_entry_source(conn, profile_id, entries[e_idx])
            out[p_idx] = [
                {
                    "session_id": src["session_id"],
                    "turn_id": src["turn_id"],
                    "annotation_id": None,
                    "transcript_log_id": src["transcript_log_id"],
                    "audio_id": src["audio_id"],
                    "source_kind": "turn" if src["turn_id"] else "story_entry",
                    "source_quote": src["source_quote"],
                    "source_timestamp": src["source_timestamp"],
                    "source_timestamp_ms": src["source_timestamp_ms"],
                    "confidence": 1.0,
                }
            ]
        return out

    def _stage_compiled_chapter_provenance_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        batch: TranscriptWriteBatchProtocol,
        profile_id: str,
        chapter_id: str,
        rev_id: str,
        content: str,
        entries: list[StoryEntryOut],
        entry_sources: dict[str, dict[str, Any]],
        use_hindi: bool = False,
        lang_style: Literal["hindi", "hinglish", "english"] | None = None,
        now: str,
        skip_intro: bool = True,
        base_para_offset: int = 0,
    ) -> None:
        paras = self._split_paragraphs_nfc(content)
        if not paras:
            return
        start_idx = 0
        if skip_intro and base_para_offset == 0 and self._is_template_intro(paras[0]):
            start_idx = 1

        style: Literal["hindi", "hinglish", "english"] = lang_style or (
            "hindi" if use_hindi else "hinglish"
        )
        # Build exact paragraph sequence for each entry
        entry_para_pairs: list[tuple[str, StoryEntryOut]] = []
        for entry in entries:
            formatted = _strip_markdown_syntax(
                self._format_entry_paragraph(
                    entry, use_hindi=(style == "hindi"), lang_style=style
                )
            )
            sub_paras = self._split_paragraphs_nfc(formatted)
            if not sub_paras:
                continue
            for sp in sub_paras:
                entry_para_pairs.append((sp, entry))

        seen_rev_keys: set[tuple[Any, ...]] = set()
        for entry in entries:
            src = entry_sources.get(entry.id)
            if src is None:
                src = self._resolve_story_entry_source(conn, profile_id, entry)
                entry_sources[entry.id] = src
            rev_key = (
                src["session_id"],
                src["turn_id"],
                src["transcript_log_id"],
                src["audio_id"],
                "story_entry",
            )
            if rev_key not in seen_rev_keys:
                seen_rev_keys.add(rev_key)
                batch.stage_provenance_in_tx(
                    conn,
                    profile_id=profile_id,
                    target_type="chapter_revision",
                    target_id=rev_id,
                    source_kind="story_entry",
                    target_excerpt=entry.title[:160],
                    session_id=src["session_id"],
                    turn_id=src["turn_id"],
                    transcript_log_id=src["transcript_log_id"],
                    audio_id=src["audio_id"],
                    source_quote=src["source_quote"],
                    source_timestamp=src["source_timestamp"],
                    source_timestamp_ms=src["source_timestamp_ms"],
                    created_at=now,
                )

        target_indices = range(max(base_para_offset, start_idx), len(paras))
        pair_cursor = 0
        for p_idx in target_indices:
            p_text = paras[p_idx]
            matched_entry: StoryEntryOut | None = None
            if pair_cursor < len(entry_para_pairs) and entry_para_pairs[pair_cursor][0] == p_text:
                matched_entry = entry_para_pairs[pair_cursor][1]
                pair_cursor += 1
            else:
                best_score = -1.0
                best_pair_idx = -1
                for cand_idx, (cand_text, _cand_entry) in enumerate(entry_para_pairs):
                    sc = self._paragraph_similarity(cand_text, p_text)
                    if sc > best_score:
                        best_score = sc
                        best_pair_idx = cand_idx
                if best_pair_idx != -1 and best_score >= 0.35:
                    matched_entry = entry_para_pairs[best_pair_idx][1]
                    pair_cursor = max(pair_cursor, best_pair_idx + 1)

            if matched_entry is None:
                continue
            src = entry_sources.get(matched_entry.id)
            if src is None:
                src = self._resolve_story_entry_source(conn, profile_id, matched_entry)
                entry_sources[matched_entry.id] = src
            batch.stage_provenance_in_tx(
                conn,
                profile_id=profile_id,
                target_type="chapter_paragraph",
                target_id=rev_id,
                target_sub_index=p_idx,
                target_excerpt=p_text[:160],
                source_kind="turn" if src["turn_id"] else "story_entry",
                session_id=src["session_id"],
                turn_id=src["turn_id"],
                transcript_log_id=src["transcript_log_id"],
                audio_id=src["audio_id"],
                source_quote=src["source_quote"],
                source_timestamp=src["source_timestamp"],
                source_timestamp_ms=src["source_timestamp_ms"],
                created_at=now,
            )

    def _carry_forward_revision_provenance_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        batch: TranscriptWriteBatchProtocol,
        profile_id: str,
        chapter_id: str,
        from_revision_id: str,
        to_revision_id: str,
        from_content: str,
        to_content: str,
        now: str,
    ) -> None:
        base_links = conn.execute(
            """
            SELECT *
            FROM provenance_links
            WHERE profile_id = ?
              AND target_id = ?
              AND target_type IN ('chapter_revision', 'chapter_paragraph')
            ORDER BY COALESCE(target_sub_index, -1) ASC, created_at ASC, id ASC
            """,
            (profile_id, from_revision_id),
        ).fetchall()

        from_paras = self._split_paragraphs_nfc(from_content)
        to_paras = self._split_paragraphs_nfc(to_content)
        alignment = (
            {i: i for i in range(len(to_paras))}
            if from_content == to_content
            else self._align_paragraphs(from_paras, to_paras)
        )

        seen_rev: set[tuple[Any, ...]] = set()
        base_para_map: dict[int, list[dict[str, Any]]] = {}
        for row in base_links:
            if row["target_type"] == "chapter_revision":
                r_key = (
                    row["source_kind"],
                    row["session_id"],
                    row["turn_id"],
                    row["annotation_id"],
                    row["transcript_log_id"],
                    row["audio_id"],
                )
                if r_key in seen_rev:
                    continue
                seen_rev.add(r_key)
                batch.stage_provenance_in_tx(
                    conn,
                    profile_id=profile_id,
                    target_type="chapter_revision",
                    target_id=to_revision_id,
                    source_kind=row["source_kind"],
                    target_excerpt=row["target_excerpt"],
                    session_id=row["session_id"],
                    turn_id=row["turn_id"],
                    annotation_id=row["annotation_id"],
                    transcript_log_id=row["transcript_log_id"],
                    audio_id=row["audio_id"],
                    source_quote=row["source_quote"],
                    source_timestamp=row["source_timestamp"],
                    source_timestamp_ms=row["source_timestamp_ms"],
                    confidence=float(row["confidence"]),
                    created_at=now,
                )
            elif row["target_type"] == "chapter_paragraph" and row["target_sub_index"] is not None:
                sub_idx = int(row["target_sub_index"])
                base_para_map.setdefault(sub_idx, []).append(
                    {
                        "session_id": row["session_id"],
                        "turn_id": row["turn_id"],
                        "annotation_id": row["annotation_id"],
                        "transcript_log_id": row["transcript_log_id"],
                        "audio_id": row["audio_id"],
                        "source_kind": row["source_kind"],
                        "source_quote": row["source_quote"],
                        "source_timestamp": row["source_timestamp"],
                        "source_timestamp_ms": row["source_timestamp_ms"],
                        "confidence": float(row["confidence"]),
                    }
                )

        if not base_para_map and from_paras:
            base_para_map = self._synthesize_legacy_para_sources(
                conn,
                profile_id=profile_id,
                chapter_id=chapter_id,
                paras=from_paras,
            )

        for n_idx, n_para in enumerate(to_paras):
            b_idx = alignment.get(n_idx)
            if b_idx is None:
                continue
            seen_p: set[tuple[Any, ...]] = set()
            for src in base_para_map.get(b_idx, []):
                p_key = (
                    src["source_kind"],
                    src["session_id"],
                    src["turn_id"],
                    src["annotation_id"],
                    src["transcript_log_id"],
                    src["audio_id"],
                )
                if p_key in seen_p:
                    continue
                seen_p.add(p_key)
                batch.stage_provenance_in_tx(
                    conn,
                    profile_id=profile_id,
                    target_type="chapter_paragraph",
                    target_id=to_revision_id,
                    target_sub_index=n_idx,
                    target_excerpt=n_para[:160],
                    source_kind=src["source_kind"],
                    session_id=src["session_id"],
                    turn_id=src["turn_id"],
                    annotation_id=src["annotation_id"],
                    transcript_log_id=src["transcript_log_id"],
                    audio_id=src["audio_id"],
                    source_quote=src["source_quote"],
                    source_timestamp=src["source_timestamp"],
                    source_timestamp_ms=src["source_timestamp_ms"],
                    confidence=src["confidence"],
                    created_at=now,
                )

    def _persist_book_audio_transcribed_logs(
        self,
        *,
        profile_id: str,
        chapter_id: str,
        specs: list[dict[str, Any]],
        status: str,
        error_code: str | None = None,
    ) -> list[TranscriptLogOut]:
        if not specs:
            return []
        committed: list[TranscriptLogOut] = []
        now = _utc_now()
        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    for spec in specs:
                        meta = dict(spec.get("metadata") or {})
                        meta["status"] = status
                        if error_code:
                            meta["error_code"] = error_code
                        log_out = batch.stage_in_tx(
                            conn,
                            profile_id=profile_id,
                            speaker=spec.get("speaker", "user"),
                            source=spec.get("source", "local"),
                            event_type="book.audio_transcribed",
                            raw_text=spec.get("raw_text", ""),
                            session_id=None,
                            chapter_id=chapter_id,
                            is_final=True,
                            language=spec.get("language") or "auto",
                            audio_id=spec.get("audio_id"),
                            annotation_id=spec.get("annotation_id"),
                            metadata=meta,
                            created_at=now,
                        )
                        committed.append(log_out)
            batch.flush_after_commit()
        return committed

    @staticmethod
    def _ensure_profile_row(conn: sqlite3.Connection, profile_id: str) -> sqlite3.Row:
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
    def _row_to_story_entry(row: sqlite3.Row) -> StoryEntryOut:
        return StoryEntryOut(
            id=row["id"],
            profile_id=row["profile_id"],
            chapter_id=row["chapter_id"],
            source_turn_id=row["source_turn_id"],
            source_audio_id=row["source_audio_id"],
            era=row["era"],
            year_start=row["year_start"],
            year_end=row["year_end"],
            title=row["title"],
            narrative_text=row["narrative_text"],
            search_aliases=row["search_aliases"],
            topic_tags=_safe_json_list(row["topic_tags_json"]),
            people_tags=_safe_json_list(row["people_tags_json"]),
            place_tags=_safe_json_list(row["place_tags_json"]),
            reconciled_revision_id=row["reconciled_revision_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_annotation(row: sqlite3.Row) -> AnnotationOut:
        return AnnotationOut(
            id=row["id"],
            chapter_id=row["chapter_id"],
            chapter_revision_id=row["chapter_revision_id"],
            profile_id=row["profile_id"],
            start_offset=int(row["start_offset"]),
            end_offset=int(row["end_offset"]),
            selected_quote=row["selected_quote"],
            prefix_context=row["prefix_context"],
            suffix_context=row["suffix_context"],
            intent=row["intent"],
            note_text=row["note_text"],
            audio_id=row["audio_id"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_revision(row: sqlite3.Row) -> ChapterRevisionOut:
        return ChapterRevisionOut(
            id=row["id"],
            chapter_id=row["chapter_id"],
            version=int(row["version"]),
            parent_revision_id=row["parent_revision_id"],
            content=row["content"],
            change_summary=row["change_summary"],
            engine_used=row["engine_used"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_chapter_summary(
        row: sqlite3.Row, pending_count: int
    ) -> ChapterSummaryOut:
        return ChapterSummaryOut(
            id=row["id"],
            profile_id=row["profile_id"],
            slug=row["slug"],
            title=row["title"],
            era=row["era"],
            current_version=int(row["current_version"]),
            current_revision_id=row["current_revision_id"],
            pending_annotations_count=pending_count,
            updated_at=row["updated_at"],
        )

    def _alias_set(self, text: str) -> set[str]:
        aliases = self.language.build_search_aliases(self.language.normalize_nfc(text))
        return {tok.casefold() for tok in aliases.split() if tok.strip()}

    @staticmethod
    def _dedup_preserve(items: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in items:
            clean = item.strip()
            if not clean:
                continue
            fold = clean.casefold()
            if fold not in seen:
                seen.add(fold)
                out.append(clean)
        return out

    def _distill_turn_metadata(
        self,
        text: str,
        affect_tag: str,
        profile_memories: list[MemoryItemOut],
    ) -> dict[str, Any]:
        nfc_text = self.language.normalize_nfc(text).strip()
        tokens = _TOKEN_SCAN_RE.findall(nfc_text)
        years = sorted({int(m.group(1)) for m in _YEAR_RE.finditer(nfc_text)})
        year_start = years[0] if years else None
        year_end = years[-1] if len(years) > 1 else year_start

        people: list[str] = []
        places: list[str] = []
        topics: list[str] = []
        detected_era: LifeEra | None = None

        text_aliases = self._alias_set(nfc_text)

        # Match existing profile memories (cross-script)
        for mem in profile_memories:
            if mem.status == "archived":
                continue
            mem_forms = [mem.label, *mem.aliases]
            matched = False
            for form in mem_forms:
                f_aliases = self._alias_set(form)
                if f_aliases and (f_aliases & text_aliases):
                    # Ensure meaningful overlap (non-trivial token match)
                    if any(len(tok) >= 2 for tok in (f_aliases & text_aliases)):
                        matched = True
                        break
            if not matched:
                continue
            if mem.item_type == "person":
                people.append(mem.label)
            elif mem.item_type == "place":
                places.append(mem.label)
            elif mem.item_type in ("theme", "sensory_cue"):
                topics.append(mem.label)
            elif mem.item_type == "era" and detected_era is None and mem.era in _ERA_RANK:
                detected_era = mem.era

        # Deterministic token scan across Romanized and Devanagari words
        for tok in tokens:
            if tok.isdigit():
                continue
            tok_aliases = self._alias_set(tok)
            if tok_aliases & _PERSON_TRIGGERS:
                people.append(tok)
            if tok_aliases & _PLACE_TRIGGERS:
                places.append(tok)
            if tok_aliases & _TOPIC_TRIGGERS:
                topics.append(tok)
            if detected_era is None:
                for alias in tok_aliases:
                    if alias in _ERA_TRIGGER_MAP:
                        detected_era = _ERA_TRIGGER_MAP[alias]
                        break

        # Proper-noun regex extraction
        for pattern in (_LATIN_PERSON_AFTER_RE, _DEVA_PERSON_AFTER_RE):
            for match in pattern.finditer(nfc_text):
                cand = match.group(1).strip()
                if cand.casefold() not in _PROPER_STOPWORDS and len(cand) >= 2:
                    people.append(cand)

        for match in _LATIN_PLACE_RE.finditer(nfc_text):
            cand = (match.group(1) or match.group(2) or "").strip()
            if (
                cand
                and cand.casefold() not in _PROPER_STOPWORDS
                and not (self._alias_set(cand) & _PERSON_TRIGGERS)
                and len(cand) >= 3
            ):
                places.append(cand)

        for match in _DEVA_PLACE_RE.finditer(nfc_text):
            cand = match.group(1).strip()
            if (
                cand
                and cand.casefold() not in _PROPER_STOPWORDS
                and not (self._alias_set(cand) & _PERSON_TRIGGERS)
                and len(cand) >= 2
            ):
                places.append(cand)

        if detected_era is None:
            if affect_tag == "pride_milestone":
                detected_era = "milestones"
            elif affect_tag == "struggle_conflict":
                detected_era = "career"
            elif affect_tag == "grief_loss":
                detected_era = "family"
            elif affect_tag == "nostalgia_warm":
                detected_era = "bachpan"
            else:
                detected_era = "reflections"

        people = self._dedup_preserve(people)
        places = self._dedup_preserve(places)
        topics = self._dedup_preserve([detected_era, *topics])

        # Concise meaningful NFC title
        anchor_bits: list[str] = []
        if people:
            anchor_bits.append(people[0])
        if places:
            anchor_bits.append(places[0])
        if not anchor_bits and topics:
            anchor_bits.append(topics[0].capitalize() if topics[0].isascii() else topics[0])

        if anchor_bits:
            era_label = detected_era.capitalize()
            title = f"{era_label}: {' — '.join(anchor_bits)}"
        else:
            snippet = nfc_text[:56].strip()
            title = snippet if len(nfc_text) <= 56 else f"{snippet}..."

        alias_source = " ".join([title, nfc_text, *people, *places, *topics])
        search_aliases = self.language.build_search_aliases(alias_source)

        return {
            "era": detected_era,
            "year_start": year_start,
            "year_end": year_end,
            "title": self.language.normalize_nfc(title),
            "narrative_text": nfc_text,
            "search_aliases": search_aliases,
            "topic_tags": topics,
            "people_tags": people,
            "place_tags": places,
        }

    def _resolve_book_lang_style(
        self,
        language_mode: str | None,
        *,
        entries: list[StoryEntryOut] | None = None,
        content: str = "",
    ) -> Literal["hindi", "hinglish", "english"]:
        mode = (language_mode or "hinglish").strip().lower()
        if mode == "hindi":
            return "hindi"
        if mode == "hinglish":
            return "hinglish"
        if mode == "english":
            return "english"
        if entries:
            deva_count = sum(
                1 for e in entries if _DEVANAGARI_RE.search(e.narrative_text)
            )
            if deva_count > (len(entries) / 2):
                return "hindi"
            en_count = sum(
                1
                for e in entries
                if self.language.resolve_adaptive_language(
                    e.narrative_text, requested="hinglish"
                )
                == "english"
            )
            if en_count > (len(entries) / 2):
                return "english"
            return "hinglish"
        if content:
            if _DEVANAGARI_RE.search(content):
                return "hindi"
            if (
                self.language.resolve_adaptive_language(
                    content, requested="hinglish"
                )
                == "english"
            ):
                return "english"
        return "hinglish"

    def _format_entry_paragraph(
        self,
        entry: StoryEntryOut,
        use_hindi: bool = False,
        *,
        lang_style: Literal["hindi", "hinglish", "english"] | None = None,
    ) -> str:
        style: Literal["hindi", "hinglish", "english"] = lang_style or (
            "hindi" if use_hindi else "hinglish"
        )
        body = _ensure_sentence_end(
            self.language.normalize_nfc(entry.narrative_text),
            use_hindi=(style == "hindi"),
        )
        if entry.year_start is not None and str(entry.year_start) not in body:
            if style == "hindi":
                para = f"{entry.year_start} के दौर में, {body}"
            elif style == "english":
                para = f"Around {entry.year_start}, {body}"
            else:
                para = f"{entry.year_start} ke daur mein, {body}"
        else:
            para = body
        return self.language.normalize_nfc(para)

    def _compose_chapter_content(
        self,
        era: LifeEra,
        entries: list[StoryEntryOut],
        language_mode: str,
    ) -> tuple[str, str]:
        """Return (chapter_title, NFC_plain_paragraph_prose) without Markdown syntax."""
        tmpl = _CHAPTER_TEMPLATES[era]
        style = self._resolve_book_lang_style(language_mode, entries=entries)
        if style == "hindi":
            chapter_title = tmpl["title_hindi"]
            intro_para = tmpl["intro_hindi"]
        elif style == "english":
            chapter_title = tmpl["title_english"]
            intro_para = tmpl["intro_english"]
        else:
            chapter_title = tmpl["title_hinglish"]
            intro_para = tmpl["intro_hinglish"]

        paragraphs: list[str] = [self.language.normalize_nfc(intro_para).strip()]
        for entry in entries:
            paragraphs.append(
                self._format_entry_paragraph(
                    entry, use_hindi=(style == "hindi"), lang_style=style
                )
            )

        full_text = _strip_markdown_syntax("\n\n".join(paragraphs))
        return self.language.normalize_nfc(chapter_title), self.language.normalize_nfc(full_text)

    @staticmethod
    def _find_unique_strict_anchor(
        content: str,
        quote: str,
        prefix: str,
        suffix: str,
    ) -> tuple[int, int] | None:
        """Strictly match prefix + quote + suffix uniquely on content (INV-5 stale revision)."""
        if not quote:
            return None
        needle = f"{prefix}{quote}{suffix}"
        matches = _find_all_occurrences(content, needle)
        if len(matches) != 1:
            return None
        idx = matches[0]
        start = idx + len(prefix)
        end = start + len(quote)
        if content[start:end] != quote:
            return None
        return start, end

    @staticmethod
    def _remap_surviving_annotation(
        new_content: str,
        quote: str,
        prefix: str,
        suffix: str,
        old_start: int,
    ) -> tuple[int, int, str, str] | None:
        """Deterministically remap surviving pending annotation onto new_content."""
        if not quote:
            return None

        # 1. Exact full context match (unique)
        strict = BookService._find_unique_strict_anchor(new_content, quote, prefix, suffix)
        if strict is not None:
            s, e = strict
            return (
                s,
                e,
                new_content[max(0, s - 24) : s],
                new_content[e : min(len(new_content), e + 24)],
            )

        # 2. Shorter context window (8 chars each side)
        short_pre = prefix[-8:] if prefix else ""
        short_suf = suffix[:8] if suffix else ""
        if short_pre or short_suf:
            short_match = BookService._find_unique_strict_anchor(
                new_content, quote, short_pre, short_suf
            )
            if short_match is not None:
                s, e = short_match
                return (
                    s,
                    e,
                    new_content[max(0, s - 24) : s],
                    new_content[e : min(len(new_content), e + 24)],
                )

        # 3. Quote occurrences in new_content
        occ = _find_all_occurrences(new_content, quote)
        if not occ:
            return None
        if len(occ) == 1:
            s = occ[0]
            e = s + len(quote)
            return (
                s,
                e,
                new_content[max(0, s - 24) : s],
                new_content[e : min(len(new_content), e + 24)],
            )

        # 4. Disambiguate multiple occurrences by best context overlap, then proximity
        best_score = -1
        scored: list[tuple[int, int, int]] = []
        for pos in occ:
            cand_pre = new_content[max(0, pos - len(prefix)) : pos]
            cand_suf = new_content[pos + len(quote) : pos + len(quote) + len(suffix)]
            pre_overlap = 0
            for a, b in zip(reversed(cand_pre), reversed(prefix)):
                if a == b:
                    pre_overlap += 1
                else:
                    break
            suf_overlap = 0
            for a, b in zip(cand_suf, suffix):
                if a == b:
                    suf_overlap += 1
                else:
                    break
            score = pre_overlap + suf_overlap
            scored.append((score, -abs(pos - old_start), pos))
            if score > best_score:
                best_score = score

        if best_score > 0:
            scored.sort(reverse=True)
            if len(scored) == 1 or scored[0][0] > scored[1][0]:
                s = scored[0][2]
                e = s + len(quote)
                return (
                    s,
                    e,
                    new_content[max(0, s - 24) : s],
                    new_content[e : min(len(new_content), e + 24)],
                )
        return None

    def _remap_pending_annotations_in_tx(
        self,
        conn: sqlite3.Connection,
        chapter_id: str,
        profile_id: str,
        new_revision_id: str,
        new_content: str,
        now: str,
    ) -> None:
        pending_rows = conn.execute(
            """
            SELECT *
            FROM annotations
            WHERE chapter_id = ? AND profile_id = ? AND status = 'pending'
            ORDER BY start_offset ASC, created_at ASC
            """,
            (chapter_id, profile_id),
        ).fetchall()

        for row in pending_rows:
            remapped = self._remap_surviving_annotation(
                new_content=new_content,
                quote=self.language.normalize_nfc(row["selected_quote"]),
                prefix=self.language.normalize_nfc(row["prefix_context"]),
                suffix=self.language.normalize_nfc(row["suffix_context"]),
                old_start=int(row["start_offset"]),
            )
            if remapped is not None:
                new_start, new_end, new_pre, new_suf = remapped
                conn.execute(
                    """
                    UPDATE annotations
                    SET chapter_revision_id = ?,
                        start_offset = ?,
                        end_offset = ?,
                        prefix_context = ?,
                        suffix_context = ?,
                        updated_at = ?
                    WHERE id = ? AND profile_id = ?
                    """,
                    (
                        new_revision_id,
                        new_start,
                        new_end,
                        new_pre,
                        new_suf,
                        now,
                        row["id"],
                        profile_id,
                    ),
                )

    def _upsert_story_fts(
        self,
        conn: sqlite3.Connection,
        *,
        entry_id: str,
        profile_id: str,
        title: str,
        narrative_text: str,
        search_aliases: str,
    ) -> None:
        conn.execute("DELETE FROM story_fts WHERE entry_id = ?", (entry_id,))
        conn.execute(
            """
            INSERT INTO story_fts (
                entry_id, profile_id, title, narrative_text, search_aliases
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (entry_id, profile_id, title, narrative_text, search_aliases),
        )

    def compile_book(self, profile_id: str, payload: BookCompileRequest) -> BookCompileOut:
        profile_memories = self.memory.list_memories(profile_id)
        now = _utc_now()

        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    profile_row = self._ensure_profile_row(conn, profile_id)
                    target_lang = payload.language_mode or profile_row["preferred_language"] or "hinglish"

                    selected_session_ids: list[str] | None = None
                    if payload.session_ids is not None:
                        selected_session_ids = list(dict.fromkeys(payload.session_ids))
                        if selected_session_ids:
                            placeholders = ",".join("?" for _ in selected_session_ids)
                            found_rows = conn.execute(
                                f"""
                                SELECT id
                                FROM sessions
                                WHERE profile_id = ? AND id IN ({placeholders})
                                """,
                                (profile_id, *selected_session_ids),
                            ).fetchall()
                            if len(found_rows) != len(selected_session_ids):
                                raise BiographerAppError(
                                    404,
                                    "SESSION_NOT_FOUND",
                                    "One or more session_ids do not exist for this profile.",
                                )

                    # Query eligible user turns chronologically
                    if selected_session_ids is not None and not selected_session_ids:
                        turn_rows: list[sqlite3.Row] = []
                    elif selected_session_ids:
                        placeholders = ",".join("?" for _ in selected_session_ids)
                        turn_rows = conn.execute(
                            f"""
                            SELECT t.*, s.session_number
                            FROM turns t
                            JOIN sessions s ON s.id = t.session_id
                            WHERE t.profile_id = ?
                              AND s.profile_id = ?
                              AND t.role = 'user'
                              AND t.session_id IN ({placeholders})
                            ORDER BY s.session_number ASC, t.turn_index ASC, t.created_at ASC
                            """,
                            (profile_id, profile_id, *selected_session_ids),
                        ).fetchall()
                    else:
                        turn_rows = conn.execute(
                            """
                            SELECT t.*, s.session_number
                            FROM turns t
                            JOIN sessions s ON s.id = t.session_id
                            WHERE t.profile_id = ?
                              AND s.profile_id = ?
                              AND t.role = 'user'
                            ORDER BY s.session_number ASC, t.turn_index ASC, t.created_at ASC
                            """,
                            (profile_id, profile_id),
                        ).fetchall()

                    distilled_entries_by_era: dict[LifeEra, list[StoryEntryOut]] = {}
                    new_entries_by_era: dict[LifeEra, list[StoryEntryOut]] = {}
                    updated_existing_eras: set[LifeEra] = set()
                    entry_sources: dict[str, dict[str, Any]] = {}

                    for turn in turn_rows:
                        if turn["affect_tag"] == "hesitant_skip":
                            continue
                        clean_text = self.language.normalize_nfc(turn["text"] or "").strip()
                        if not clean_text:
                            # Uncaptioned audio-only or empty turns are never fabricated (INV-8)
                            continue

                        meta = self._distill_turn_metadata(
                            text=clean_text,
                            affect_tag=turn["affect_tag"],
                            profile_memories=profile_memories,
                        )
                        era: LifeEra = meta["era"]

                        existing_entry = conn.execute(
                            """
                            SELECT *
                            FROM story_entries
                            WHERE profile_id = ? AND source_turn_id = ?
                            """,
                            (profile_id, turn["id"]),
                        ).fetchone()

                        is_new_entry = False
                        changed = False
                        if existing_entry is not None:
                            entry_id = existing_entry["id"]
                            if existing_entry["reconciled_revision_id"] is None:
                                changed = (
                                    existing_entry["era"] != era
                                    or existing_entry["narrative_text"] != meta["narrative_text"]
                                    or existing_entry["title"] != meta["title"]
                                    or existing_entry["year_start"] != meta["year_start"]
                                )
                                if changed:
                                    updated_existing_eras.add(era)
                                conn.execute(
                                    """
                                    UPDATE story_entries
                                    SET era = ?,
                                        year_start = ?,
                                        year_end = ?,
                                        title = ?,
                                        narrative_text = ?,
                                        search_aliases = ?,
                                        topic_tags_json = ?,
                                        people_tags_json = ?,
                                        place_tags_json = ?,
                                        updated_at = ?
                                    WHERE id = ? AND profile_id = ?
                                    """,
                                    (
                                        era,
                                        meta["year_start"],
                                        meta["year_end"],
                                        meta["title"],
                                        meta["narrative_text"],
                                        meta["search_aliases"],
                                        json.dumps(meta["topic_tags"], ensure_ascii=False),
                                        json.dumps(meta["people_tags"], ensure_ascii=False),
                                        json.dumps(meta["place_tags"], ensure_ascii=False),
                                        now,
                                        entry_id,
                                        profile_id,
                                    ),
                                )
                                self._upsert_story_fts(
                                    conn,
                                    entry_id=entry_id,
                                    profile_id=profile_id,
                                    title=meta["title"],
                                    narrative_text=meta["narrative_text"],
                                    search_aliases=meta["search_aliases"],
                                )
                        else:
                            is_new_entry = True
                            entry_id = str(uuid.uuid4())
                            conn.execute(
                                """
                                INSERT INTO story_entries (
                                    id, profile_id, chapter_id, source_turn_id, source_audio_id,
                                    era, year_start, year_end, title, narrative_text,
                                    search_aliases, topic_tags_json, people_tags_json,
                                    place_tags_json, reconciled_revision_id, created_at, updated_at
                                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                                """,
                                (
                                    entry_id,
                                    profile_id,
                                    turn["id"],
                                    turn["audio_id"],
                                    era,
                                    meta["year_start"],
                                    meta["year_end"],
                                    meta["title"],
                                    meta["narrative_text"],
                                    meta["search_aliases"],
                                    json.dumps(meta["topic_tags"], ensure_ascii=False),
                                    json.dumps(meta["people_tags"], ensure_ascii=False),
                                    json.dumps(meta["place_tags"], ensure_ascii=False),
                                    now,
                                    now,
                                ),
                            )
                            self._upsert_story_fts(
                                conn,
                                entry_id=entry_id,
                                profile_id=profile_id,
                                title=meta["title"],
                                narrative_text=meta["narrative_text"],
                                search_aliases=meta["search_aliases"],
                            )

                        tl_id, tl_ts, tl_ts_ms = self._lookup_turn_transcript_log(
                            conn, profile_id, turn["id"]
                        )
                        src_info = {
                            "session_id": turn["session_id"],
                            "turn_id": turn["id"],
                            "transcript_log_id": tl_id,
                            "audio_id": turn["audio_id"],
                            "source_quote": clean_text[:280],
                            "source_timestamp": tl_ts or turn["created_at"],
                            "source_timestamp_ms": tl_ts_ms,
                        }
                        entry_sources[entry_id] = src_info

                        has_story_prov = conn.execute(
                            """
                            SELECT 1
                            FROM provenance_links
                            WHERE profile_id = ?
                              AND target_type = 'story_entry'
                              AND target_id = ?
                            LIMIT 1
                            """,
                            (profile_id, entry_id),
                        ).fetchone()
                        if has_story_prov is None:
                            batch.stage_provenance_in_tx(
                                conn,
                                profile_id=profile_id,
                                target_type="story_entry",
                                target_id=entry_id,
                                source_kind="turn",
                                target_excerpt=meta["title"][:160],
                                session_id=src_info["session_id"],
                                turn_id=src_info["turn_id"],
                                transcript_log_id=src_info["transcript_log_id"],
                                audio_id=src_info["audio_id"],
                                source_quote=src_info["source_quote"],
                                source_timestamp=src_info["source_timestamp"],
                                source_timestamp_ms=src_info["source_timestamp_ms"],
                                created_at=now,
                            )

                        refreshed = conn.execute(
                            "SELECT * FROM story_entries WHERE id = ? AND profile_id = ?",
                            (entry_id, profile_id),
                        ).fetchone()
                        assert refreshed is not None
                        entry_out = self._row_to_story_entry(refreshed)
                        distilled_entries_by_era.setdefault(entry_out.era, []).append(entry_out)
                        if is_new_entry or entry_out.chapter_id is None:
                            new_entries_by_era.setdefault(entry_out.era, []).append(entry_out)

                    # Group into thematic chapters by chronological era
                    for era in _VALID_ERAS:
                        entries = distilled_entries_by_era.get(era, [])
                        if not entries:
                            continue

                        slug = _CHAPTER_TEMPLATES[era]["slug"]
                        existing_ch = conn.execute(
                            """
                            SELECT *
                            FROM chapters
                            WHERE profile_id = ? AND slug = ?
                            """,
                            (profile_id, slug),
                        ).fetchone()

                        if existing_ch is None:
                            chapter_title, compiled_content = self._compose_chapter_content(
                                era=era,
                                entries=entries,
                                language_mode=target_lang,
                            )
                            style_new = self._resolve_book_lang_style(
                                target_lang, entries=entries
                            )
                            chapter_id = str(uuid.uuid4())
                            rev_id = str(uuid.uuid4())
                            conn.execute(
                                """
                                INSERT INTO chapters (
                                    id, profile_id, slug, title, era,
                                    current_version, current_revision_id, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                                """,
                                (
                                    chapter_id,
                                    profile_id,
                                    slug,
                                    chapter_title,
                                    era,
                                    rev_id,
                                    now,
                                    now,
                                ),
                            )
                            conn.execute(
                                """
                                INSERT INTO chapter_revisions (
                                    id, chapter_id, profile_id, version, parent_revision_id,
                                    content, change_summary, engine_used, created_at
                                ) VALUES (?, ?, ?, 1, NULL, ?, ?, 'local', ?)
                                """,
                                (
                                    rev_id,
                                    chapter_id,
                                    profile_id,
                                    compiled_content,
                                    "Initial compilation from interview turns",
                                    now,
                                ),
                            )
                            self._stage_compiled_chapter_provenance_in_tx(
                                conn,
                                batch=batch,
                                profile_id=profile_id,
                                chapter_id=chapter_id,
                                rev_id=rev_id,
                                content=compiled_content,
                                entries=entries,
                                entry_sources=entry_sources,
                                use_hindi=(style_new == "hindi"),
                                lang_style=style_new,
                                now=now,
                                skip_intro=True,
                                base_para_offset=0,
                            )
                        else:
                            chapter_id = existing_ch["id"]
                            cur_rev = conn.execute(
                                """
                                SELECT *
                                FROM chapter_revisions
                                WHERE id = ? AND chapter_id = ?
                                """,
                                (existing_ch["current_revision_id"], chapter_id),
                            ).fetchone()
                            cur_content = (
                                self.language.normalize_nfc(cur_rev["content"])
                                if cur_rev is not None
                                else ""
                            )

                            all_ch_rows = conn.execute(
                                """
                                SELECT *
                                FROM story_entries
                                WHERE profile_id = ? AND chapter_id = ?
                                ORDER BY COALESCE(year_start, 9999) ASC, created_at ASC, id ASC
                                """,
                                (profile_id, chapter_id),
                            ).fetchall()
                            merged_by_id: dict[str, StoryEntryOut] = {
                                r["id"]: self._row_to_story_entry(r) for r in all_ch_rows
                            }
                            for e in entries:
                                merged_by_id[e.id] = e
                            all_entries = list(merged_by_id.values())

                            chapter_title, compiled_content = self._compose_chapter_content(
                                era=era,
                                entries=all_entries,
                                language_mode=target_lang,
                            )

                            added_for_era = new_entries_by_era.get(era, [])
                            style_target = self._resolve_book_lang_style(
                                target_lang, entries=all_entries
                            )
                            target_intro_nfc = self.language.normalize_nfc(
                                _CHAPTER_TEMPLATES[era][f"intro_{style_target}"]
                            ).strip()
                            cur_paras = self._split_paragraphs_nfc(cur_content)
                            cur_intro_differs = bool(
                                cur_paras
                                and self._is_template_intro(cur_paras[0])
                                and cur_paras[0] != target_intro_nfc
                            )
                            lang_explicitly_changed = (
                                payload.language_mode is not None
                                and (
                                    chapter_title != existing_ch["title"]
                                    or cur_intro_differs
                                )
                            )
                            should_update_chapter = (
                                era in updated_existing_eras
                                or bool(added_for_era)
                                or lang_explicitly_changed
                            )
                            if should_update_chapter:
                                appended_mode = bool(
                                    added_for_era
                                    and cur_content
                                    and not lang_explicitly_changed
                                    and era not in updated_existing_eras
                                )
                                if appended_mode:
                                    # Preserve prior manual/LLM expansions while appending new entries
                                    style_upd = self._resolve_book_lang_style(
                                        target_lang, content=cur_content
                                    )
                                    sorted_added = sorted(
                                        added_for_era,
                                        key=lambda e: (e.year_start or 9999, e.created_at, e.id),
                                    )
                                    extra_paras = [
                                        self._format_entry_paragraph(
                                            e,
                                            use_hindi=(style_upd == "hindi"),
                                            lang_style=style_upd,
                                        )
                                        for e in sorted_added
                                    ]
                                    next_content = self.language.normalize_nfc(
                                        _strip_markdown_syntax(
                                            "\n\n".join([cur_content, *extra_paras])
                                        )
                                    )
                                else:
                                    sorted_added = []
                                    style_upd = self._resolve_book_lang_style(
                                        target_lang, entries=all_entries
                                    )
                                    next_content = compiled_content

                                if next_content != cur_content or lang_explicitly_changed:
                                    # INV-1: Always insert immutable new revision (version = prev + 1)
                                    prev_version = int(existing_ch["current_version"])
                                    new_version = prev_version + 1
                                    new_rev_id = str(uuid.uuid4())
                                    conn.execute(
                                        """
                                        INSERT INTO chapter_revisions (
                                            id, chapter_id, profile_id, version, parent_revision_id,
                                            content, change_summary, engine_used, created_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'local', ?)
                                        """,
                                        (
                                            new_rev_id,
                                            chapter_id,
                                            profile_id,
                                            new_version,
                                            existing_ch["current_revision_id"],
                                            next_content,
                                            "Recompiled from interview entries",
                                            now,
                                        ),
                                    )
                                    conn.execute(
                                        """
                                        UPDATE chapters
                                        SET title = ?,
                                            current_version = ?,
                                            current_revision_id = ?,
                                            updated_at = ?
                                        WHERE id = ? AND profile_id = ?
                                        """,
                                        (
                                            chapter_title,
                                            new_version,
                                            new_rev_id,
                                            now,
                                            chapter_id,
                                            profile_id,
                                        ),
                                    )
                                    self._remap_pending_annotations_in_tx(
                                        conn=conn,
                                        chapter_id=chapter_id,
                                        profile_id=profile_id,
                                        new_revision_id=new_rev_id,
                                        new_content=next_content,
                                        now=now,
                                    )
                                    if appended_mode and cur_rev is not None:
                                        self._carry_forward_revision_provenance_in_tx(
                                            conn,
                                            batch=batch,
                                            profile_id=profile_id,
                                            chapter_id=chapter_id,
                                            from_revision_id=cur_rev["id"],
                                            to_revision_id=new_rev_id,
                                            from_content=cur_content,
                                            to_content=next_content,
                                            now=now,
                                        )
                                        base_cnt = len(self._split_paragraphs_nfc(cur_content))
                                        self._stage_compiled_chapter_provenance_in_tx(
                                            conn,
                                            batch=batch,
                                            profile_id=profile_id,
                                            chapter_id=chapter_id,
                                            rev_id=new_rev_id,
                                            content=next_content,
                                            entries=sorted_added,
                                            entry_sources=entry_sources,
                                            use_hindi=(style_upd == "hindi"),
                                            lang_style=style_upd,
                                            now=now,
                                            skip_intro=False,
                                            base_para_offset=base_cnt,
                                        )
                                    elif next_content == cur_content and cur_rev is not None:
                                        self._carry_forward_revision_provenance_in_tx(
                                            conn,
                                            batch=batch,
                                            profile_id=profile_id,
                                            chapter_id=chapter_id,
                                            from_revision_id=cur_rev["id"],
                                            to_revision_id=new_rev_id,
                                            from_content=cur_content,
                                            to_content=next_content,
                                            now=now,
                                        )
                                    else:
                                        self._stage_compiled_chapter_provenance_in_tx(
                                            conn,
                                            batch=batch,
                                            profile_id=profile_id,
                                            chapter_id=chapter_id,
                                            rev_id=new_rev_id,
                                            content=next_content,
                                            entries=all_entries,
                                            entry_sources=entry_sources,
                                            use_hindi=(style_upd == "hindi"),
                                            lang_style=style_upd,
                                            now=now,
                                            skip_intro=True,
                                            base_para_offset=0,
                                        )

                        # Link distilled story_entries to their chapter
                        for entry in entries:
                            if entry.chapter_id != chapter_id:
                                conn.execute(
                                    """
                                    UPDATE story_entries
                                    SET chapter_id = ?, updated_at = ?
                                    WHERE id = ? AND profile_id = ?
                                    """,
                                    (chapter_id, now, entry.id, profile_id),
                                )

                    timeline_count = int(
                        conn.execute(
                            "SELECT COUNT(*) AS cnt FROM story_entries WHERE profile_id = ?",
                            (profile_id,),
                        ).fetchone()["cnt"]
                    )
            batch.flush_after_commit()

        chapters = self.list_chapters(profile_id)
        return BookCompileOut(
            profile_id=profile_id,
            chapters=chapters,
            timeline_count=timeline_count,
        )

    def get_timeline(
        self, profile_id: str, era: str | None = None, topic: str | None = None
    ) -> TimelineOut:
        clean_era = era.strip().lower() if isinstance(era, str) and era.strip() else None
        if clean_era is not None and clean_era not in _ERA_RANK:
            raise BiographerAppError(
                422,
                "INVALID_ERA",
                f"Unsupported life era '{clean_era}'.",
            )
        clean_topic = (
            self.language.normalize_nfc(topic).strip()
            if isinstance(topic, str) and topic.strip()
            else None
        )

        with closing(get_connection(self.config.db_path)) as conn:
            self._ensure_profile_row(conn, profile_id)
            sql = [
                "SELECT * FROM story_entries WHERE profile_id = ?",
            ]
            params: list[Any] = [profile_id]
            if clean_era is not None:
                sql.append("AND era = ?")
                params.append(clean_era)
            sql.append(
                """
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
                """
            )
            rows = conn.execute(" ".join(sql), tuple(params)).fetchall()

        entries = [self._row_to_story_entry(row) for row in rows]
        if clean_topic is not None:
            topic_aliases = self._alias_set(clean_topic)
            topic_fold = clean_topic.casefold()
            filtered: list[StoryEntryOut] = []
            for entry in entries:
                haystack_tokens = set(entry.search_aliases.casefold().split())
                tag_values = [*entry.topic_tags, *entry.people_tags, *entry.place_tags]
                direct_match = (
                    topic_fold in entry.title.casefold()
                    or topic_fold in entry.narrative_text.casefold()
                    or any(topic_fold in t.casefold() for t in tag_values)
                )
                alias_match = bool(topic_aliases and (topic_aliases & haystack_tokens))
                if direct_match or alias_match:
                    filtered.append(entry)
            entries = filtered

        return TimelineOut(profile_id=profile_id, entries=entries)

    def search(self, profile_id: str, query: str) -> SearchOut:
        nfc_query = self.language.normalize_nfc(query)
        raw_tokens = _TOKEN_SCAN_RE.findall(nfc_query)

        with closing(get_connection(self.config.db_path)) as conn:
            self._ensure_profile_row(conn, profile_id)
            if not raw_tokens:
                return SearchOut(profile_id=profile_id, query=query, hits=[])

            # Sanitize into quoted FTS5 exact token literals (prevents ?:-C++ syntax errors and prefix leaks)
            quoted_tokens = [
                '"' + tok.replace('"', '""') + '"' for tok in raw_tokens if tok.strip()
            ]
            if not quoted_tokens:
                return SearchOut(profile_id=profile_id, query=query, hits=[])

            match_expr = " AND ".join(quoted_tokens)
            rows = conn.execute(
                """
                SELECT se.*,
                       bm25(story_fts) AS fts_rank,
                       snippet(story_fts, 3, '[', ']', '...', 12) AS fts_snippet
                FROM story_fts
                JOIN story_entries se ON se.id = story_fts.entry_id
                WHERE story_fts MATCH ?
                  AND story_fts.profile_id = ?
                  AND se.profile_id = ?
                ORDER BY fts_rank ASC, se.created_at ASC, se.id ASC
                LIMIT 50
                """,
                (match_expr, profile_id, profile_id),
            ).fetchall()

        hits: list[SearchHitOut] = []
        for row in rows:
            entry = self._row_to_story_entry(row)
            raw_snippet = row["fts_snippet"] or ""
            snippet_text = raw_snippet.strip() if isinstance(raw_snippet, str) else ""
            if not snippet_text:
                snippet_text = entry.narrative_text[:160]
            # SQLite bm25() returns negative scores where more negative = better match
            rank_score = float(-row["fts_rank"]) if row["fts_rank"] is not None else 0.0
            hits.append(SearchHitOut(entry=entry, snippet=snippet_text, rank=rank_score))

        return SearchOut(profile_id=profile_id, query=query, hits=hits)

    def list_chapters(self, profile_id: str) -> list[ChapterSummaryOut]:
        with closing(get_connection(self.config.db_path)) as conn:
            self._ensure_profile_row(conn, profile_id)
            rows = conn.execute(
                """
                SELECT c.*,
                       (
                           SELECT COUNT(*)
                           FROM annotations a
                           WHERE a.chapter_id = c.id
                             AND a.profile_id = c.profile_id
                             AND a.status = 'pending'
                       ) AS pending_count
                FROM chapters c
                WHERE c.profile_id = ?
                ORDER BY CASE c.era
                    WHEN 'bachpan' THEN 1
                    WHEN 'youth' THEN 2
                    WHEN 'career' THEN 3
                    WHEN 'family' THEN 4
                    WHEN 'milestones' THEN 5
                    ELSE 6
                END ASC,
                c.created_at ASC,
                c.id ASC
                """,
                (profile_id,),
            ).fetchall()
            return [
                self._row_to_chapter_summary(row, int(row["pending_count"]))
                for row in rows
            ]

    def _load_chapter_detail_from_conn(
        self, conn: sqlite3.Connection, chapter_id: str
    ) -> ChapterDetailOut:
        chapter_row = conn.execute(
            "SELECT * FROM chapters WHERE id = ?",
            (chapter_id,),
        ).fetchone()
        if chapter_row is None:
            raise BiographerAppError(
                404,
                "CHAPTER_NOT_FOUND",
                f"Chapter '{chapter_id}' was not found.",
            )

        profile_id = chapter_row["profile_id"]
        rev_row = conn.execute(
            """
            SELECT *
            FROM chapter_revisions
            WHERE id = ? AND chapter_id = ? AND profile_id = ?
            """,
            (chapter_row["current_revision_id"], chapter_id, profile_id),
        ).fetchone()
        if rev_row is None:
            raise BiographerAppError(
                404,
                "REVISION_NOT_FOUND",
                f"Current revision for chapter '{chapter_id}' was not found.",
            )

        ann_rows = conn.execute(
            """
            SELECT *
            FROM annotations
            WHERE chapter_id = ? AND profile_id = ?
            ORDER BY start_offset ASC, created_at ASC, id ASC
            """,
            (chapter_id, profile_id),
        ).fetchall()
        annotations = [self._row_to_annotation(r) for r in ann_rows]
        pending_count = sum(1 for a in annotations if a.status == "pending")

        entry_rows = conn.execute(
            """
            SELECT *
            FROM story_entries
            WHERE chapter_id = ? AND profile_id = ?
            ORDER BY COALESCE(year_start, 9999) ASC, created_at ASC, id ASC
            """,
            (chapter_id, profile_id),
        ).fetchall()
        entries = [self._row_to_story_entry(r) for r in entry_rows]

        rev_id = rev_row["id"]
        para_count = len(self._split_paragraphs_nfc(rev_row["content"] or ""))
        prov_rev_count = int(
            conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM provenance_links
                WHERE profile_id = ?
                  AND target_id = ?
                  AND (
                      target_type = 'chapter_revision'
                      OR (
                          target_type = 'chapter_paragraph'
                          AND target_sub_index IS NOT NULL
                          AND target_sub_index >= 0
                          AND target_sub_index < ?
                      )
                  )
                """,
                (profile_id, rev_id, para_count),
            ).fetchone()["cnt"]
        )
        if prov_rev_count == 0 and rev_row["parent_revision_id"]:
            # Pre-migration revision fallback count matching get_chapter_provenance
            legacy_ann_cnt = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM annotations
                    WHERE profile_id = ?
                      AND chapter_id = ?
                      AND chapter_revision_id = ?
                      AND status = 'applied'
                    """,
                    (profile_id, chapter_id, rev_row["parent_revision_id"]),
                ).fetchone()["cnt"]
            )
            prov_rev_count += legacy_ann_cnt

        prov_story_count = int(
            conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM provenance_links
                WHERE profile_id = ?
                  AND target_type = 'story_entry'
                  AND target_id IN (
                      SELECT id FROM story_entries WHERE chapter_id = ? AND profile_id = ?
                  )
                """,
                (profile_id, chapter_id, profile_id),
            ).fetchone()["cnt"]
        )
        legacy_story_count = 0
        if entries:
            linked_story_ids = {
                r["target_id"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT target_id
                    FROM provenance_links
                    WHERE profile_id = ?
                      AND target_type = 'story_entry'
                      AND target_id IN (
                          SELECT id FROM story_entries WHERE chapter_id = ? AND profile_id = ?
                      )
                    """,
                    (profile_id, chapter_id, profile_id),
                ).fetchall()
            }
            legacy_story_count = sum(
                1
                for e in entries
                if e.id not in linked_story_ids
                and (e.source_turn_id is not None or e.source_audio_id is not None)
            )
        provenance_count = prov_rev_count + prov_story_count + legacy_story_count

        return ChapterDetailOut(
            chapter=self._row_to_chapter_summary(chapter_row, pending_count),
            revision=self._row_to_revision(rev_row),
            annotations=annotations,
            story_entries=entries,
            provenance_count=provenance_count,
        )

    def get_chapter_detail(self, chapter_id: str) -> ChapterDetailOut:
        with closing(get_connection(self.config.db_path)) as conn:
            return self._load_chapter_detail_from_conn(conn, chapter_id)

    def list_revisions(self, chapter_id: str) -> list[ChapterRevisionOut]:
        with closing(get_connection(self.config.db_path)) as conn:
            chapter_row = conn.execute(
                "SELECT id, profile_id FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if chapter_row is None:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )
            rows = conn.execute(
                """
                SELECT *
                FROM chapter_revisions
                WHERE chapter_id = ? AND profile_id = ?
                ORDER BY version ASC, created_at ASC
                """,
                (chapter_id, chapter_row["profile_id"]),
            ).fetchall()
            return [self._row_to_revision(r) for r in rows]

    def diff_revisions(
        self, chapter_id: str, from_version: int, to_version: int
    ) -> RevisionDiffOut:
        with closing(get_connection(self.config.db_path)) as conn:
            chapter_row = conn.execute(
                "SELECT id, profile_id FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if chapter_row is None:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )

            profile_id = chapter_row["profile_id"]
            from_row = conn.execute(
                """
                SELECT *
                FROM chapter_revisions
                WHERE chapter_id = ? AND profile_id = ? AND version = ?
                """,
                (chapter_id, profile_id, from_version),
            ).fetchone()
            if from_row is None:
                raise BiographerAppError(
                    404,
                    "REVISION_NOT_FOUND",
                    f"Revision v{from_version} for chapter '{chapter_id}' was not found.",
                )

            to_row = conn.execute(
                """
                SELECT *
                FROM chapter_revisions
                WHERE chapter_id = ? AND profile_id = ? AND version = ?
                """,
                (chapter_id, profile_id, to_version),
            ).fetchone()
            if to_row is None:
                raise BiographerAppError(
                    404,
                    "REVISION_NOT_FOUND",
                    f"Revision v{to_version} for chapter '{chapter_id}' was not found.",
                )

        from_lines = self.language.normalize_nfc(from_row["content"]).splitlines()
        to_lines = self.language.normalize_nfc(to_row["content"]).splitlines()
        diff_lines = list(
            difflib.unified_diff(
                from_lines,
                to_lines,
                fromfile=f"v{from_version}",
                tofile=f"v{to_version}",
                lineterm="",
            )
        )
        added = sum(
            1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")
        )
        removed = sum(
            1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")
        )
        return RevisionDiffOut(
            chapter_id=chapter_id,
            from_version=from_version,
            to_version=to_version,
            unified_diff=diff_lines,
            added_lines=added,
            removed_lines=removed,
        )

    def create_annotation(self, chapter_id: str, payload: AnnotationCreate) -> AnnotationOut:
        nfc_quote = self.language.normalize_nfc(payload.selected_quote)
        nfc_prefix = self.language.normalize_nfc(payload.prefix_context)
        nfc_suffix = self.language.normalize_nfc(payload.suffix_context)
        raw_note = self.language.normalize_nfc(payload.note_text)
        # Preserve empty "" for audio-only feedback (INV-8)
        nfc_note = "" if not raw_note.strip() else raw_note.strip()

        if not nfc_note and not payload.audio_id:
            raise BiographerAppError(
                422,
                "EMPTY_ANNOTATION_FEEDBACK",
                "Annotation requires note_text or audio_id feedback.",
            )
        if not nfc_quote:
            raise BiographerAppError(
                422,
                "INVALID_HIGHLIGHT_ANCHOR",
                "selected_quote must not be empty.",
            )

        with closing(get_connection(self.config.db_path)) as conn:
            pre_ch = conn.execute(
                "SELECT profile_id FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if pre_ch is None:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )
            profile_id: str = pre_ch["profile_id"]

        now = _utc_now()
        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    chapter_row = conn.execute(
                        "SELECT * FROM chapters WHERE id = ?",
                        (chapter_id,),
                    ).fetchone()
                    if chapter_row is None or chapter_row["profile_id"] != profile_id:
                        raise BiographerAppError(
                            404,
                            "CHAPTER_NOT_FOUND",
                            f"Chapter '{chapter_id}' was not found.",
                        )

                    # INV-2: Verify audio_id ownership directly against audio_assets
                    if payload.audio_id is not None:
                        audio_row = conn.execute(
                            "SELECT id, profile_id FROM audio_assets WHERE id = ?",
                            (payload.audio_id,),
                        ).fetchone()
                        if audio_row is None or audio_row["profile_id"] != profile_id:
                            raise BiographerAppError(
                                404,
                                "AUDIO_NOT_FOUND",
                                f"Audio asset '{payload.audio_id}' was not found.",
                            )

                    submitted_rev = conn.execute(
                        """
                        SELECT *
                        FROM chapter_revisions
                        WHERE id = ? AND chapter_id = ? AND profile_id = ?
                        """,
                        (payload.chapter_revision_id, chapter_id, profile_id),
                    ).fetchone()
                    if submitted_rev is None:
                        raise BiographerAppError(
                            404,
                            "REVISION_NOT_FOUND",
                            f"Revision '{payload.chapter_revision_id}' was not found for chapter '{chapter_id}'.",
                        )

                    current_rev = conn.execute(
                        """
                        SELECT *
                        FROM chapter_revisions
                        WHERE id = ? AND chapter_id = ? AND profile_id = ?
                        """,
                        (chapter_row["current_revision_id"], chapter_id, profile_id),
                    ).fetchone()
                    assert current_rev is not None

                    current_content = self.language.normalize_nfc(current_rev["content"])
                    submitted_content = self.language.normalize_nfc(submitted_rev["content"])

                    # Validate offsets against the revision the client anchored on
                    start_off = payload.start_offset
                    end_off = payload.end_offset
                    if (
                        start_off < 0
                        or end_off <= start_off
                        or end_off > len(submitted_content)
                        or submitted_content[start_off:end_off] != nfc_quote
                    ):
                        raise BiographerAppError(
                            422,
                            "INVALID_HIGHLIGHT_ANCHOR",
                            "Highlight code-point offsets do not match selected_quote on the target revision.",
                        )

                    target_rev_id = current_rev["id"]
                    final_start = start_off
                    final_end = end_off
                    final_prefix = nfc_prefix
                    final_suffix = nfc_suffix

                    if submitted_rev["id"] != current_rev["id"]:
                        remapped = self._find_unique_strict_anchor(
                            content=current_content,
                            quote=nfc_quote,
                            prefix=nfc_prefix,
                            suffix=nfc_suffix,
                        )
                        if remapped is None:
                            raise BiographerAppError(
                                409,
                                "STALE_REVISION",
                                "Chapter was updated to a newer revision and highlight anchor could not be uniquely matched.",
                            )
                        final_start, final_end = remapped
                        final_prefix = current_content[max(0, final_start - 24) : final_start]
                        final_suffix = current_content[
                            final_end : min(len(current_content), final_end + 24)
                        ]

                    ann_id = str(uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO annotations (
                            id, chapter_id, chapter_revision_id, profile_id,
                            start_offset, end_offset, selected_quote,
                            prefix_context, suffix_context, intent,
                            note_text, audio_id, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            ann_id,
                            chapter_id,
                            target_rev_id,
                            profile_id,
                            final_start,
                            final_end,
                            nfc_quote,
                            final_prefix,
                            final_suffix,
                            payload.intent,
                            nfc_note,
                            payload.audio_id,
                            now,
                            now,
                        ),
                    )
                    created = conn.execute(
                        "SELECT * FROM annotations WHERE id = ?",
                        (ann_id,),
                    ).fetchone()
                    assert created is not None

                    log_text = nfc_note if nfc_note else nfc_quote
                    ann_lang = self.language.detect_script_mode(log_text, "auto")
                    batch.stage_in_tx(
                        conn,
                        profile_id=profile_id,
                        speaker="user",
                        source="api",
                        event_type="book.annotation_created",
                        raw_text=log_text,
                        session_id=None,
                        chapter_id=chapter_id,
                        is_final=True,
                        language=ann_lang,
                        audio_id=payload.audio_id,
                        annotation_id=ann_id,
                        metadata={
                            "chapter_revision_id": target_rev_id,
                            "intent": payload.intent,
                            "selected_quote": nfc_quote,
                            "start_offset": final_start,
                            "end_offset": final_end,
                            "status": "pending",
                        },
                        created_at=now,
                    )
                    ann_out = self._row_to_annotation(created)
            batch.flush_after_commit()
            return ann_out

    def update_annotation(
        self, annotation_id: str, payload: AnnotationUpdate
    ) -> AnnotationOut:
        with closing(get_connection(self.config.db_path)) as conn:
            pre_ann = conn.execute(
                "SELECT profile_id FROM annotations WHERE id = ?",
                (annotation_id,),
            ).fetchone()
            if pre_ann is None:
                raise BiographerAppError(
                    404,
                    "ANNOTATION_NOT_FOUND",
                    f"Annotation '{annotation_id}' was not found.",
                )
            profile_id: str = pre_ann["profile_id"]

        now = _utc_now()
        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                with begin_immediate(conn):
                    existing = conn.execute(
                        "SELECT * FROM annotations WHERE id = ? AND profile_id = ?",
                        (annotation_id, profile_id),
                    ).fetchone()
                    if existing is None:
                        raise BiographerAppError(
                            404,
                            "ANNOTATION_NOT_FOUND",
                            f"Annotation '{annotation_id}' was not found.",
                        )

                    new_status = (
                        payload.status if payload.status is not None else existing["status"]
                    )
                    new_intent = (
                        payload.intent if payload.intent is not None else existing["intent"]
                    )
                    if "note_text" in payload.model_fields_set and payload.note_text is not None:
                        norm_note = self.language.normalize_nfc(payload.note_text)
                        new_note = "" if not norm_note.strip() else norm_note.strip()
                    else:
                        new_note = existing["note_text"]

                    if not new_note and not existing["audio_id"]:
                        raise BiographerAppError(
                            422,
                            "EMPTY_ANNOTATION_FEEDBACK",
                            "Annotation must retain note_text or audio_id feedback.",
                        )

                    conn.execute(
                        """
                        UPDATE annotations
                        SET status = ?, intent = ?, note_text = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (new_status, new_intent, new_note, now, annotation_id),
                    )
                    updated = conn.execute(
                        "SELECT * FROM annotations WHERE id = ?",
                        (annotation_id,),
                    ).fetchone()
                    assert updated is not None

                    log_text = new_note if new_note else (existing["selected_quote"] or "")
                    ann_lang = self.language.detect_script_mode(log_text, "auto")
                    batch.stage_in_tx(
                        conn,
                        profile_id=profile_id,
                        speaker="user",
                        source="api",
                        event_type="book.annotation_updated",
                        raw_text=log_text,
                        session_id=None,
                        chapter_id=existing["chapter_id"],
                        is_final=True,
                        language=ann_lang,
                        audio_id=existing["audio_id"],
                        annotation_id=annotation_id,
                        metadata={
                            "chapter_revision_id": existing["chapter_revision_id"],
                            "intent": new_intent,
                            "status": new_status,
                            "selected_quote": existing["selected_quote"],
                        },
                        created_at=now,
                    )
                    ann_out = self._row_to_annotation(updated)
            batch.flush_after_commit()
            return ann_out

    def _load_audio_bytes_contained(
        self, conn: sqlite3.Connection, audio_id: str, expected_profile_id: str
    ) -> tuple[bytes, str]:
        audio_row = conn.execute(
            """
            SELECT id, profile_id, storage_relpath, mime_type
            FROM audio_assets
            WHERE id = ?
            """,
            (audio_id,),
        ).fetchone()
        if audio_row is None or audio_row["profile_id"] != expected_profile_id:
            raise BiographerAppError(
                404,
                "AUDIO_NOT_FOUND",
                f"Audio asset '{audio_id}' was not found.",
            )
        media_root = self.config.media_dir.resolve()
        file_path = (media_root / audio_row["storage_relpath"]).resolve()
        if not file_path.is_relative_to(media_root) or not file_path.is_file():
            raise BiographerAppError(
                404,
                "AUDIO_FILE_MISSING",
                f"Audio file for asset '{audio_id}' is missing on disk.",
            )
        return file_path.read_bytes(), audio_row["mime_type"]

    def _expand_locally(
        self,
        *,
        current_content: str,
        annotations: list[sqlite3.Row],
        custom_instruction: str | None,
        audio_id: str | None,
        use_hindi: bool = False,
        lang_style: Literal["hindi", "hinglish", "english"] | None = None,
    ) -> tuple[str, str]:
        """Compositional zero-mock local book revision preserving unaffected passages."""
        style: Literal["hindi", "hinglish", "english"] = lang_style or (
            "hindi" if use_hindi else "hinglish"
        )
        is_hindi = style == "hindi"
        paragraphs = [p for p in current_content.split("\n\n") if p.strip()]
        if not paragraphs:
            paragraphs = [current_content] if current_content.strip() else []

        # Map each annotation to its paragraph index (process bottom-up when inserting)
        para_spans: list[tuple[int, int]] = []
        cursor = 0
        for idx, p in enumerate(paragraphs):
            found = current_content.find(p, cursor)
            if found == -1:
                found = cursor
            para_spans.append((found, found + len(p)))
            cursor = found + len(p)

        def _locate_para_idx(ann: sqlite3.Row) -> int:
            s_off = int(ann["start_offset"])
            quote = self.language.normalize_nfc(ann["selected_quote"])
            for idx, (p_start, p_end) in enumerate(para_spans):
                if p_start <= s_off < p_end:
                    return idx
            for idx, p in enumerate(paragraphs):
                if quote in p:
                    return idx
            return max(0, len(paragraphs) - 1)

        # Group operations by paragraph index so multiple annotations stay ordered cleanly
        ops_by_para: dict[int, list[sqlite3.Row]] = {}
        for ann in annotations:
            p_idx = _locate_para_idx(ann)
            ops_by_para.setdefault(p_idx, []).append(ann)

        summary_parts: list[str] = []
        new_paragraphs: list[str] = []

        for idx, para in enumerate(paragraphs):
            working_para = para
            follow_paragraphs: list[str] = []
            for ann in ops_by_para.get(idx, []):
                intent = ann["intent"]
                quote = self.language.normalize_nfc(ann["selected_quote"])
                note = self.language.normalize_nfc(ann["note_text"]).strip()
                ann_audio_id = ann["audio_id"]
                short_aid = ann_audio_id[:8] if ann_audio_id else ""

                if intent == "correct_fact":
                    if note:
                        if quote in working_para:
                            working_para = working_para.replace(quote, note, 1)
                        else:
                            working_para = f"{working_para} ({note})"
                        summary_parts.append(f"Corrected fact near '{quote[:32]}'")
                    else:
                        # INV-8: Audio-only feedback under local NEVER fabricates transcript words
                        if style == "hindi":
                            follow_paragraphs.append(
                                f"अंश '{quote}' के लिए आवाज़ सुधार टिप्पणी (Audio #{short_aid}) संलग्न है; लिखित विवरण या ट्रांसक्रिप्शन की प्रतीक्षा है।"
                            )
                        elif style == "english":
                            follow_paragraphs.append(
                                f"Voice correction note (Audio #{short_aid}) is attached for passage '{quote}'; awaiting written detail or transcription."
                            )
                        else:
                            follow_paragraphs.append(
                                f"Ansh '{quote}' ke liye aawaz sudhar tippani (Audio #{short_aid}) sanlagn hai; likhit vivaran ya transcription ka intezar hai."
                            )
                        summary_parts.append(
                            f"Recorded audio-only fact note (#{short_aid}) for '{quote[:28]}'"
                        )
                elif intent in ("expand", "add_detail"):
                    if note:
                        expanded_sentence = _ensure_sentence_end(note, use_hindi=is_hindi)
                        if style == "hindi":
                            follow_paragraphs.append(
                                f"'{quote}' की याद को आगे बढ़ाते हुए, {expanded_sentence}"
                            )
                        elif style == "english":
                            follow_paragraphs.append(
                                f"Expanding on the memory of '{quote}', {expanded_sentence}"
                            )
                        else:
                            follow_paragraphs.append(
                                f"'{quote}' ki yaad ko aage badhate hue, {expanded_sentence}"
                            )
                        if ann_audio_id:
                            summary_parts.append(
                                f"Expanded '{quote[:28]}' with text+audio (#{short_aid})"
                            )
                        else:
                            summary_parts.append(f"Expanded '{quote[:28]}'")
                    else:
                        if style == "hindi":
                            follow_paragraphs.append(
                                f"'{quote}' के विस्तार के लिए आपकी आवाज़ टिप्पणी (Audio #{short_aid}) सुरक्षित है; कैप्शन या लाइव ट्रांसक्रिप्शन जुड़ने पर इसके शब्द अध्याय में शामिल किए जाएंगे।"
                            )
                        elif style == "english":
                            follow_paragraphs.append(
                                f"Your voice expansion note (Audio #{short_aid}) for '{quote}' is safely stored; its words will be woven into the chapter once a caption or live transcription is added."
                            )
                        else:
                            follow_paragraphs.append(
                                f"'{quote}' ke vistar ke liye aapki aawaz tippani (Audio #{short_aid}) surakshit hai; caption ya live transcription judne par iske shabd adhyay mein shamil kiye jayenge."
                            )
                        summary_parts.append(
                            f"Attached audio-only expansion note (#{short_aid}) for '{quote[:28]}'"
                        )
                elif intent == "change_tone":
                    if note:
                        tone_line = _ensure_sentence_end(note, use_hindi=is_hindi)
                        if style == "hindi":
                            follow_paragraphs.append(
                                f"इस प्रसंग के भाव को सहेजते हुए: {tone_line}"
                            )
                        elif style == "english":
                            follow_paragraphs.append(
                                f"Refining the tone of this passage: {tone_line}"
                            )
                        else:
                            follow_paragraphs.append(
                                f"Is prasang ke bhaav ko sahejte hue: {tone_line}"
                            )
                        summary_parts.append(f"Refined tone around '{quote[:28]}'")
                    else:
                        if style == "hindi":
                            follow_paragraphs.append(
                                f"'{quote}' के भाव-परिवर्तन हेतु आवाज़ टिप्पणी (Audio #{short_aid}) संलग्न है।"
                            )
                        elif style == "english":
                            follow_paragraphs.append(
                                f"Voice note for tone refinement (Audio #{short_aid}) is attached for '{quote}'."
                            )
                        else:
                            follow_paragraphs.append(
                                f"'{quote}' ke bhaav-parivartan hetu aawaz tippani (Audio #{short_aid}) sanlagn hai."
                            )
                        summary_parts.append(f"Attached audio tone note (#{short_aid})")
                elif intent == "praise":
                    if note:
                        praise_line = _ensure_sentence_end(note, use_hindi=is_hindi)
                        follow_paragraphs.append(praise_line)
                    elif ann_audio_id:
                        if style == "hindi":
                            follow_paragraphs.append(
                                f"'{quote}' पर आपकी सराहना की आवाज़ टिप्पणी (Audio #{short_aid}) सहेजी गई है।"
                            )
                        elif style == "english":
                            follow_paragraphs.append(
                                f"Your appreciative voice note (Audio #{short_aid}) on '{quote}' has been preserved."
                            )
                        else:
                            follow_paragraphs.append(
                                f"'{quote}' par aapki sarahna ki aawaz tippani (Audio #{short_aid}) saheji gayi hai."
                            )
                    summary_parts.append(f"Preserved cherished passage '{quote[:28]}'")

            new_paragraphs.append(working_para)
            new_paragraphs.extend(follow_paragraphs)

        if custom_instruction and custom_instruction.strip():
            clean_inst = _ensure_sentence_end(
                self.language.normalize_nfc(custom_instruction.strip()),
                use_hindi=is_hindi,
            )
            if style == "hindi":
                new_paragraphs.append(f"अध्याय में जुड़ा नया विवरण: {clean_inst}")
            elif style == "english":
                new_paragraphs.append(f"New detail added to the chapter: {clean_inst}")
            else:
                new_paragraphs.append(f"Adhyay mein juda naya vivaran: {clean_inst}")
            summary_parts.append("Applied custom expansion instruction")

        if audio_id:
            short_req_aid = audio_id[:8]
            if style == "hindi":
                new_paragraphs.append(
                    f"अतिरिक्त आवाज़ प्रतिक्रिया (Audio #{short_req_aid}) अध्याय के साथ सुरक्षित की गई है।"
                )
            elif style == "english":
                new_paragraphs.append(
                    f"Additional voice feedback (Audio #{short_req_aid}) has been saved with this chapter."
                )
            else:
                new_paragraphs.append(
                    f"Atirikt aawaz pratikriya (Audio #{short_req_aid}) adhyay ke saath surakshit ki gayi hai."
                )
            summary_parts.append(f"Attached chapter audio note (#{short_req_aid})")

        combined = _strip_markdown_syntax("\n\n".join(new_paragraphs))
        # Guarantee revision actually differs if praise-only without note was applied
        if combined == current_content and annotations:
            if style == "hindi":
                note_suffix = "इस अध्याय की यादें विशेष रूप से सहेजी गई हैं।"
            elif style == "english":
                note_suffix = "The memories in this chapter have been specially preserved."
            else:
                note_suffix = "Is adhyay ki yaadein vishesh roop se saheji gayi hain."
            combined = _strip_markdown_syntax(f"{combined}\n\n{note_suffix}")

        change_summary = "; ".join(summary_parts) if summary_parts else "Expanded chapter"
        return self.language.normalize_nfc(combined), change_summary

    def _reconcile_story_entries_dp5(
        self,
        conn: sqlite3.Connection,
        *,
        chapter_id: str,
        profile_id: str,
        new_revision_id: str,
        correct_fact_annotations: list[sqlite3.Row],
        now: str,
    ) -> None:
        """DP-5: Reconcile linked story_entries and story_fts on correct_fact expansions."""
        if not correct_fact_annotations:
            return

        entries = conn.execute(
            """
            SELECT *
            FROM story_entries
            WHERE chapter_id = ? AND profile_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (chapter_id, profile_id),
        ).fetchall()
        if not entries:
            return

        for ann in correct_fact_annotations:
            quote = self.language.normalize_nfc(ann["selected_quote"])
            note = self.language.normalize_nfc(ann["note_text"]).strip()
            ann_audio_id = ann["audio_id"]

            # Match entries containing quote directly, else fallback to token overlap / first linked entry
            matched_entries = [
                row
                for row in entries
                if quote
                and (
                    quote in self.language.normalize_nfc(row["narrative_text"])
                    or quote in self.language.normalize_nfc(row["title"])
                )
            ]
            if not matched_entries:
                quote_tokens = self._alias_set(quote)
                best_row = None
                best_overlap = 0
                for row in entries:
                    row_tokens = set(row["search_aliases"].casefold().split())
                    overlap = len(quote_tokens & row_tokens)
                    if overlap > best_overlap:
                        best_overlap = overlap
                        best_row = row
                matched_entries = [best_row] if best_row is not None else [entries[0]]

            note_years = sorted({int(m.group(1)) for m in _YEAR_RE.finditer(note)})

            for row in matched_entries:
                cur_narrative = self.language.normalize_nfc(row["narrative_text"])
                cur_title = self.language.normalize_nfc(row["title"])
                new_year_start = row["year_start"]
                new_year_end = row["year_end"]

                if note:
                    if quote and quote in cur_narrative:
                        new_narrative = cur_narrative.replace(quote, note, 1)
                    else:
                        new_narrative = f"{cur_narrative} ({note})"
                    if quote and quote in cur_title:
                        new_title = cur_title.replace(quote, note, 1)
                    else:
                        new_title = cur_title
                    if note_years:
                        new_year_start = note_years[0]
                        new_year_end = note_years[-1] if len(note_years) > 1 else note_years[0]
                else:
                    short_aid = ann_audio_id[:8] if ann_audio_id else "audio"
                    new_narrative = (
                        f"{cur_narrative} [Audio correction attached: #{short_aid}]"
                    )
                    new_title = cur_title

                new_aliases = self.language.build_search_aliases(f"{new_title} {new_narrative}")
                conn.execute(
                    """
                    UPDATE story_entries
                    SET title = ?,
                        narrative_text = ?,
                        search_aliases = ?,
                        year_start = ?,
                        year_end = ?,
                        reconciled_revision_id = ?,
                        updated_at = ?
                    WHERE id = ? AND profile_id = ?
                    """,
                    (
                        new_title,
                        new_narrative,
                        new_aliases,
                        new_year_start,
                        new_year_end,
                        new_revision_id,
                        now,
                        row["id"],
                        profile_id,
                    ),
                )
                self._upsert_story_fts(
                    conn,
                    entry_id=row["id"],
                    profile_id=profile_id,
                    title=new_title,
                    narrative_text=new_narrative,
                    search_aliases=new_aliases,
                )

    def _stage_expand_provenance_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        batch: TranscriptWriteBatchProtocol,
        profile_id: str,
        chapter_id: str,
        base_revision_id: str,
        new_revision_id: str,
        base_content: str,
        new_content: str,
        selected_anns: list[sqlite3.Row],
        ann_transcripts: dict[str, str],
        committed_audio_logs: list[TranscriptLogOut],
        expand_log: TranscriptLogOut,
        custom_instruction: str | None,
        payload_audio_id: str | None,
        change_summary: str,
        now: str,
    ) -> None:
        base_paras = self._split_paragraphs_nfc(base_content)
        new_paras = self._split_paragraphs_nfc(new_content)

        tx_log_by_ann_id: dict[str, TranscriptLogOut] = {}
        req_audio_tx_log: TranscriptLogOut | None = None
        for tl in committed_audio_logs:
            if tl.annotation_id is not None:
                tx_log_by_ann_id.setdefault(tl.annotation_id, tl)
            elif payload_audio_id is not None and tl.audio_id == payload_audio_id:
                req_audio_tx_log = tl

        base_prov_rows = conn.execute(
            """
            SELECT *
            FROM provenance_links
            WHERE profile_id = ?
              AND target_id = ?
              AND target_type IN ('chapter_revision', 'chapter_paragraph')
            ORDER BY COALESCE(target_sub_index, -1) ASC, created_at ASC, id ASC
            """,
            (profile_id, base_revision_id),
        ).fetchall()

        base_para_links: dict[int, list[dict[str, Any]]] = {}
        seen_rev_keys: set[tuple[Any, ...]] = set()
        for row in base_prov_rows:
            if row["target_type"] == "chapter_revision":
                r_key = (
                    row["source_kind"],
                    row["session_id"],
                    row["turn_id"],
                    row["annotation_id"],
                    row["transcript_log_id"],
                    row["audio_id"],
                )
                if r_key in seen_rev_keys:
                    continue
                seen_rev_keys.add(r_key)
                batch.stage_provenance_in_tx(
                    conn,
                    profile_id=profile_id,
                    target_type="chapter_revision",
                    target_id=new_revision_id,
                    source_kind=row["source_kind"],
                    target_excerpt=row["target_excerpt"],
                    session_id=row["session_id"],
                    turn_id=row["turn_id"],
                    annotation_id=row["annotation_id"],
                    transcript_log_id=row["transcript_log_id"],
                    audio_id=row["audio_id"],
                    source_quote=row["source_quote"],
                    source_timestamp=row["source_timestamp"],
                    source_timestamp_ms=row["source_timestamp_ms"],
                    confidence=float(row["confidence"]),
                    created_at=now,
                )
            elif row["target_type"] == "chapter_paragraph" and row["target_sub_index"] is not None:
                sub_idx = int(row["target_sub_index"])
                base_para_links.setdefault(sub_idx, []).append(
                    {
                        "session_id": row["session_id"],
                        "turn_id": row["turn_id"],
                        "annotation_id": row["annotation_id"],
                        "transcript_log_id": row["transcript_log_id"],
                        "audio_id": row["audio_id"],
                        "source_kind": row["source_kind"],
                        "source_quote": row["source_quote"],
                        "source_timestamp": row["source_timestamp"],
                        "source_timestamp_ms": row["source_timestamp_ms"],
                        "confidence": float(row["confidence"]),
                    }
                )

        if not base_para_links and base_paras:
            base_para_links = self._synthesize_legacy_para_sources(
                conn,
                profile_id=profile_id,
                chapter_id=chapter_id,
                paras=base_paras,
            )

        # Stage revision-level links for expand log, applied annotations, and chapter audio STT
        expand_rev_key = (
            "transcript_log",
            None,
            None,
            expand_log.annotation_id,
            expand_log.id,
            payload_audio_id,
        )
        if expand_rev_key not in seen_rev_keys:
            seen_rev_keys.add(expand_rev_key)
            batch.stage_provenance_in_tx(
                conn,
                profile_id=profile_id,
                target_type="chapter_revision",
                target_id=new_revision_id,
                source_kind="transcript_log",
                target_excerpt=change_summary[:160],
                session_id=None,
                annotation_id=expand_log.annotation_id,
                transcript_log_id=expand_log.id,
                audio_id=payload_audio_id,
                source_quote=expand_log.raw_text[:280],
                source_timestamp=expand_log.created_at,
                source_timestamp_ms=expand_log.timestamp_ms,
                created_at=now,
            )

        for ann in selected_anns:
            ann_tx = tx_log_by_ann_id.get(ann["id"])
            tl_ref = ann_tx.id if ann_tx is not None else expand_log.id
            ts_ref = ann_tx.created_at if ann_tx is not None else expand_log.created_at
            ts_ms_ref = ann_tx.timestamp_ms if ann_tx is not None else expand_log.timestamp_ms
            q_ref = (
                self.language.normalize_nfc(ann["note_text"]).strip()
                or ann_transcripts.get(ann["id"], "")
                or self.language.normalize_nfc(ann["selected_quote"])
            )[:280]
            a_key = ("annotation", None, None, ann["id"], tl_ref, ann["audio_id"])
            if a_key not in seen_rev_keys:
                seen_rev_keys.add(a_key)
                batch.stage_provenance_in_tx(
                    conn,
                    profile_id=profile_id,
                    target_type="chapter_revision",
                    target_id=new_revision_id,
                    source_kind="annotation",
                    target_excerpt=self.language.normalize_nfc(ann["selected_quote"])[:160],
                    session_id=None,
                    annotation_id=ann["id"],
                    transcript_log_id=tl_ref,
                    audio_id=ann["audio_id"],
                    source_quote=q_ref,
                    source_timestamp=ts_ref,
                    source_timestamp_ms=ts_ms_ref,
                    created_at=now,
                )

        if req_audio_tx_log is not None:
            ra_key = ("audio", None, None, None, req_audio_tx_log.id, payload_audio_id)
            if ra_key not in seen_rev_keys:
                seen_rev_keys.add(ra_key)
                batch.stage_provenance_in_tx(
                    conn,
                    profile_id=profile_id,
                    target_type="chapter_revision",
                    target_id=new_revision_id,
                    source_kind="audio",
                    target_excerpt=req_audio_tx_log.raw_text[:160],
                    session_id=None,
                    transcript_log_id=req_audio_tx_log.id,
                    audio_id=payload_audio_id,
                    source_quote=req_audio_tx_log.raw_text[:280],
                    source_timestamp=req_audio_tx_log.created_at,
                    source_timestamp_ms=req_audio_tx_log.timestamp_ms,
                    created_at=now,
                )

        # Locate each selected annotation's base paragraph index (matching _expand_locally)
        base_spans: list[tuple[int, int]] = []
        cursor = 0
        for p in base_paras:
            found = base_content.find(p, cursor)
            if found == -1:
                found = cursor
            base_spans.append((found, found + len(p)))
            cursor = found + len(p)

        ann_to_base_idx: dict[str, int] = {}
        anns_by_base_idx: dict[int, list[sqlite3.Row]] = {}
        for ann in selected_anns:
            s_off = int(ann["start_offset"])
            quote = self.language.normalize_nfc(ann["selected_quote"])
            located: int | None = None
            for b_idx, (p_start, p_end) in enumerate(base_spans):
                if p_start <= s_off < p_end:
                    located = b_idx
                    break
            if located is None:
                for b_idx, p_text in enumerate(base_paras):
                    if quote and quote in p_text:
                        located = b_idx
                        break
            if located is None and base_paras:
                located = len(base_paras) - 1
            if located is not None:
                ann_to_base_idx[ann["id"]] = located
                anns_by_base_idx.setdefault(located, []).append(ann)

        alignment = self._align_paragraphs(base_paras, new_paras)

        # Track positional context for inserted follow_paragraphs (after last aligned base_idx)
        anchor_base_for_new: dict[int, int | None] = {}
        last_b_idx: int | None = None
        for n_idx in range(len(new_paras)):
            if n_idx in alignment:
                last_b_idx = alignment[n_idx]
                anchor_base_for_new[n_idx] = last_b_idx
            else:
                anchor_base_for_new[n_idx] = last_b_idx

        attached_ann_ids: set[str] = set()
        new_idx_by_base_idx: dict[int, int] = {b: n for n, b in alignment.items()}

        def _stage_para_link(
            n_idx: int,
            n_para: str,
            seen_keys: set[tuple[Any, ...]],
            *,
            source_kind: str,
            session_id: str | None = None,
            turn_id: str | None = None,
            annotation_id: str | None = None,
            transcript_log_id: str | None = None,
            audio_id: str | None = None,
            source_quote: str = "",
            source_timestamp: str | None = None,
            source_timestamp_ms: int | None = None,
            confidence: float = 1.0,
        ) -> None:
            key = (source_kind, session_id, turn_id, annotation_id, transcript_log_id, audio_id)
            if key in seen_keys:
                return
            seen_keys.add(key)
            batch.stage_provenance_in_tx(
                conn,
                profile_id=profile_id,
                target_type="chapter_paragraph",
                target_id=new_revision_id,
                target_sub_index=n_idx,
                target_excerpt=n_para[:160],
                source_kind=source_kind,
                session_id=session_id,
                turn_id=turn_id,
                annotation_id=annotation_id,
                transcript_log_id=transcript_log_id,
                audio_id=audio_id,
                source_quote=source_quote[:280],
                source_timestamp=source_timestamp,
                source_timestamp_ms=source_timestamp_ms,
                confidence=confidence,
                created_at=now,
            )

        def _attach_ann_and_expand(
            n_idx: int, n_para: str, ann: sqlite3.Row, seen_keys: set[tuple[Any, ...]]
        ) -> None:
            attached_ann_ids.add(ann["id"])
            ann_tx = tx_log_by_ann_id.get(ann["id"])
            ann_quote = self.language.normalize_nfc(ann["selected_quote"])
            ann_note = self.language.normalize_nfc(ann["note_text"]).strip()
            ann_tx_txt = ann_transcripts.get(ann["id"], "")
            q_text = (ann_note or ann_tx_txt or ann_quote)[:280]
            if ann_tx is not None:
                _stage_para_link(
                    n_idx,
                    n_para,
                    seen_keys,
                    source_kind="annotation",
                    annotation_id=ann["id"],
                    transcript_log_id=ann_tx.id,
                    audio_id=ann["audio_id"],
                    source_quote=q_text,
                    source_timestamp=ann_tx.created_at,
                    source_timestamp_ms=ann_tx.timestamp_ms,
                )
            else:
                _stage_para_link(
                    n_idx,
                    n_para,
                    seen_keys,
                    source_kind="annotation",
                    annotation_id=ann["id"],
                    transcript_log_id=expand_log.id,
                    audio_id=ann["audio_id"],
                    source_quote=q_text,
                    source_timestamp=expand_log.created_at,
                    source_timestamp_ms=expand_log.timestamp_ms,
                )
            _stage_para_link(
                n_idx,
                n_para,
                seen_keys,
                source_kind="transcript_log",
                annotation_id=ann["id"],
                transcript_log_id=expand_log.id,
                audio_id=ann["audio_id"],
                source_quote=(expand_log.raw_text or change_summary)[:280],
                source_timestamp=expand_log.created_at,
                source_timestamp_ms=expand_log.timestamp_ms,
            )

        for n_idx, n_para in enumerate(new_paras):
            seen_keys: set[tuple[Any, ...]] = set()
            if n_idx in alignment:
                b_idx = alignment[n_idx]
                for src in base_para_links.get(b_idx, []):
                    _stage_para_link(
                        n_idx,
                        n_para,
                        seen_keys,
                        source_kind=src["source_kind"],
                        session_id=src["session_id"],
                        turn_id=src["turn_id"],
                        annotation_id=src["annotation_id"],
                        transcript_log_id=src["transcript_log_id"],
                        audio_id=src["audio_id"],
                        source_quote=src["source_quote"],
                        source_timestamp=src["source_timestamp"],
                        source_timestamp_ms=src["source_timestamp_ms"],
                        confidence=src["confidence"],
                    )
                base_changed = n_para != base_paras[b_idx]
                for ann in anns_by_base_idx.get(b_idx, []):
                    if base_changed or ann["intent"] == "correct_fact":
                        _attach_ann_and_expand(n_idx, n_para, ann, seen_keys)
                if req_audio_tx_log is not None and not self._is_template_intro(n_para):
                    if base_changed or (
                        payload_audio_id and payload_audio_id[:8] in n_para
                    ):
                        _stage_para_link(
                            n_idx,
                            n_para,
                            seen_keys,
                            source_kind="audio",
                            transcript_log_id=req_audio_tx_log.id,
                            audio_id=payload_audio_id,
                            source_quote=req_audio_tx_log.raw_text[:280],
                            source_timestamp=req_audio_tx_log.created_at,
                            source_timestamp_ms=req_audio_tx_log.timestamp_ms,
                        )
            else:
                if n_idx == 0 and self._is_template_intro(n_para):
                    continue
                # Newly inserted paragraph: match specific annotations, custom_instruction, or audio_id
                explicit_anns: list[sqlite3.Row] = []
                for ann in selected_anns:
                    a_quote = self.language.normalize_nfc(ann["selected_quote"])
                    a_note = self.language.normalize_nfc(ann["note_text"]).strip()
                    a_tx = ann_transcripts.get(ann["id"], "")
                    a_aid = ann["audio_id"]
                    if (
                        (a_aid and a_aid[:8] in n_para)
                        or (a_note and len(a_note) >= 4 and a_note in n_para)
                        or (a_tx and len(a_tx) >= 4 and a_tx in n_para)
                        or (a_quote and len(a_quote) >= 4 and a_quote in n_para)
                    ):
                        explicit_anns.append(ann)

                matches_req_audio = bool(
                    payload_audio_id
                    and (
                        payload_audio_id[:8] in n_para
                        or "Atirikt aawaz pratikriya" in n_para
                        or "Additional voice feedback" in n_para
                        or "अतिरिक्त आवाज़ प्रतिक्रिया" in n_para
                        or (
                            req_audio_tx_log is not None
                            and len(req_audio_tx_log.raw_text) >= 4
                            and self._paragraph_similarity(req_audio_tx_log.raw_text, n_para) >= 0.35
                        )
                    )
                )
                matches_custom_inst = bool(
                    custom_instruction
                    and (
                        custom_instruction in n_para
                        or "Adhyay mein juda naya vivaran" in n_para
                        or "New detail added to the chapter" in n_para
                        or "अध्याय में जुड़ा नया विवरण" in n_para
                        or self._paragraph_similarity(custom_instruction, n_para) >= 0.35
                    )
                )

                if explicit_anns:
                    for ann in explicit_anns:
                        _attach_ann_and_expand(n_idx, n_para, ann, seen_keys)
                elif not matches_req_audio and not matches_custom_inst:
                    pos_b = anchor_base_for_new.get(n_idx)
                    if pos_b is not None:
                        for ann in anns_by_base_idx.get(pos_b, []):
                            _attach_ann_and_expand(n_idx, n_para, ann, seen_keys)

                if matches_req_audio and payload_audio_id is not None:
                    _stage_para_link(
                        n_idx,
                        n_para,
                        seen_keys,
                        source_kind="audio",
                        transcript_log_id=(
                            req_audio_tx_log.id if req_audio_tx_log is not None else expand_log.id
                        ),
                        audio_id=payload_audio_id,
                        source_quote=(
                            req_audio_tx_log.raw_text
                            if req_audio_tx_log is not None
                            else (custom_instruction or n_para)
                        )[:280],
                        source_timestamp=(
                            req_audio_tx_log.created_at
                            if req_audio_tx_log is not None
                            else expand_log.created_at
                        ),
                        source_timestamp_ms=(
                            req_audio_tx_log.timestamp_ms
                            if req_audio_tx_log is not None
                            else expand_log.timestamp_ms
                        ),
                    )
                if matches_custom_inst or not seen_keys:
                    _stage_para_link(
                        n_idx,
                        n_para,
                        seen_keys,
                        source_kind="transcript_log",
                        transcript_log_id=expand_log.id,
                        audio_id=payload_audio_id,
                        source_quote=(custom_instruction or expand_log.raw_text or change_summary)[:280],
                        source_timestamp=expand_log.created_at,
                        source_timestamp_ms=expand_log.timestamp_ms,
                    )

        # Ensure every applied annotation is attached to at least one paragraph if an aligned target exists
        for ann in selected_anns:
            if ann["id"] in attached_ann_ids:
                continue
            b_idx = ann_to_base_idx.get(ann["id"])
            if b_idx is not None and b_idx in new_idx_by_base_idx:
                n_idx = new_idx_by_base_idx[b_idx]
                _attach_ann_and_expand(n_idx, new_paras[n_idx], ann, set())

    def expand_chapter(
        self,
        chapter_id: str,
        payload: ChapterExpandRequest,
        ephemeral_provider: ProviderName | None = None,
        ephemeral_api_key: str | None = None,
        ephemeral_model: str | None = None,
    ) -> ChapterDetailOut:
        custom_instruction = (
            self.language.normalize_nfc(payload.custom_instruction).strip()
            if payload.custom_instruction
            else None
        )

        # Phase 1: Read & validate ownership / inputs outside write lock (no DB write lock held across HTTP)
        with closing(get_connection(self.config.db_path)) as conn:
            chapter_row = conn.execute(
                "SELECT * FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if chapter_row is None:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )
            profile_id = chapter_row["profile_id"]
            profile_row = self._ensure_profile_row(conn, profile_id)

            if payload.expected_version is not None and payload.expected_version != int(
                chapter_row["current_version"]
            ):
                raise BiographerAppError(
                    409,
                    "VERSION_CONFLICT",
                    f"Expected version {payload.expected_version}, but current version is {chapter_row['current_version']}.",
                )

            base_rev = conn.execute(
                """
                SELECT *
                FROM chapter_revisions
                WHERE id = ? AND chapter_id = ? AND profile_id = ?
                """,
                (chapter_row["current_revision_id"], chapter_id, profile_id),
            ).fetchone()
            if base_rev is None:
                raise BiographerAppError(
                    404,
                    "REVISION_NOT_FOUND",
                    f"Current revision for chapter '{chapter_id}' was not found.",
                )

            # INV-2: Verify payload.audio_id belongs to chapter.profile_id
            req_audio_bytes: bytes | None = None
            req_audio_mime: str | None = None
            if payload.audio_id is not None:
                req_audio_bytes, req_audio_mime = self._load_audio_bytes_contained(
                    conn, payload.audio_id, profile_id
                )

            # INV-2: Verify payload.annotation_ids belong to chapter_id and profile_id
            selected_anns: list[sqlite3.Row] = []
            if payload.annotation_ids is not None:
                req_ann_ids = list(dict.fromkeys(payload.annotation_ids))
                if req_ann_ids:
                    placeholders = ",".join("?" for _ in req_ann_ids)
                    ann_rows = conn.execute(
                        f"""
                        SELECT *
                        FROM annotations
                        WHERE chapter_id = ?
                          AND profile_id = ?
                          AND id IN ({placeholders})
                        """,
                        (chapter_id, profile_id, *req_ann_ids),
                    ).fetchall()
                    if len(ann_rows) != len(req_ann_ids):
                        raise BiographerAppError(
                            404,
                            "ANNOTATION_NOT_FOUND",
                            "One or more annotation_ids were not found for this chapter.",
                        )
                    by_id = {r["id"]: r for r in ann_rows}
                    selected_anns = [by_id[aid] for aid in req_ann_ids]
            else:
                selected_anns = conn.execute(
                    """
                    SELECT *
                    FROM annotations
                    WHERE chapter_id = ? AND profile_id = ? AND status = 'pending'
                    ORDER BY start_offset ASC, created_at ASC, id ASC
                    """,
                    (chapter_id, profile_id),
                ).fetchall()

            # Defense-in-depth INV-2 check on annotation audio_ids
            ann_audios: list[tuple[str, str, bytes, str]] = []
            for ann in selected_anns:
                if ann["audio_id"] is not None:
                    a_bytes, a_mime = self._load_audio_bytes_contained(
                        conn, ann["audio_id"], profile_id
                    )
                    ann_audios.append((ann["id"], ann["audio_id"], a_bytes, a_mime))

        if not selected_anns and not custom_instruction and not payload.audio_id:
            raise BiographerAppError(
                422,
                "NOTHING_TO_EXPAND",
                "Provide pending annotations, custom_instruction, or audio_id to expand the chapter.",
            )

        current_content = self.language.normalize_nfc(base_rev["content"])
        base_version = int(chapter_row["current_version"])
        base_revision_id = chapter_row["current_revision_id"]

        target_lang = (
            payload.language_mode
            or profile_row["preferred_language"]
            or "hinglish"
        )
        lang_style = self._resolve_book_lang_style(
            target_lang, content=current_content
        )
        use_hindi = lang_style == "hindi"

        # Resolve provider precedence (INV-3 & INV-8): ephemeral -> request -> stored -> env -> local
        stored_settings = self.store.get_settings_with_secret(profile_id)
        provider: ProviderName = (
            ephemeral_provider
            or payload.provider
            or stored_settings.provider
            or "local"
        )

        engine_used = "local"
        ann_transcripts: dict[str, str] = {}
        stt_log_specs: list[dict[str, Any]] = []
        committed_audio_logs: list[TranscriptLogOut] = []

        if provider != "local":
            clean_ephemeral_key = (
                ephemeral_api_key.strip()
                if isinstance(ephemeral_api_key, str)
                and ephemeral_api_key.strip()
                and not is_masked_hint(ephemeral_api_key)
                else None
            )
            stored_key = (
                stored_settings.api_key
                if stored_settings.provider == provider
                else None
            )
            resolved_key = clean_ephemeral_key or stored_key or resolve_env_key(provider)
            if not resolved_key:
                raise BiographerAppError(
                    401,
                    "LLM_AUTH_ERROR",
                    f"Missing API key for live provider '{provider}'.",
                )
            clean_ephemeral_model = (
                ephemeral_model.strip()
                if isinstance(ephemeral_model, str) and ephemeral_model.strip()
                else None
            )
            clean_payload_model = (
                payload.model.strip()
                if isinstance(payload.model, str) and payload.model.strip()
                else None
            )
            clean_stored_model = (
                stored_settings.model.strip()
                if stored_settings.provider == provider
                and isinstance(stored_settings.model, str)
                and stored_settings.model.strip()
                else None
            )
            resolved_model = (
                clean_ephemeral_model
                or clean_payload_model
                or clean_stored_model
            )
            resolved_base_url = (
                stored_settings.base_url if stored_settings.provider == provider else None
            )

            audio_bytes_for_llm: bytes | None = None
            audio_mime_for_llm: str | None = None
            primary_audio_attr: tuple[str | None, str] | None = None
            if req_audio_bytes is not None:
                audio_bytes_for_llm, audio_mime_for_llm = req_audio_bytes, req_audio_mime
                extra_ann_audios = ann_audios
                assert payload.audio_id is not None
                primary_audio_attr = (None, payload.audio_id)
            elif ann_audios:
                audio_bytes_for_llm, audio_mime_for_llm = ann_audios[0][2], ann_audios[0][3]
                extra_ann_audios = ann_audios[1:]
                primary_audio_attr = (ann_audios[0][0], ann_audios[0][1])
            else:
                extra_ann_audios = []

            if provider == "anthropic" and (audio_bytes_for_llm is not None or extra_ann_audios):
                raise BiographerAppError(
                    422,
                    "UNSUPPORTED_AUDIO_PROVIDER",
                    "Anthropic does not support audio attachments or transcription.",
                )

            for ann_id, ann_audio_id, a_bytes, a_mime in extra_ann_audios:
                try:
                    tx = self.llm_client.transcribe_audio(
                        provider=provider,
                        api_key=resolved_key,
                        model=None if provider == "openai" else resolved_model,
                        audio_bytes=a_bytes,
                        audio_mime=a_mime,
                        language_hint=target_lang,
                        base_url=resolved_base_url,
                    )
                except BiographerAppError as exc:
                    if stt_log_specs:
                        self._persist_book_audio_transcribed_logs(
                            profile_id=profile_id,
                            chapter_id=chapter_id,
                            specs=stt_log_specs,
                            status="failed_expand",
                            error_code=exc.code,
                        )
                    raise
                except Exception as exc:
                    if stt_log_specs:
                        self._persist_book_audio_transcribed_logs(
                            profile_id=profile_id,
                            chapter_id=chapter_id,
                            specs=stt_log_specs,
                            status="failed_expand",
                            error_code="LLM_UPSTREAM_ERROR",
                        )
                    raise BiographerAppError(
                        502,
                        "LLM_UPSTREAM_ERROR",
                        redact_secrets(
                            f"Live provider '{provider}' failed: {exc}", [resolved_key]
                        ),
                    ) from exc
                tx_text = self.language.normalize_nfc(tx.text).strip()
                if tx_text:
                    ann_transcripts[ann_id] = tx_text
                    stt_log_specs.append(
                        {
                            "speaker": "user",
                            "source": tx.provider or provider,
                            "raw_text": tx_text,
                            "language": tx.language or target_lang or "auto",
                            "audio_id": ann_audio_id,
                            "annotation_id": ann_id,
                            "metadata": {
                                "provider": tx.provider or provider,
                                "model": tx.model or resolved_model,
                                "via": "transcribe_audio",
                                "role": "extra_annotation_audio",
                            },
                        }
                    )

            feedback_lines: list[str] = []
            for ann in selected_anns:
                note_part = ann["note_text"] or (
                    f"[Audio feedback #{ann['audio_id'][:8]}]" if ann["audio_id"] else ""
                )
                tx_text = ann_transcripts.get(ann["id"], "")
                if tx_text:
                    note_part = (
                        f"{note_part} (Audio transcript: {tx_text})"
                        if note_part
                        else tx_text
                    )
                feedback_lines.append(
                    f"- Intent={ann['intent']} | Passage='{ann['selected_quote']}' | Feedback={note_part}"
                )
            if custom_instruction:
                feedback_lines.append(f"- Custom instruction: {custom_instruction}")
            if payload.audio_id:
                feedback_lines.append(f"- Attached audio feedback: #{payload.audio_id[:8]}")

            script_desc = {
                "hindi": "Devanagari Hindi",
                "english": "warm, literary English",
                "hinglish": "warm Hinglish (Romanized Hindi+English)",
            }[lang_style]
            system_prompt = (
                f"You are an empathetic Hindi/Hinglish/English biographer editing chapter '{chapter_row['title']}'. "
                f"Return the complete updated chapter strictly as plain paragraphs separated by blank lines (no Markdown headings or bullets) in {script_desc}. "
                "Preserve unaffected passages verbatim whenever possible so surviving highlights remain intact, and apply all requested expansions or factual corrections faithfully."
            )
            user_prompt = (
                f"Current chapter prose (v{base_version}):\n\n{current_content}\n\n"
                f"Feedback to apply:\n" + "\n".join(feedback_lines)
            )

            try:
                result = self.llm_client.generate_reply(
                    provider=provider,
                    api_key=resolved_key,
                    model=resolved_model,
                    system_prompt=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                    audio_bytes=audio_bytes_for_llm,
                    audio_mime=audio_mime_for_llm,
                    base_url=resolved_base_url,
                )
            except BiographerAppError as exc:
                if stt_log_specs:
                    self._persist_book_audio_transcribed_logs(
                        profile_id=profile_id,
                        chapter_id=chapter_id,
                        specs=stt_log_specs,
                        status="failed_expand",
                        error_code=exc.code,
                    )
                raise
            except Exception as exc:
                if stt_log_specs:
                    self._persist_book_audio_transcribed_logs(
                        profile_id=profile_id,
                        chapter_id=chapter_id,
                        specs=stt_log_specs,
                        status="failed_expand",
                        error_code="LLM_UPSTREAM_ERROR",
                    )
                raise BiographerAppError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    redact_secrets(f"Live provider '{provider}' failed: {exc}", [resolved_key]),
                ) from exc

            primary_tx_text = self.language.normalize_nfc(
                result.transcript_text or ""
            ).strip()
            if primary_tx_text and primary_audio_attr is not None:
                p_ann_id, p_audio_id = primary_audio_attr
                if p_ann_id is not None:
                    ann_transcripts.setdefault(p_ann_id, primary_tx_text)
                stt_log_specs.append(
                    {
                        "speaker": "user",
                        "source": result.provider or provider,
                        "raw_text": primary_tx_text,
                        "language": target_lang or "auto",
                        "audio_id": p_audio_id,
                        "annotation_id": p_ann_id,
                        "metadata": {
                            "provider": result.provider or provider,
                            "model": result.model or resolved_model,
                            "via": "generate_reply",
                            "role": "chapter_audio" if p_ann_id is None else "primary_annotation_audio",
                        },
                    }
                )

            new_content = self.language.normalize_nfc(_strip_markdown_syntax(result.text))
            if not new_content:
                if stt_log_specs:
                    self._persist_book_audio_transcribed_logs(
                        profile_id=profile_id,
                        chapter_id=chapter_id,
                        specs=stt_log_specs,
                        status="failed_expand",
                        error_code="LLM_UPSTREAM_ERROR",
                    )
                raise BiographerAppError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    f"Live provider '{provider}' returned empty chapter content.",
                )

            if stt_log_specs:
                # Commit STT transcripts in their own tx before chapter_revision tx so 409 rollback never drops them
                committed_audio_logs = self._persist_book_audio_transcribed_logs(
                    profile_id=profile_id,
                    chapter_id=chapter_id,
                    specs=stt_log_specs,
                    status="transcribed",
                )

            change_summary = f"Expanded via {result.provider} ({result.model})"
            engine_used = f"{result.provider}:{result.model}"
        else:
            new_content, change_summary = self._expand_locally(
                current_content=current_content,
                annotations=selected_anns,
                custom_instruction=custom_instruction,
                audio_id=payload.audio_id,
                use_hindi=use_hindi,
                lang_style=lang_style,
            )

        # Phase 2: Atomic BEGIN IMMEDIATE persistence with 409 concurrency protection
        now = _utc_now()
        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                try:
                    with begin_immediate(conn):
                        live_ch = conn.execute(
                            "SELECT * FROM chapters WHERE id = ?",
                            (chapter_id,),
                        ).fetchone()
                        if live_ch is None:
                            raise BiographerAppError(
                                404,
                                "CHAPTER_NOT_FOUND",
                                f"Chapter '{chapter_id}' was not found.",
                            )

                        live_version = int(live_ch["current_version"])
                        if (
                            payload.expected_version is not None
                            and payload.expected_version != live_version
                        ) or live_ch["current_revision_id"] != base_revision_id:
                            raise BiographerAppError(
                                409,
                                "VERSION_CONFLICT",
                                f"Chapter revision conflict: current version is {live_version}, expected {payload.expected_version or base_version}.",
                            )

                        new_version = live_version + 1
                        new_rev_id = str(uuid.uuid4())
                        conn.execute(
                            """
                            INSERT INTO chapter_revisions (
                                id, chapter_id, profile_id, version, parent_revision_id,
                                content, change_summary, engine_used, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                new_rev_id,
                                chapter_id,
                                profile_id,
                                new_version,
                                base_revision_id,
                                new_content,
                                change_summary,
                                engine_used,
                                now,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE chapters
                            SET current_version = ?,
                                current_revision_id = ?,
                                updated_at = ?
                            WHERE id = ? AND profile_id = ?
                            """,
                            (new_version, new_rev_id, now, chapter_id, profile_id),
                        )

                        # Mark applied annotations
                        for ann in selected_anns:
                            conn.execute(
                                """
                                UPDATE annotations
                                SET status = 'applied', updated_at = ?
                                WHERE id = ? AND chapter_id = ? AND profile_id = ?
                                """,
                                (now, ann["id"], chapter_id, profile_id),
                            )

                        # DP-5: Reconcile linked story_entries & story_fts for correct_fact
                        correct_fact_anns = [
                            ann for ann in selected_anns if ann["intent"] == "correct_fact"
                        ]
                        self._reconcile_story_entries_dp5(
                            conn=conn,
                            chapter_id=chapter_id,
                            profile_id=profile_id,
                            new_revision_id=new_rev_id,
                            correct_fact_annotations=correct_fact_anns,
                            now=now,
                        )

                        # INV-5: Deterministically remap surviving pending annotations
                        self._remap_pending_annotations_in_tx(
                            conn=conn,
                            chapter_id=chapter_id,
                            profile_id=profile_id,
                            new_revision_id=new_rev_id,
                            new_content=new_content,
                            now=now,
                        )

                        expand_raw_text = (
                            custom_instruction
                            or "; ".join(
                                filter(
                                    None,
                                    [
                                        (
                                            self.language.normalize_nfc(a["note_text"]).strip()
                                            or ann_transcripts.get(a["id"], "")
                                            or self.language.normalize_nfc(a["selected_quote"])
                                        )
                                        for a in selected_anns
                                    ],
                                )
                            )
                            or change_summary
                        )
                        expand_log = batch.stage_in_tx(
                            conn,
                            profile_id=profile_id,
                            speaker="user",
                            source=provider if provider != "local" else "local",
                            event_type="book.expand",
                            raw_text=expand_raw_text,
                            session_id=None,
                            chapter_id=chapter_id,
                            is_final=True,
                            language=lang_style,
                            audio_id=payload.audio_id,
                            annotation_id=selected_anns[0]["id"] if len(selected_anns) == 1 else None,
                            metadata={
                                "base_revision_id": base_revision_id,
                                "new_revision_id": new_rev_id,
                                "base_version": live_version,
                                "new_version": new_version,
                                "engine_used": engine_used,
                                "annotation_ids": [a["id"] for a in selected_anns],
                                "custom_instruction": custom_instruction or "",
                            },
                            created_at=now,
                        )
                        self._stage_expand_provenance_in_tx(
                            conn,
                            batch=batch,
                            profile_id=profile_id,
                            chapter_id=chapter_id,
                            base_revision_id=base_revision_id,
                            new_revision_id=new_rev_id,
                            base_content=current_content,
                            new_content=new_content,
                            selected_anns=selected_anns,
                            ann_transcripts=ann_transcripts,
                            committed_audio_logs=committed_audio_logs,
                            expand_log=expand_log,
                            custom_instruction=custom_instruction,
                            payload_audio_id=payload.audio_id,
                            change_summary=change_summary,
                            now=now,
                        )

                        detail = self._load_chapter_detail_from_conn(conn, chapter_id)
                except sqlite3.IntegrityError as exc:
                    raise BiographerAppError(
                        409,
                        "VERSION_CONFLICT",
                        "Concurrent chapter revision collision detected.",
                    ) from exc
            batch.flush_after_commit()
            return detail

    def restore_revision(
        self, chapter_id: str, version: int, payload: ChapterRestoreRequest
    ) -> ChapterDetailOut:
        with closing(get_connection(self.config.db_path)) as conn:
            pre_ch = conn.execute(
                "SELECT profile_id FROM chapters WHERE id = ?",
                (chapter_id,),
            ).fetchone()
            if pre_ch is None:
                raise BiographerAppError(
                    404,
                    "CHAPTER_NOT_FOUND",
                    f"Chapter '{chapter_id}' was not found.",
                )
            profile_id: str = pre_ch["profile_id"]

        now = _utc_now()
        with self.transcript_logs.profile_write_guard(profile_id) as batch:
            with closing(get_connection(self.config.db_path)) as conn:
                try:
                    with begin_immediate(conn):
                        chapter_row = conn.execute(
                            "SELECT * FROM chapters WHERE id = ?",
                            (chapter_id,),
                        ).fetchone()
                        if chapter_row is None or chapter_row["profile_id"] != profile_id:
                            raise BiographerAppError(
                                404,
                                "CHAPTER_NOT_FOUND",
                                f"Chapter '{chapter_id}' was not found.",
                            )

                        target_rev = conn.execute(
                            """
                            SELECT *
                            FROM chapter_revisions
                            WHERE chapter_id = ? AND profile_id = ? AND version = ?
                            """,
                            (chapter_id, profile_id, version),
                        ).fetchone()
                        if target_rev is None:
                            raise BiographerAppError(
                                404,
                                "REVISION_NOT_FOUND",
                                f"Revision v{version} for chapter '{chapter_id}' was not found.",
                            )

                        current_version = int(chapter_row["current_version"])
                        if (
                            payload.expected_version is not None
                            and payload.expected_version != current_version
                        ):
                            raise BiographerAppError(
                                409,
                                "VERSION_CONFLICT",
                                f"Expected chapter version {payload.expected_version}, but current version is {current_version}.",
                            )

                        new_version = current_version + 1
                        new_rev_id = str(uuid.uuid4())
                        restored_content = self.language.normalize_nfc(target_rev["content"])
                        reason_clean = self.language.normalize_nfc(payload.reason).strip()
                        summary = f"Restored from v{version}" + (
                            f": {reason_clean}" if reason_clean else ""
                        )

                        conn.execute(
                            """
                            INSERT INTO chapter_revisions (
                                id, chapter_id, profile_id, version, parent_revision_id,
                                content, change_summary, engine_used, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                new_rev_id,
                                chapter_id,
                                profile_id,
                                new_version,
                                chapter_row["current_revision_id"],
                                restored_content,
                                summary,
                                target_rev["engine_used"],
                                now,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE chapters
                            SET current_version = ?,
                                current_revision_id = ?,
                                updated_at = ?
                            WHERE id = ? AND profile_id = ?
                            """,
                            (new_version, new_rev_id, now, chapter_id, profile_id),
                        )
                        self._remap_pending_annotations_in_tx(
                            conn=conn,
                            chapter_id=chapter_id,
                            profile_id=profile_id,
                            new_revision_id=new_rev_id,
                            new_content=restored_content,
                            now=now,
                        )

                        restore_lang = self.language.detect_script_mode(
                            restored_content or summary, "auto"
                        )
                        restore_log = batch.stage_in_tx(
                            conn,
                            profile_id=profile_id,
                            speaker="user",
                            source="api",
                            event_type="book.restore",
                            raw_text=summary,
                            session_id=None,
                            chapter_id=chapter_id,
                            is_final=True,
                            language=restore_lang,
                            metadata={
                                "restored_from_version": version,
                                "target_revision_id": target_rev["id"],
                                "new_revision_id": new_rev_id,
                                "new_version": new_version,
                                "reason": reason_clean,
                            },
                            created_at=now,
                        )
                        self._carry_forward_revision_provenance_in_tx(
                            conn,
                            batch=batch,
                            profile_id=profile_id,
                            chapter_id=chapter_id,
                            from_revision_id=target_rev["id"],
                            to_revision_id=new_rev_id,
                            from_content=restored_content,
                            to_content=restored_content,
                            now=now,
                        )
                        batch.stage_provenance_in_tx(
                            conn,
                            profile_id=profile_id,
                            target_type="chapter_revision",
                            target_id=new_rev_id,
                            source_kind="transcript_log",
                            target_excerpt=summary[:160],
                            session_id=None,
                            transcript_log_id=restore_log.id,
                            source_quote=summary[:280],
                            source_timestamp=restore_log.created_at,
                            source_timestamp_ms=restore_log.timestamp_ms,
                            created_at=now,
                        )
                        detail = self._load_chapter_detail_from_conn(conn, chapter_id)
                except sqlite3.IntegrityError as exc:
                    raise BiographerAppError(
                        409,
                        "VERSION_CONFLICT",
                        "Concurrent chapter restore collision detected.",
                    ) from exc
            batch.flush_after_commit()
            return detail

    def export_book(self, profile_id: str, fmt: str = "markdown") -> BookExportOut:
        clean_fmt = (fmt or "markdown").strip().lower()
        if clean_fmt not in ("markdown", "json"):
            raise BiographerAppError(
                422,
                "INVALID_EXPORT_FORMAT",
                f"Unsupported export format '{fmt}'. Expected 'markdown' or 'json'.",
            )

        with closing(get_connection(self.config.db_path)) as conn:
            profile_row = self._ensure_profile_row(conn, profile_id)
            ch_rows = conn.execute(
                """
                SELECT id
                FROM chapters
                WHERE profile_id = ?
                ORDER BY CASE era
                    WHEN 'bachpan' THEN 1
                    WHEN 'youth' THEN 2
                    WHEN 'career' THEN 3
                    WHEN 'family' THEN 4
                    WHEN 'milestones' THEN 5
                    ELSE 6
                END ASC,
                created_at ASC,
                id ASC
                """,
                (profile_id,),
            ).fetchall()
            chapter_details = [
                self._load_chapter_detail_from_conn(conn, row["id"]) for row in ch_rows
            ]
            tl_rows = conn.execute(
                """
                SELECT *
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
                (profile_id,),
            ).fetchall()
            timeline_entries = [self._row_to_story_entry(r) for r in tl_rows]

        profile_prov = self.transcript_logs.get_profile_provenance(profile_id)
        chapter_provs: list[ChapterProvenanceOut] = [
            self.transcript_logs.get_chapter_provenance(
                detail.chapter.id, version=detail.revision.version
            )
            for detail in chapter_details
        ]

        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", profile_row["display_name"]).strip("-")
        slug_name = safe_name.lower() if safe_name else profile_id[:8]

        if clean_fmt == "json":
            payload = {
                "profile": {
                    "id": profile_row["id"],
                    "display_name": redact_secrets(profile_row["display_name"]),
                    "preferred_language": profile_row["preferred_language"],
                    "bio_note": redact_secrets(profile_row["bio_note"]),
                },
                "chapters": [
                    _redact_json_strings(detail.model_dump(mode="json"))
                    for detail in chapter_details
                ],
                "timeline": [
                    _redact_json_strings(entry.model_dump(mode="json"))
                    for entry in timeline_entries
                ],
                "provenance": {
                    "summary": _redact_json_strings(profile_prov.model_dump(mode="json")),
                    "chapters": {
                        cp.chapter_id: _redact_json_strings(cp.model_dump(mode="json"))
                        for cp in chapter_provs
                    },
                },
            }
            content = unicodedata.normalize(
                "NFC", json.dumps(payload, ensure_ascii=False, indent=2)
            )
            return BookExportOut(
                profile_id=profile_id,
                format="json",
                filename=f"biographer-{slug_name}.json",
                content=content,
            )

        lines: list[str] = [
            f"# {redact_secrets(profile_row['display_name'])} — Life Story Book",
            "",
        ]
        if profile_row["bio_note"]:
            lines.extend(
                [redact_secrets(self.language.normalize_nfc(profile_row["bio_note"])), ""]
            )

        for detail in chapter_details:
            ch = detail.chapter
            rev = detail.revision
            lines.append(f"## {redact_secrets(ch.title)} (v{rev.version})")
            lines.append("")
            lines.append(redact_secrets(self.language.normalize_nfc(rev.content)))
            lines.append("")

        if timeline_entries:
            lines.append("## Chronological Timeline")
            lines.append("")
            for entry in timeline_entries:
                year_part = (
                    f"[{entry.year_start}] "
                    if entry.year_start is not None
                    else ""
                )
                lines.append(
                    redact_secrets(
                        f"- {year_part}({entry.era}) {entry.title}: {entry.narrative_text}"
                    )
                )
            lines.append("")

        lines.append("## Provenance & Source Logs")
        lines.append("")
        lines.append(
            f"- Profile Transcript Logs: {profile_prov.transcript_log_count} total "
            f"({profile_prov.final_log_count} final) | Provenance Links: {profile_prov.provenance_link_count}"
        )
        lines.append("")

        def _format_source_line(src: Any) -> str:
            parts: list[str] = [f"[{src.source_kind}]"]
            if src.session_number is not None:
                sess_label = f"Session {src.session_number}"
                if src.session_id:
                    sess_label += f" ({src.session_id})"
                parts.append(sess_label)
            elif src.session_id:
                parts.append(f"session={src.session_id}")
            if src.turn_index is not None:
                turn_label = f"Turn {src.turn_index}"
                if src.turn_id:
                    turn_label += f" ({src.turn_id})"
                parts.append(turn_label)
            elif src.turn_id:
                parts.append(f"turn={src.turn_id}")
            if src.annotation_id:
                parts.append(f"annotation={src.annotation_id}")
            if src.transcript_log_id:
                log_label = f"log={src.transcript_log_id}"
                if src.log_seq is not None:
                    log_label += f" (seq={src.log_seq})"
                parts.append(log_label)
            if src.audio_id:
                parts.append(f"audio={src.audio_id}")
            if src.source_timestamp:
                parts.append(f"UTC={src.source_timestamp}")
            quote_clean = redact_secrets(src.source_quote or "").replace("\n", " ").strip()
            if quote_clean:
                parts.append(f'quote="{quote_clean[:140]}"')
            return " | ".join(parts)

        for cp in chapter_provs:
            lines.append(f"### {redact_secrets(cp.chapter_title)} (v{cp.version})")
            lines.append("")
            for r_src in cp.revision_sources:
                lines.append(f"- Revision Source: {_format_source_line(r_src)}")
            for s_src in cp.story_entry_sources:
                lines.append(f"- Story Entry ({s_src.target_id}): {_format_source_line(s_src)}")
            for para in cp.paragraphs:
                if para.sources:
                    for p_src in para.sources:
                        lines.append(
                            f"- Paragraph {para.paragraph_index} "
                            f'("{redact_secrets(para.paragraph_excerpt[:80])}"): '
                            f"{_format_source_line(p_src)}"
                        )
                else:
                    lines.append(
                        f"- Paragraph {para.paragraph_index} "
                        f'("{redact_secrets(para.paragraph_excerpt[:80])}"): '
                        "No linked source (chapter intro)"
                    )
            lines.append("")

        md_content = unicodedata.normalize("NFC", redact_secrets("\n".join(lines)))
        return BookExportOut(
            profile_id=profile_id,
            format="markdown",
            filename=f"biographer-{slug_name}.md",
            content=md_content,
        )
