"""Full-duplex WebSocket live conversation & barge-in orchestrator (M3-live-session)."""

from __future__ import annotations

from fastapi import WebSocket

from app.config import AppConfig
from app.schemas.api import SessionPauseOut
from app.services.interfaces import (
    AudioServiceProtocol,
    BiographerEngineProtocol,
    LanguageServiceProtocol,
    LiveUpstreamTransport,
    MemoryServiceProtocol,
    StoreProtocol,
)


class LiveSessionService:
    """Coordinates client WS frames, barge-in fencing, local PCM fallback, and cloud live adapters."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: StoreProtocol,
        audio: AudioServiceProtocol,
        language: LanguageServiceProtocol,
        memory: MemoryServiceProtocol,
        biographer: BiographerEngineProtocol,
        transport: LiveUpstreamTransport | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.audio = audio
        self.language = language
        self.memory = memory
        self.biographer = biographer
        self.transport = transport

    async def handle_websocket(self, websocket: WebSocket, session_id: str) -> None:
        # [A-TEAM-STUB:M3] Implement full-duplex WS lifecycle, auth, barge-in, local PCM, and cloud relay
        await websocket.accept()
        await websocket.close(code=1013, reason="Live session service not implemented yet.")

    def notify_session_paused(
        self, session_id: str, pause_out: SessionPauseOut
    ) -> None:
        # [A-TEAM-STUB:M3] Cancel active WS playback/upstream tasks when REST /pause fires
        _ = (session_id, pause_out)
