"""Locked WebSocket live audio wire-protocol DTOs and event builders."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from app.schemas.api import InteractionMode, LanguageMode, ProviderName

LiveAction = Literal["greeting", "resume", "listen"]


class LiveClientCapabilities(BaseModel):
    has_tts_voices: bool = False
    supports_audio_worklet: bool = True
    input_sample_rate: int = Field(default=16000, ge=8000, le=48000)
    output_sample_rate: int = Field(default=24000, ge=8000, le=48000)


class LiveSessionStartPayload(BaseModel):
    type: Literal["session.start"]
    profile_id: str = Field(..., min_length=1)
    action: LiveAction = "greeting"
    interaction_mode: InteractionMode | None = None
    language_mode: LanguageMode | None = None
    provider: ProviderName | None = None
    model: str | None = Field(default=None, max_length=160)
    voice: str | None = Field(default=None, max_length=80)
    ephemeral_api_key: str | None = Field(default=None, max_length=512)
    speak_recap_turn_id: str | None = Field(default=None, max_length=120)
    client_capabilities: LiveClientCapabilities = Field(
        default_factory=LiveClientCapabilities
    )


class LiveTextInputPayload(BaseModel):
    type: Literal["text.input"]
    text: str = Field(..., min_length=1, max_length=10000)
    language_mode: LanguageMode | None = None


class LiveUserTranscriptPayload(BaseModel):
    type: Literal["user.transcript"]
    text: str = Field(default="", max_length=10000)
    is_final: bool = True


class LiveInputCommitPayload(BaseModel):
    type: Literal["input.commit"]
    transcript_hint: str | None = Field(default=None, max_length=10000)
    language_mode: LanguageMode | None = None


class LiveSessionConfigPayload(BaseModel):
    type: Literal["session.config"]
    language_mode: LanguageMode | None = None
    has_tts_voices: bool | None = None

    @model_validator(mode="after")
    def validate_at_least_one_field(self) -> LiveSessionConfigPayload:
        if self.language_mode is None and self.has_tts_voices is None:
            raise ValueError(
                "At least one of language_mode or has_tts_voices must be provided"
            )
        return self


class LiveBargeInPayload(BaseModel):
    type: Literal["barge_in"]
    reason: str | None = Field(default=None, max_length=120)
    response_id: str | None = Field(default=None, max_length=120)


class LivePausePayload(BaseModel):
    type: Literal["session.pause"]
    profile_id: str | None = None
    draft_user_text: str | None = Field(default=None, max_length=10000)
    interrupted_assistant_text: str | None = Field(default=None, max_length=10000)
    reason: str | None = Field(default=None, max_length=240)


class LiveResumePayload(BaseModel):
    type: Literal["session.resume"]
    profile_id: str | None = None
    selected_thread: str | None = Field(default=None, max_length=240)


class LivePingPayload(BaseModel):
    type: Literal["ping"]
    ts: float | int | None = None


LiveClientEvent = Annotated[
    LiveSessionStartPayload
    | LiveSessionConfigPayload
    | LiveTextInputPayload
    | LiveUserTranscriptPayload
    | LiveInputCommitPayload
    | LiveBargeInPayload
    | LivePausePayload
    | LiveResumePayload
    | LivePingPayload,
    Field(discriminator="type"),
]

_LIVE_CLIENT_EVENT_ADAPTER: TypeAdapter[Any] = TypeAdapter(LiveClientEvent)


def parse_live_client_event(data: dict[str, Any]) -> Any:
    """Validate an incoming client JSON WS frame into a typed payload."""
    return _LIVE_CLIENT_EVENT_ADAPTER.validate_python(data)


def build_session_ready_event(
    *,
    session_id: str,
    profile_id: str,
    provider: str,
    model: str | None,
    interaction_mode: InteractionMode,
    language_mode: LanguageMode,
    status: str,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "type": "session.ready",
        "session_id": session_id,
        "profile_id": profile_id,
        "provider": provider,
        "model": model,
        "interaction_mode": interaction_mode,
        "language_mode": language_mode,
        "status": status,
        "capabilities": capabilities or {},
    }


def build_live_state_event(
    state: str,
    *,
    response_id: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "live.state", "state": state}
    if response_id is not None:
        payload["response_id"] = response_id
    if detail is not None:
        payload["detail"] = detail
    return payload


def build_audio_output_delta_event(
    *,
    response_id: str,
    data: str,
    sample_rate: int = 24000,
) -> dict[str, Any]:
    return {
        "type": "audio.output.delta",
        "response_id": response_id,
        "sample_rate": sample_rate,
        "data": data,
    }


def build_audio_output_done_event(*, response_id: str) -> dict[str, Any]:
    return {
        "type": "audio.output.done",
        "response_id": response_id,
    }


def build_assistant_speak_event(
    *,
    response_id: str,
    text: str,
    tts_hints: dict[str, Any] | None = None,
    turn_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "assistant.speak",
        "response_id": response_id,
        "text": text,
        "tts_hints": tts_hints or {},
    }
    if turn_id is not None:
        payload["turn_id"] = turn_id
    return payload


def build_user_transcript_event(
    *,
    text: str,
    is_final: bool = False,
    turn_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "user.transcript.done" if is_final else "user.transcript.delta",
        "text": text,
    }
    if turn_id is not None:
        payload["turn_id"] = turn_id
    return payload


def build_assistant_transcript_event(
    *,
    response_id: str,
    text: str,
    is_final: bool = False,
) -> dict[str, Any]:
    return {
        "type": "assistant.transcript.done" if is_final else "assistant.transcript.delta",
        "response_id": response_id,
        "text": text,
    }


def build_assistant_interrupted_event(
    *,
    response_id: str,
    reason: str = "barge_in",
) -> dict[str, Any]:
    return {
        "type": "assistant.interrupted",
        "response_id": response_id,
        "reason": reason,
    }


def build_turn_committed_event(turn_pair: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "turn.committed",
        "turn_pair": turn_pair,
    }


def build_session_paused_event(pause_out: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "session.paused",
        **pause_out,
    }


def build_session_resumed_event(resume_out: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "session.resumed",
        **resume_out,
    }


def build_error_event(
    *,
    code: str,
    message: str,
    details: Any = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "error",
        "code": code,
        "message": message,
    }
    if details is not None:
        payload["details"] = details
    return payload


def build_pong_event(ts: float | int | None = None) -> dict[str, Any]:
    return {"type": "pong", "ts": ts}
