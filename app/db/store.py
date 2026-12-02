"""Profile-scoped SQLite persistence store (M1-storage)."""

from __future__ import annotations

from app.config import AppConfig
from app.schemas.api import (
    BiographerAppError,
    ProfileCreate,
    ProfileOut,
    ProfileUpdate,
    SettingsOut,
    SettingsUpdate,
)
from app.services.interfaces import StoredSettingsSecret


class SqliteStore:
    """SQLite persistence repository for profiles and BYOK settings."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def create_profile(self, payload: ProfileCreate) -> ProfileOut:
        # [A-TEAM-STUB:M1-storage]
        raise BiographerAppError(501, "STUB_M1", "SqliteStore.create_profile not implemented yet.")

    def list_profiles(self) -> list[ProfileOut]:
        # [A-TEAM-STUB:M1-storage]
        raise BiographerAppError(501, "STUB_M1", "SqliteStore.list_profiles not implemented yet.")

    def get_profile(self, profile_id: str) -> ProfileOut:
        # [A-TEAM-STUB:M1-storage]
        raise BiographerAppError(501, "STUB_M1", "SqliteStore.get_profile not implemented yet.")

    def update_profile(self, profile_id: str, payload: ProfileUpdate) -> ProfileOut:
        # [A-TEAM-STUB:M1-storage]
        raise BiographerAppError(501, "STUB_M1", "SqliteStore.update_profile not implemented yet.")

    def get_settings(self, profile_id: str) -> SettingsOut:
        # [A-TEAM-STUB:M1-storage]
        raise BiographerAppError(501, "STUB_M1", "SqliteStore.get_settings not implemented yet.")

    def get_settings_with_secret(self, profile_id: str) -> StoredSettingsSecret:
        # [A-TEAM-STUB:M1-storage]
        raise BiographerAppError(
            501, "STUB_M1", "SqliteStore.get_settings_with_secret not implemented yet."
        )

    def update_settings(self, profile_id: str, payload: SettingsUpdate) -> SettingsOut:
        # [A-TEAM-STUB:M1-storage]
        raise BiographerAppError(501, "STUB_M1", "SqliteStore.update_settings not implemented yet.")
