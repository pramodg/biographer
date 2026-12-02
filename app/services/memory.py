"""Cross-script memory graph and progressive session goal planner (M4-memory)."""

from __future__ import annotations

from app.config import AppConfig
from app.schemas.api import (
    AffectTag,
    BiographerAppError,
    MemoryItemCreate,
    MemoryItemOut,
    MemoryItemUpdate,
    SessionGoalPlanOut,
)
from app.services.interfaces import LanguageServiceProtocol


class MemoryService:
    """Manages profile-scoped memory entities, deduplication, and session goal rotation."""

    def __init__(
        self,
        config: AppConfig,
        language: LanguageServiceProtocol,
    ) -> None:
        self.config = config
        self.language = language

    def list_memories(
        self,
        profile_id: str,
        item_type: str | None = None,
        status: str | None = None,
    ) -> list[MemoryItemOut]:
        # [A-TEAM-STUB:M4-memory]
        raise BiographerAppError(
            501, "STUB_M4", "MemoryService.list_memories not implemented yet."
        )

    def create_memory(self, profile_id: str, payload: MemoryItemCreate) -> MemoryItemOut:
        # [A-TEAM-STUB:M4-memory]
        raise BiographerAppError(
            501, "STUB_M4", "MemoryService.create_memory not implemented yet."
        )

    def update_memory(
        self, profile_id: str, item_id: str, payload: MemoryItemUpdate
    ) -> MemoryItemOut:
        # [A-TEAM-STUB:M4-memory]
        raise BiographerAppError(
            501, "STUB_M4", "MemoryService.update_memory not implemented yet."
        )

    def delete_memory(self, profile_id: str, item_id: str) -> None:
        # [A-TEAM-STUB:M4-memory]
        raise BiographerAppError(
            501, "STUB_M4", "MemoryService.delete_memory not implemented yet."
        )

    def extract_and_upsert(
        self,
        profile_id: str,
        session_id: str,
        text: str,
        affect_tag: AffectTag,
    ) -> list[MemoryItemOut]:
        # [A-TEAM-STUB:M4-memory]
        raise BiographerAppError(
            501, "STUB_M4", "MemoryService.extract_and_upsert not implemented yet."
        )

    def plan_next_session(self, profile_id: str) -> SessionGoalPlanOut:
        # [A-TEAM-STUB:M4-memory]
        raise BiographerAppError(
            501, "STUB_M4", "MemoryService.plan_next_session not implemented yet."
        )
