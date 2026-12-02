"""Profile-scoped SQLite persistence store (M1-storage)."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone

from app.config import (
    AppConfig,
    is_masked_hint,
    mask_secret,
    redact_secrets,
    resolve_env_key,
    validate_provider_url,
)
from app.db.schema import begin_immediate, get_connection
from app.schemas.api import (
    BiographerAppError,
    ProfileCreate,
    ProfileOut,
    ProfileUpdate,
    SettingsOut,
    SettingsUpdate,
)
from app.services.interfaces import StoredSettingsSecret


def _utc_now() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class SqliteStore:
    """SQLite persistence repository for profiles and BYOK settings."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> ProfileOut:
        return ProfileOut(
            id=row["id"],
            display_name=row["display_name"],
            preferred_language=row["preferred_language"],
            bio_note=row["bio_note"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_profile(self, payload: ProfileCreate) -> ProfileOut:
        display_name = payload.display_name.strip()
        if not display_name:
            raise BiographerAppError(
                422,
                "INVALID_DISPLAY_NAME",
                "Display name must not be empty or whitespace.",
            )

        profile_id = str(uuid.uuid4())
        now = _utc_now()
        with closing(get_connection(self.config.db_path)) as conn:
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO profiles (
                        id, display_name, preferred_language, bio_note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        profile_id,
                        display_name,
                        payload.preferred_language,
                        payload.bio_note,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO settings (
                        profile_id, provider, model, api_key, key_hint, base_url,
                        interaction_mode, live_model, live_voice, updated_at
                    ) VALUES (?, 'local', NULL, NULL, NULL, NULL, 'live_audio', NULL, NULL, ?)
                    """,
                    (profile_id, now),
                )
        return ProfileOut(
            id=profile_id,
            display_name=display_name,
            preferred_language=payload.preferred_language,
            bio_note=payload.bio_note,
            created_at=now,
            updated_at=now,
        )

    def list_profiles(self) -> list[ProfileOut]:
        with closing(get_connection(self.config.db_path)) as conn:
            rows = conn.execute(
                """
                SELECT id, display_name, preferred_language, bio_note, created_at, updated_at
                FROM profiles
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall()
            return [self._row_to_profile(row) for row in rows]

    def get_profile(self, profile_id: str) -> ProfileOut:
        with closing(get_connection(self.config.db_path)) as conn:
            row = conn.execute(
                """
                SELECT id, display_name, preferred_language, bio_note, created_at, updated_at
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
            return self._row_to_profile(row)

    def update_profile(self, profile_id: str, payload: ProfileUpdate) -> ProfileOut:
        cleaned_name: str | None = None
        if payload.display_name is not None:
            cleaned_name = payload.display_name.strip()
            if not cleaned_name:
                raise BiographerAppError(
                    422,
                    "INVALID_DISPLAY_NAME",
                    "Display name must not be empty or whitespace.",
                )

        now = _utc_now()
        with closing(get_connection(self.config.db_path)) as conn:
            with begin_immediate(conn):
                existing = conn.execute(
                    """
                    SELECT id, display_name, preferred_language, bio_note, created_at, updated_at
                    FROM profiles
                    WHERE id = ?
                    """,
                    (profile_id,),
                ).fetchone()
                if existing is None:
                    raise BiographerAppError(
                        404,
                        "PROFILE_NOT_FOUND",
                        f"Profile '{profile_id}' was not found.",
                    )

                new_name = cleaned_name if cleaned_name is not None else existing["display_name"]
                new_lang = (
                    payload.preferred_language
                    if payload.preferred_language is not None
                    else existing["preferred_language"]
                )
                new_bio = (
                    payload.bio_note if payload.bio_note is not None else existing["bio_note"]
                )
                conn.execute(
                    """
                    UPDATE profiles
                    SET display_name = ?, preferred_language = ?, bio_note = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_name, new_lang, new_bio, now, profile_id),
                )
                return ProfileOut(
                    id=existing["id"],
                    display_name=new_name,
                    preferred_language=new_lang,
                    bio_note=new_bio,
                    created_at=existing["created_at"],
                    updated_at=now,
                )

    def get_settings(self, profile_id: str) -> SettingsOut:
        with closing(get_connection(self.config.db_path)) as conn:
            row = conn.execute(
                """
                SELECT p.id AS profile_id,
                       p.preferred_language AS preferred_language,
                       p.updated_at AS profile_updated_at,
                       s.provider AS provider,
                       s.model AS model,
                       s.api_key AS api_key,
                       s.key_hint AS key_hint,
                       s.interaction_mode AS interaction_mode,
                       s.live_model AS live_model,
                       s.live_voice AS live_voice,
                       s.updated_at AS settings_updated_at
                FROM profiles p
                LEFT JOIN settings s ON s.profile_id = p.id
                WHERE p.id = ?
                """,
                (profile_id,),
            ).fetchone()
            if row is None:
                raise BiographerAppError(
                    404,
                    "PROFILE_NOT_FOUND",
                    f"Profile '{profile_id}' was not found.",
                )

            provider = row["provider"] or "local"
            configured = bool(
                provider != "local"
                and (row["api_key"] or resolve_env_key(provider))
            )
            return SettingsOut(
                profile_id=row["profile_id"],
                provider=provider,
                model=row["model"],
                configured=configured,
                key_hint=row["key_hint"],
                preferred_language=row["preferred_language"],
                interaction_mode=row["interaction_mode"] or "live_audio",
                live_model=row["live_model"],
                live_voice=row["live_voice"],
                updated_at=row["settings_updated_at"] or row["profile_updated_at"],
            )

    def get_settings_with_secret(self, profile_id: str) -> StoredSettingsSecret:
        with closing(get_connection(self.config.db_path)) as conn:
            row = conn.execute(
                """
                SELECT p.id AS profile_id,
                       p.updated_at AS profile_updated_at,
                       s.provider AS provider,
                       s.model AS model,
                       s.api_key AS api_key,
                       s.key_hint AS key_hint,
                       s.base_url AS base_url,
                       s.interaction_mode AS interaction_mode,
                       s.live_model AS live_model,
                       s.live_voice AS live_voice,
                       s.updated_at AS settings_updated_at
                FROM profiles p
                LEFT JOIN settings s ON s.profile_id = p.id
                WHERE p.id = ?
                """,
                (profile_id,),
            ).fetchone()
            if row is None:
                raise BiographerAppError(
                    404,
                    "PROFILE_NOT_FOUND",
                    f"Profile '{profile_id}' was not found.",
                )

            return StoredSettingsSecret(
                profile_id=row["profile_id"],
                provider=row["provider"] or "local",
                model=row["model"],
                api_key=row["api_key"],
                key_hint=row["key_hint"],
                base_url=row["base_url"],
                updated_at=row["settings_updated_at"] or row["profile_updated_at"],
                interaction_mode=row["interaction_mode"] or "live_audio",
                live_model=row["live_model"],
                live_voice=row["live_voice"],
            )

    def update_settings(self, profile_id: str, payload: SettingsUpdate) -> SettingsOut:
        extra_secrets = (payload.api_key,) if payload.api_key else ()
        validated_base_url: str | None = None
        base_url_provided = "base_url" in payload.model_fields_set
        if base_url_provided and payload.base_url is not None and payload.base_url.strip():
            try:
                validated_base_url = validate_provider_url(
                    payload.base_url,
                    self.config.allowed_provider_hosts,
                )
            except ValueError as exc:
                raise BiographerAppError(
                    422,
                    "INVALID_BASE_URL",
                    redact_secrets(str(exc), extra_secrets),
                ) from None

        now = _utc_now()
        with closing(get_connection(self.config.db_path)) as conn:
            with begin_immediate(conn):
                row = conn.execute(
                    """
                    SELECT p.id AS profile_id,
                           p.preferred_language AS preferred_language,
                           s.model AS existing_model,
                           s.api_key AS existing_api_key,
                           s.key_hint AS existing_key_hint,
                           s.base_url AS existing_base_url,
                           s.interaction_mode AS existing_interaction_mode,
                           s.live_model AS existing_live_model,
                           s.live_voice AS existing_live_voice
                    FROM profiles p
                    LEFT JOIN settings s ON s.profile_id = p.id
                    WHERE p.id = ?
                    """,
                    (profile_id,),
                ).fetchone()
                if row is None:
                    raise BiographerAppError(
                        404,
                        "PROFILE_NOT_FOUND",
                        f"Profile '{profile_id}' was not found.",
                    )

                if "model" in payload.model_fields_set:
                    new_model = payload.model.strip() if payload.model else None
                    if new_model == "":
                        new_model = None
                else:
                    new_model = row["existing_model"]

                if base_url_provided:
                    new_base_url = validated_base_url
                else:
                    new_base_url = row["existing_base_url"]

                if (
                    "interaction_mode" in payload.model_fields_set
                    and payload.interaction_mode is not None
                ):
                    new_interaction_mode = payload.interaction_mode
                else:
                    new_interaction_mode = row["existing_interaction_mode"] or "live_audio"

                if "live_model" in payload.model_fields_set:
                    new_live_model = payload.live_model.strip() if payload.live_model else None
                    if new_live_model == "":
                        new_live_model = None
                else:
                    new_live_model = row["existing_live_model"]

                if "live_voice" in payload.model_fields_set:
                    new_live_voice = payload.live_voice.strip() if payload.live_voice else None
                    if new_live_voice == "":
                        new_live_voice = None
                else:
                    new_live_voice = row["existing_live_voice"]

                if payload.clear_api_key:
                    new_api_key = None
                    new_key_hint = None
                elif (
                    payload.api_key is not None
                    and payload.api_key.strip() != ""
                    and not is_masked_hint(payload.api_key)
                ):
                    cleaned_key = payload.api_key.strip()
                    new_api_key = cleaned_key
                    new_key_hint = mask_secret(cleaned_key)
                else:
                    new_api_key = row["existing_api_key"]
                    new_key_hint = row["existing_key_hint"]

                conn.execute(
                    """
                    INSERT INTO settings (
                        profile_id, provider, model, api_key, key_hint, base_url,
                        interaction_mode, live_model, live_voice, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id) DO UPDATE SET
                        provider = excluded.provider,
                        model = excluded.model,
                        api_key = excluded.api_key,
                        key_hint = excluded.key_hint,
                        base_url = excluded.base_url,
                        interaction_mode = excluded.interaction_mode,
                        live_model = excluded.live_model,
                        live_voice = excluded.live_voice,
                        updated_at = excluded.updated_at
                    """,
                    (
                        profile_id,
                        payload.provider,
                        new_model,
                        new_api_key,
                        new_key_hint,
                        new_base_url,
                        new_interaction_mode,
                        new_live_model,
                        new_live_voice,
                        now,
                    ),
                )

                new_lang = row["preferred_language"]
                if payload.preferred_language is not None:
                    new_lang = payload.preferred_language
                    conn.execute(
                        """
                        UPDATE profiles
                        SET preferred_language = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (new_lang, now, profile_id),
                    )

                configured = bool(
                    payload.provider != "local"
                    and (new_api_key or resolve_env_key(payload.provider))
                )
                return SettingsOut(
                    profile_id=profile_id,
                    provider=payload.provider,
                    model=new_model,
                    configured=configured,
                    key_hint=new_key_hint,
                    preferred_language=new_lang,
                    interaction_mode=new_interaction_mode,
                    live_model=new_live_model,
                    live_voice=new_live_voice,
                    updated_at=now,
                )
