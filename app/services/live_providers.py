"""Outbound realtime WebSocket provider transport and adapters (M1-live-providers)."""

from __future__ import annotations

import ssl
from collections.abc import Callable, Iterable
from typing import Any

from app.config import AppConfig
from app.schemas.api import BiographerAppError
from app.services.interfaces import LiveUpstreamConnection


class PcmResampler:
    """Stateful linear PCM16 mono resampler (e.g. 16kHz -> 24kHz) preserving boundary samples."""

    def __init__(self, src_rate: int = 16000, dst_rate: int = 24000) -> None:
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self._prev_sample: int | None = None
        self._remainder: bytes = b""

    def resample_pcm16_chunk(self, pcm_bytes: bytes) -> bytes:
        # [A-TEAM-STUB:M1] Implement stateful PCM16 linear interpolation with odd-byte carry
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "PcmResampler.resample_pcm16_chunk is not implemented yet.",
        )

    def reset(self) -> None:
        # [A-TEAM-STUB:M1] Reset resampler boundary carry state
        self._prev_sample = None
        self._remainder = b""


class WsprotoUpstreamConnection:
    """Async outbound WSS client connection built on stdlib asyncio + wsproto."""

    def __init__(
        self,
        *,
        idle_timeout: float = 60.0,
        extra_secrets: Iterable[str] = (),
    ) -> None:
        self.idle_timeout = idle_timeout
        self.extra_secrets = tuple(extra_secrets)

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        headers: dict[str, str],
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
        extra_secrets: Iterable[str] = (),
        stream_opener: Callable[..., Any] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> WsprotoUpstreamConnection:
        # [A-TEAM-STUB:M1] Implement wsproto TLS/TCP handshake, header auth, and RejectData scrubbing
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "WsprotoUpstreamConnection.connect is not implemented yet.",
        )

    async def send_json(self, payload: dict[str, Any]) -> None:
        # [A-TEAM-STUB:M1] Serialize and send JSON text WS frame under write lock
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "WsprotoUpstreamConnection.send_json is not implemented yet.",
        )

    async def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        # [A-TEAM-STUB:M1] Reassemble fragmented TextMessage frames, answer Ping->Pong, handle Close
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "WsprotoUpstreamConnection.recv_json is not implemented yet.",
        )

    async def close(self, code: int = 1000, reason: str = "") -> None:
        # [A-TEAM-STUB:M1] Gracefully close wsproto upstream socket
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "WsprotoUpstreamConnection.close is not implemented yet.",
        )


class DefaultLiveUpstreamTransport:
    """Default LiveUpstreamTransport backed by WsprotoUpstreamConnection."""

    def __init__(
        self,
        *,
        stream_opener: Callable[..., Any] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._stream_opener = stream_opener
        self._ssl_context = ssl_context

    async def connect(
        self,
        url: str,
        *,
        headers: dict[str, str],
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
        extra_secrets: Iterable[str] = (),
    ) -> LiveUpstreamConnection:
        # [A-TEAM-STUB:M1] Validate WSS URL and dial WsprotoUpstreamConnection
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "DefaultLiveUpstreamTransport.connect is not implemented yet.",
        )


class GeminiLiveAdapter:
    """Gemini Multimodal Live BidiGenerateContent adapter (16kHz PCM16 in / 24kHz out)."""

    def __init__(self, transport: Any, config: AppConfig) -> None:
        self.transport = transport
        self.config = config

    async def open_session(
        self,
        *,
        api_key: str,
        model: str | None = None,
        system_instruction: str = "",
        voice: str | None = None,
        base_url: str | None = None,
    ) -> LiveUpstreamConnection:
        # [A-TEAM-STUB:M1] Dial Gemini Live WSS with x-goog-api-key and wait for setupComplete
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "GeminiLiveAdapter.open_session is not implemented yet.",
        )

    async def send_audio(self, conn: LiveUpstreamConnection, pcm16_16k: bytes) -> None:
        # [A-TEAM-STUB:M1] Send realtimeInput.audio 16kHz PCM16 chunk
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "GeminiLiveAdapter.send_audio is not implemented yet.",
        )

    async def send_text(
        self,
        conn: LiveUpstreamConnection,
        text: str,
        *,
        turn_complete: bool = True,
    ) -> None:
        # [A-TEAM-STUB:M1] Send clientContent text turn (supporting turnComplete=False resume priming)
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "GeminiLiveAdapter.send_text is not implemented yet.",
        )

    def normalize_event(self, raw_event: dict[str, Any]) -> list[dict[str, Any]]:
        # [A-TEAM-STUB:M1] Normalize Gemini serverContent into canonical internal events
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "GeminiLiveAdapter.normalize_event is not implemented yet.",
        )


class OpenAIRealtimeAdapter:
    """OpenAI Realtime API adapter (16kHz->24kHz stateful resample in / 24kHz out)."""

    def __init__(self, transport: Any, config: AppConfig) -> None:
        self.transport = transport
        self.config = config
        self.resampler = PcmResampler(src_rate=16000, dst_rate=24000)

    async def open_session(
        self,
        *,
        api_key: str,
        model: str | None = None,
        instructions: str = "",
        voice: str | None = None,
        base_url: str | None = None,
    ) -> LiveUpstreamConnection:
        # [A-TEAM-STUB:M1] Dial OpenAI Realtime WSS with Bearer auth and send session.update
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "OpenAIRealtimeAdapter.open_session is not implemented yet.",
        )

    async def send_audio(self, conn: LiveUpstreamConnection, pcm16_16k: bytes) -> None:
        # [A-TEAM-STUB:M1] Resample 16kHz->24kHz and send input_audio_buffer.append
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "OpenAIRealtimeAdapter.send_audio is not implemented yet.",
        )

    async def send_text(
        self,
        conn: LiveUpstreamConnection,
        text: str,
        *,
        create_response: bool = True,
    ) -> None:
        # [A-TEAM-STUB:M1] Send conversation.item.create and optional response.create
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "OpenAIRealtimeAdapter.send_text is not implemented yet.",
        )

    async def cancel_response(self, conn: LiveUpstreamConnection) -> None:
        # [A-TEAM-STUB:M1] Send response.cancel when response_active is True
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "OpenAIRealtimeAdapter.cancel_response is not implemented yet.",
        )

    def normalize_event(self, raw_event: dict[str, Any]) -> list[dict[str, Any]]:
        # [A-TEAM-STUB:M1] Normalize OpenAI GA & Beta Realtime events into canonical events
        raise BiographerAppError(
            501,
            "STUB_NOT_IMPLEMENTED",
            "OpenAIRealtimeAdapter.normalize_event is not implemented yet.",
        )
