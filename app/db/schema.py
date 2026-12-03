"""Locked SQLite WAL + FTS5 schema and transaction helpers."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEVANAGARI_TOKENCHARS: str = "".join(
    [chr(c) for c in range(0x0900, 0x0904)]
    + [chr(c) for c in range(0x093A, 0x0950)]
    + [chr(c) for c in range(0x0951, 0x0958)]
    + [chr(c) for c in range(0x0962, 0x0964)]
)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS profiles (
        id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        preferred_language TEXT NOT NULL DEFAULT 'hinglish',
        bio_note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
        profile_id TEXT PRIMARY KEY REFERENCES profiles(id) ON DELETE CASCADE,
        provider TEXT NOT NULL DEFAULT 'local',
        model TEXT,
        api_key TEXT,
        key_hint TEXT,
        base_url TEXT,
        interaction_mode TEXT NOT NULL DEFAULT 'live_audio',
        live_model TEXT,
        live_voice TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audio_assets (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        storage_relpath TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        duration_ms INTEGER,
        sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audio_assets_profile ON audio_assets(profile_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        session_number INTEGER NOT NULL,
        title TEXT NOT NULL,
        language_mode TEXT NOT NULL DEFAULT 'hinglish',
        session_goal TEXT NOT NULL DEFAULT '',
        opening_hook TEXT NOT NULL DEFAULT '',
        target_thread_ids_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'active',
        paused_at TEXT,
        pause_summary TEXT NOT NULL DEFAULT '',
        active_thread_snapshot_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(profile_id, session_number)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sessions_profile ON sessions(profile_id, session_number)",
    """
    CREATE TABLE IF NOT EXISTS turns (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        turn_index INTEGER NOT NULL,
        role TEXT NOT NULL,
        text TEXT NOT NULL DEFAULT '',
        script_mode TEXT NOT NULL DEFAULT 'hinglish',
        affect_tag TEXT NOT NULL DEFAULT 'neutral_detail',
        audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
        transcript_status TEXT NOT NULL DEFAULT 'none',
        engine_used TEXT NOT NULL DEFAULT 'local',
        provider TEXT NOT NULL DEFAULT 'local',
        model TEXT,
        tts_hints_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        UNIQUE(session_id, turn_index)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, turn_index)",
    "CREATE INDEX IF NOT EXISTS idx_turns_profile ON turns(profile_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS memory_items (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        item_type TEXT NOT NULL,
        canonical_key TEXT NOT NULL,
        label TEXT NOT NULL,
        aliases_json TEXT NOT NULL DEFAULT '[]',
        era TEXT,
        emotional_valence TEXT NOT NULL DEFAULT 'neutral',
        mention_count INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'active',
        last_prompted_session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
        attributes_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(profile_id, item_type, canonical_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_profile_status ON memory_items(profile_id, status, item_type)",
    """
    CREATE TABLE IF NOT EXISTS chapters (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        slug TEXT NOT NULL,
        title TEXT NOT NULL,
        era TEXT NOT NULL DEFAULT 'reflections',
        current_version INTEGER NOT NULL DEFAULT 1,
        current_revision_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(profile_id, slug)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chapters_profile ON chapters(profile_id, era)",
    """
    CREATE TABLE IF NOT EXISTS chapter_revisions (
        id TEXT PRIMARY KEY,
        chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        version INTEGER NOT NULL,
        parent_revision_id TEXT REFERENCES chapter_revisions(id) ON DELETE SET NULL,
        content TEXT NOT NULL,
        change_summary TEXT NOT NULL DEFAULT '',
        engine_used TEXT NOT NULL DEFAULT 'local',
        created_at TEXT NOT NULL,
        UNIQUE(chapter_id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_revisions_chapter ON chapter_revisions(chapter_id, version)",
    """
    CREATE TABLE IF NOT EXISTS story_entries (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        chapter_id TEXT REFERENCES chapters(id) ON DELETE SET NULL,
        source_turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
        source_audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
        era TEXT NOT NULL DEFAULT 'reflections',
        year_start INTEGER,
        year_end INTEGER,
        title TEXT NOT NULL,
        narrative_text TEXT NOT NULL,
        search_aliases TEXT NOT NULL DEFAULT '',
        topic_tags_json TEXT NOT NULL DEFAULT '[]',
        people_tags_json TEXT NOT NULL DEFAULT '[]',
        place_tags_json TEXT NOT NULL DEFAULT '[]',
        reconciled_revision_id TEXT REFERENCES chapter_revisions(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_story_entries_profile_era ON story_entries(profile_id, era, year_start)",
    """
    CREATE TABLE IF NOT EXISTS annotations (
        id TEXT PRIMARY KEY,
        chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
        chapter_revision_id TEXT NOT NULL REFERENCES chapter_revisions(id) ON DELETE CASCADE,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        start_offset INTEGER NOT NULL,
        end_offset INTEGER NOT NULL,
        selected_quote TEXT NOT NULL,
        prefix_context TEXT NOT NULL DEFAULT '',
        suffix_context TEXT NOT NULL DEFAULT '',
        intent TEXT NOT NULL DEFAULT 'expand',
        note_text TEXT NOT NULL DEFAULT '',
        audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_annotations_chapter ON annotations(chapter_id, status)",
    f"""
    CREATE VIRTUAL TABLE IF NOT EXISTS story_fts USING fts5(
        entry_id UNINDEXED,
        profile_id UNINDEXED,
        title,
        narrative_text,
        search_aliases,
        tokenize="unicode61 tokenchars '{DEVANAGARI_TOKENCHARS}'"
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transcript_logs (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
        chapter_id TEXT REFERENCES chapters(id) ON DELETE SET NULL,
        seq INTEGER NOT NULL,
        session_seq INTEGER,
        created_at TEXT NOT NULL,
        timestamp_ms INTEGER NOT NULL,
        session_offset_ms INTEGER,
        speaker TEXT NOT NULL,
        source TEXT NOT NULL,
        event_type TEXT NOT NULL,
        is_final INTEGER NOT NULL DEFAULT 1,
        language TEXT NOT NULL DEFAULT 'hinglish',
        raw_text TEXT NOT NULL DEFAULT '',
        audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
        turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
        annotation_id TEXT REFERENCES annotations(id) ON DELETE SET NULL,
        response_id TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(profile_id, seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_transcript_logs_profile_seq ON transcript_logs(profile_id, seq)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_transcript_logs_session_seq ON transcript_logs(session_id, session_seq) WHERE session_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_transcript_logs_profile_ts ON transcript_logs(profile_id, timestamp_ms)",
    "CREATE INDEX IF NOT EXISTS idx_transcript_logs_chapter ON transcript_logs(chapter_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_transcript_logs_turn ON transcript_logs(turn_id)",
    """
    CREATE TABLE IF NOT EXISTS provenance_links (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        target_sub_index INTEGER,
        target_excerpt TEXT NOT NULL DEFAULT '',
        session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
        turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
        annotation_id TEXT REFERENCES annotations(id) ON DELETE SET NULL,
        transcript_log_id TEXT REFERENCES transcript_logs(id) ON DELETE SET NULL,
        audio_id TEXT REFERENCES audio_assets(id) ON DELETE SET NULL,
        source_kind TEXT NOT NULL,
        source_quote TEXT NOT NULL DEFAULT '',
        source_timestamp TEXT,
        source_timestamp_ms INTEGER,
        confidence REAL NOT NULL DEFAULT 1.0,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_prov_target ON provenance_links(profile_id, target_type, target_id, target_sub_index)",
    "CREATE INDEX IF NOT EXISTS idx_prov_session ON provenance_links(profile_id, session_id)",
    "CREATE INDEX IF NOT EXISTS idx_prov_log ON provenance_links(transcript_log_id)",
)


def get_connection(db_path: Path | str) -> sqlite3.Connection:
    """Open a configured SQLite connection with WAL, FKs, and busy_timeout=5000."""
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def begin_immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run an explicit BEGIN IMMEDIATE transaction with automatic COMMIT/ROLLBACK."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


_SETTINGS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("interaction_mode", "ALTER TABLE settings ADD COLUMN interaction_mode TEXT NOT NULL DEFAULT 'live_audio'"),
    ("live_model", "ALTER TABLE settings ADD COLUMN live_model TEXT"),
    ("live_voice", "ALTER TABLE settings ADD COLUMN live_voice TEXT"),
)

_SESSIONS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("paused_at", "ALTER TABLE sessions ADD COLUMN paused_at TEXT"),
    ("pause_summary", "ALTER TABLE sessions ADD COLUMN pause_summary TEXT NOT NULL DEFAULT ''"),
    ("active_thread_snapshot_json", "ALTER TABLE sessions ADD COLUMN active_thread_snapshot_json TEXT NOT NULL DEFAULT '{}'"),
)


def _apply_column_migrations(
    conn: sqlite3.Connection,
    table_name: str,
    migrations: tuple[tuple[str, str], ...],
) -> None:
    existing_cols = {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    for col_name, alter_sql in migrations:
        if col_name not in existing_cols:
            conn.execute(alter_sql)


def init_db(db_path: Path | str) -> None:
    """Initialize SQLite schema, idempotent column migrations, and FTS5 virtual table."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(path)
    try:
        with begin_immediate(conn):
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)
            _apply_column_migrations(conn, "settings", _SETTINGS_MIGRATIONS)
            _apply_column_migrations(conn, "sessions", _SESSIONS_MIGRATIONS)
    finally:
        conn.close()


def check_db_health(db_path: Path | str) -> tuple[bool, bool]:
    """Verify SQLite connectivity and FTS5 table availability."""
    conn = get_connection(db_path)
    try:
        conn.execute("SELECT 1").fetchone()
        fts_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='story_fts'"
        ).fetchone()
        return True, fts_row is not None
    finally:
        conn.close()
