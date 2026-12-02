"""Header-authenticated outbound LLM provider adapters (M3-language)."""

from __future__ import annotations

import urllib.request

from app.config import AppConfig
from app.schemas.api import BiographerAppError, ProviderName
from app.services.interfaces import HttpTransport, ProviderResult, TranscriptionResult


class LLMProviderClient:
    """Adapter for Gemini v1beta, OpenAI, and Anthropic REST endpoints."""

    def __init__(
        self,
        config: AppConfig,
        transport: HttpTransport | None = None,
    ) -> None:
        self.config = config
        self.transport: HttpTransport = transport or urllib.request.urlopen

    def generate_reply(
        self,
        *,
        provider: ProviderName,
        api_key: str,
        model: str | None,
        system_prompt: str,
        messages: list[dict[str, str]],
        audio_bytes: bytes | None = None,
        audio_mime: str | None = None,
        base_url: str | None = None,
    ) -> ProviderResult:
        # [A-TEAM-STUB:M3-language]
        raise BiographerAppError(
            501, "STUB_M3", "LLMProviderClient.generate_reply not implemented yet."
        )

    def transcribe_audio(
        self,
        *,
        provider: ProviderName,
        api_key: str,
        model: str | None,
        audio_bytes: bytes,
        audio_mime: str,
        language_hint: str | None = None,
        base_url: str | None = None,
    ) -> TranscriptionResult:
        # [A-TEAM-STUB:M3-language]
        raise BiographerAppError(
            501, "STUB_M3", "LLMProviderClient.transcribe_audio not implemented yet."
        )
