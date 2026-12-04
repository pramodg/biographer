"""Locked Pydantic v2 API DTOs and standardized ErrorEnvelope."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

LanguageMode = Literal["hinglish", "hindi", "english", "auto"]
ProviderName = Literal["local", "gemini", "openai", "anthropic"]
AffectTag = Literal[
    "nostalgia_warm",
    "grief_loss",
    "struggle_conflict",
    "pride_milestone",
    "hesitant_skip",
    "neutral_detail",
]
MemoryItemType = Literal[
    "person",
    "place",
    "era",
    "theme",
    "sensory_cue",
    "open_thread",
    "style_pref",
]
MemoryStatus = Literal["active", "explored", "resolved", "deferred", "archived"]
LifeEra = Literal["bachpan", "youth", "career", "family", "milestones", "reflections"]
AnnotationIntent = Literal["expand", "correct_fact", "change_tone", "add_detail", "praise"]
AnnotationStatus = Literal["pending", "applied", "resolved", "dismissed"]
TranscriptStatus = Literal["none", "browser_caption", "transcribed", "user_edited"]
InteractionMode = Literal["live_audio", "text_fallback"]
SessionStatus = Literal["active", "paused", "completed"]


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Any = None


class ErrorEnvelope(BaseModel):
    error: ErrorDetail


class BiographerAppError(Exception):
    """Domain error mapped cleanly to HTTP status + ErrorEnvelope."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str
    db_ok: bool
    fts5_ok: bool


class ProfileCreate(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=120)
    preferred_language: LanguageMode = "hinglish"
    bio_note: str = Field(default="", max_length=1000)


class ProfileUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    preferred_language: LanguageMode | None = None
    bio_note: str | None = Field(default=None, max_length=1000)


class ProfileOut(BaseModel):
    id: str
    display_name: str
    preferred_language: LanguageMode
    bio_note: str
    created_at: str
    updated_at: str


class ProfileListOut(BaseModel):
    profiles: list[ProfileOut]


class SettingsUpdate(BaseModel):
    provider: ProviderName = "local"
    model: str | None = Field(default=None, max_length=160)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False
    base_url: str | None = Field(default=None, max_length=300)
    preferred_language: LanguageMode | None = None
    interaction_mode: InteractionMode | None = None
    live_model: str | None = Field(default=None, max_length=160)
    live_voice: str | None = Field(default=None, max_length=80)


class SettingsOut(BaseModel):
    profile_id: str
    provider: ProviderName
    model: str | None = None
    configured: bool
    key_hint: str | None = None
    preferred_language: LanguageMode = "hinglish"
    interaction_mode: InteractionMode = "live_audio"
    live_model: str | None = None
    live_voice: str | None = None
    updated_at: str


class AudioAssetOut(BaseModel):
    id: str
    profile_id: str
    mime_type: str
    size_bytes: int
    duration_ms: int | None = None
    sha256: str
    created_at: str
    playback_url: str


class MemoryItemCreate(BaseModel):
    item_type: MemoryItemType
    label: str = Field(..., min_length=1, max_length=240)
    canonical_key: str | None = Field(default=None, max_length=160)
    script_form: str | None = Field(default=None, max_length=40)
    era: LifeEra | None = None
    emotional_valence: str = Field(default="neutral", max_length=60)
    attributes: dict[str, Any] = Field(default_factory=dict)
    status: MemoryStatus = "active"


class MemoryItemUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=240)
    era: LifeEra | None = None
    emotional_valence: str | None = Field(default=None, max_length=60)
    status: MemoryStatus | None = None
    attributes: dict[str, Any] | None = None


class MemoryItemOut(BaseModel):
    id: str
    profile_id: str
    item_type: MemoryItemType
    canonical_key: str
    label: str
    aliases: list[str] = Field(default_factory=list)
    era: LifeEra | None = None
    emotional_valence: str
    mention_count: int
    status: MemoryStatus
    last_prompted_session_id: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class MemoryListOut(BaseModel):
    items: list[MemoryItemOut]


class SessionGoalPlanOut(BaseModel):
    profile_id: str
    session_number: int
    session_goal: str
    opening_hook: str
    target_thread_ids: list[str] = Field(default_factory=list)
    adaptive_suggestions: list[str] = Field(default_factory=list)
    skipped_deferred_count: int = 0
    unexplored_eras: list[LifeEra] = Field(default_factory=list)


class SessionCreate(BaseModel):
    language_mode: LanguageMode | None = None
    title: str | None = Field(default=None, max_length=200)
    focus_chapter_id: str | None = None
    focus_annotation_id: str | None = None


class TurnCreate(BaseModel):
    user_text: str = Field(default="", max_length=10000)
    audio_id: str | None = None
    transcript_status: TranscriptStatus | None = None
    language_mode: LanguageMode | None = None
    provider: ProviderName | None = None
    model: str | None = None

    @model_validator(mode="after")
    def validate_text_or_audio(self) -> TurnCreate:
        if not self.user_text.strip() and not self.audio_id:
            raise ValueError("Either user_text or audio_id must be provided.")
        return self


class TurnOut(BaseModel):
    id: str
    session_id: str
    profile_id: str
    turn_index: int
    role: Literal["user", "assistant"]
    text: str
    script_mode: str
    affect_tag: AffectTag
    audio_id: str | None = None
    transcript_status: TranscriptStatus
    engine_used: str
    provider: str
    model: str | None = None
    tts_hints: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class TurnPairOut(BaseModel):
    session_id: str
    user_turn: TurnOut
    assistant_turn: TurnOut
    extracted_memories: list[MemoryItemOut] = Field(default_factory=list)
    adaptive_suggestions: list[str] = Field(default_factory=list)
    session_goal: str


class SessionOut(BaseModel):
    id: str
    profile_id: str
    session_number: int
    title: str
    language_mode: LanguageMode
    session_goal: str
    opening_hook: str
    status: str
    paused_at: str | None = None
    pause_summary: str = ""
    active_thread_snapshot: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class SessionPauseRequest(BaseModel):
    profile_id: str = Field(..., min_length=1)
    draft_user_text: str | None = Field(default=None, max_length=10000)
    interrupted_assistant_text: str | None = Field(default=None, max_length=10000)
    reason: str | None = Field(default=None, max_length=240)


class SessionPauseOut(BaseModel):
    session: SessionOut
    pause_summary: str
    thread_snapshot: dict[str, Any] = Field(default_factory=dict)
    paused_at: str


class SessionResumeRequest(BaseModel):
    profile_id: str = Field(..., min_length=1)
    selected_thread: str | None = Field(default=None, max_length=240)


class SessionResumeOut(BaseModel):
    session: SessionOut
    resume_prompt: str
    resume_chips: list[str] = Field(default_factory=list)
    thread_snapshot: dict[str, Any] = Field(default_factory=dict)
    resume_turn: TurnOut | None = None
    was_paused: bool


class SessionDetailOut(BaseModel):
    session: SessionOut
    turns: list[TurnOut]
    adaptive_suggestions: list[str] = Field(default_factory=list)


class SessionListOut(BaseModel):
    sessions: list[SessionOut]


class BookCompileRequest(BaseModel):
    language_mode: LanguageMode | None = None
    session_ids: list[str] | None = None


class StoryEntryOut(BaseModel):
    id: str
    profile_id: str
    chapter_id: str | None = None
    source_turn_id: str | None = None
    source_audio_id: str | None = None
    era: LifeEra
    year_start: int | None = None
    year_end: int | None = None
    title: str
    narrative_text: str
    search_aliases: str = ""
    topic_tags: list[str] = Field(default_factory=list)
    people_tags: list[str] = Field(default_factory=list)
    place_tags: list[str] = Field(default_factory=list)
    reconciled_revision_id: str | None = None
    created_at: str
    updated_at: str


class AnnotationCreate(BaseModel):
    chapter_revision_id: str
    start_offset: int = Field(..., ge=0)
    end_offset: int = Field(..., gt=0)
    selected_quote: str = Field(..., min_length=1)
    prefix_context: str = ""
    suffix_context: str = ""
    intent: AnnotationIntent = "expand"
    note_text: str = Field(default="", max_length=4000)
    audio_id: str | None = None

    @model_validator(mode="after")
    def validate_offsets_and_feedback(self) -> AnnotationCreate:
        if self.end_offset <= self.start_offset:
            raise ValueError("end_offset must be strictly greater than start_offset.")
        if not self.note_text.strip() and not self.audio_id:
            raise ValueError("Annotation requires note_text or audio_id feedback.")
        return self


class AnnotationUpdate(BaseModel):
    status: AnnotationStatus | None = None
    note_text: str | None = Field(default=None, max_length=4000)
    intent: AnnotationIntent | None = None


class AnnotationOut(BaseModel):
    id: str
    chapter_id: str
    chapter_revision_id: str
    profile_id: str
    start_offset: int
    end_offset: int
    selected_quote: str
    prefix_context: str
    suffix_context: str
    intent: AnnotationIntent
    note_text: str
    audio_id: str | None = None
    status: AnnotationStatus
    created_at: str
    updated_at: str


class ChapterRevisionOut(BaseModel):
    id: str
    chapter_id: str
    version: int
    parent_revision_id: str | None = None
    content: str
    change_summary: str
    engine_used: str
    created_at: str


class ChapterSummaryOut(BaseModel):
    id: str
    profile_id: str
    slug: str
    title: str
    era: LifeEra
    current_version: int
    current_revision_id: str
    pending_annotations_count: int = 0
    updated_at: str


class ChapterDetailOut(BaseModel):
    chapter: ChapterSummaryOut
    revision: ChapterRevisionOut
    annotations: list[AnnotationOut] = Field(default_factory=list)
    story_entries: list[StoryEntryOut] = Field(default_factory=list)
    provenance_count: int = 0


class ChapterExpandRequest(BaseModel):
    expected_version: int | None = None
    annotation_ids: list[str] | None = None
    custom_instruction: str | None = Field(default=None, max_length=4000)
    audio_id: str | None = None
    language_mode: LanguageMode | None = None
    provider: ProviderName | None = None
    model: str | None = None


class ChapterRestoreRequest(BaseModel):
    expected_version: int | None = None
    reason: str = Field(default="", max_length=500)


class RevisionDiffOut(BaseModel):
    chapter_id: str
    from_version: int
    to_version: int
    unified_diff: list[str]
    added_lines: int
    removed_lines: int


class TimelineOut(BaseModel):
    profile_id: str
    entries: list[StoryEntryOut]


class SearchHitOut(BaseModel):
    entry: StoryEntryOut
    snippet: str
    rank: float


class SearchOut(BaseModel):
    profile_id: str
    query: str
    hits: list[SearchHitOut]


class BookCompileOut(BaseModel):
    profile_id: str
    chapters: list[ChapterSummaryOut]
    timeline_count: int


class BookExportOut(BaseModel):
    profile_id: str
    format: Literal["markdown", "json"]
    filename: str
    content: str


class TranscriptLogOut(BaseModel):
    id: str
    profile_id: str
    session_id: str | None = None
    chapter_id: str | None = None
    seq: int
    session_seq: int | None = None
    created_at: str
    timestamp_ms: int
    session_offset_ms: int | None = None
    speaker: Literal["user", "assistant", "system"]
    source: str
    event_type: str
    is_final: bool = True
    language: str = "hinglish"
    raw_text: str = ""
    audio_id: str | None = None
    turn_id: str | None = None
    annotation_id: str | None = None
    response_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class TranscriptLogListOut(BaseModel):
    profile_id: str
    session_id: str | None = None
    total_count: int = 0
    logs: list[TranscriptLogOut] = Field(default_factory=list)


class ProvenanceRecordOut(BaseModel):
    id: str
    profile_id: str
    target_type: str
    target_id: str
    target_sub_index: int | None = None
    target_excerpt: str = ""
    session_id: str | None = None
    session_number: int | None = None
    session_title: str | None = None
    turn_id: str | None = None
    turn_index: int | None = None
    annotation_id: str | None = None
    transcript_log_id: str | None = None
    log_seq: int | None = None
    session_offset_ms: int | None = None
    speaker: str | None = None
    source: str | None = None
    audio_id: str | None = None
    audio_playback_url: str | None = None
    source_kind: str
    source_quote: str = ""
    source_timestamp: str | None = None
    source_timestamp_ms: int | None = None
    confidence: float = 1.0
    created_at: str


class MemoryProvenanceOut(BaseModel):
    profile_id: str
    memory_item_id: str
    label: str
    item_type: MemoryItemType
    mention_count: int
    sources: list[ProvenanceRecordOut] = Field(default_factory=list)


class ParagraphProvenanceOut(BaseModel):
    paragraph_index: int
    paragraph_excerpt: str = ""
    sources: list[ProvenanceRecordOut] = Field(default_factory=list)


class ChapterProvenanceOut(BaseModel):
    profile_id: str
    chapter_id: str
    chapter_title: str
    revision_id: str
    version: int
    total_links: int = 0
    revision_sources: list[ProvenanceRecordOut] = Field(default_factory=list)
    story_entry_sources: list[ProvenanceRecordOut] = Field(default_factory=list)
    paragraphs: list[ParagraphProvenanceOut] = Field(default_factory=list)


class ProfileProvenanceSummaryOut(BaseModel):
    profile_id: str
    transcript_log_count: int = 0
    final_log_count: int = 0
    session_count: int = 0
    memory_item_count: int = 0
    memory_items_with_provenance: int = 0
    story_entry_count: int = 0
    story_entries_with_provenance: int = 0
    chapter_count: int = 0
    chapter_paragraphs_with_provenance: int = 0
    provenance_link_count: int = 0
    latest_log_timestamp: str | None = None
    latest_log_timestamp_ms: int | None = None
