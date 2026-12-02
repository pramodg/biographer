"""Conversational Hinglish & Hindi biographer orchestration engine (M5-biographer)."""

from __future__ import annotations

from app.config import AppConfig
from app.schemas.api import (
    BiographerAppError,
    ProviderName,
    SessionCreate,
    SessionDetailOut,
    SessionOut,
    TurnCreate,
    TurnPairOut,
)
from app.services.interfaces import (
    AudioServiceProtocol,
    LanguageServiceProtocol,
    LLMProviderClientProtocol,
    MemoryServiceProtocol,
    StoreProtocol,
)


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
    ) -> None:
        self.config = config
        self.store = store
        self.audio = audio
        self.language = language
        self.llm_client = llm_client
        self.memory = memory

    def create_session(self, profile_id: str, payload: SessionCreate) -> SessionOut:
        # [A-TEAM-STUB:M5-biographer]
        raise BiographerAppError(
            501, "STUB_M5", "BiographerEngine.create_session not implemented yet."
        )

    def list_sessions(self, profile_id: str) -> list[SessionOut]:
        # [A-TEAM-STUB:M5-biographer]
        raise BiographerAppError(
            501, "STUB_M5", "BiographerEngine.list_sessions not implemented yet."
        )

    def get_session_detail(self, session_id: str) -> SessionDetailOut:
        # [A-TEAM-STUB:M5-biographer]
        raise BiographerAppError(
            501, "STUB_M5", "BiographerEngine.get_session_detail not implemented yet."
        )

    def submit_turn(
        self,
        session_id: str,
        payload: TurnCreate,
        ephemeral_provider: ProviderName | None = None,
        ephemeral_api_key: str | None = None,
        ephemeral_model: str | None = None,
    ) -> TurnPairOut:
        # [A-TEAM-STUB:M5-biographer]
        raise BiographerAppError(
            501, "STUB_M5", "BiographerEngine.submit_turn not implemented yet."
        )
