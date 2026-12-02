"""Interview session and turn REST endpoints (M5-biographer)."""

from __future__ import annotations

from fastapi import APIRouter, Header, Request, status

from app.schemas.api import (
    ProviderName,
    SessionCreate,
    SessionDetailOut,
    SessionListOut,
    SessionOut,
    TurnCreate,
    TurnPairOut,
)

router = APIRouter(tags=["sessions"])


@router.get("/profiles/{profile_id}/sessions", response_model=SessionListOut)
def list_sessions(request: Request, profile_id: str) -> SessionListOut:
    # [A-TEAM-STUB:M5-biographer]
    sessions = request.app.state.container.biographer.list_sessions(profile_id)
    return SessionListOut(sessions=sessions)


@router.post(
    "/profiles/{profile_id}/sessions",
    response_model=SessionOut,
    status_code=status.HTTP_201_CREATED,
)
def create_session(request: Request, profile_id: str, payload: SessionCreate) -> SessionOut:
    # [A-TEAM-STUB:M5-biographer]
    return request.app.state.container.biographer.create_session(profile_id, payload)


@router.get("/sessions/{session_id}", response_model=SessionDetailOut)
def get_session_detail(request: Request, session_id: str) -> SessionDetailOut:
    # [A-TEAM-STUB:M5-biographer]
    return request.app.state.container.biographer.get_session_detail(session_id)


@router.post(
    "/sessions/{session_id}/turns",
    response_model=TurnPairOut,
    status_code=status.HTTP_201_CREATED,
)
def submit_turn(
    request: Request,
    session_id: str,
    payload: TurnCreate,
    x_llm_provider: ProviderName | None = Header(default=None, alias="X-LLM-Provider"),
    x_llm_api_key: str | None = Header(default=None, alias="X-LLM-Api-Key"),
    x_llm_model: str | None = Header(default=None, alias="X-LLM-Model"),
) -> TurnPairOut:
    # [A-TEAM-STUB:M5-biographer]
    return request.app.state.container.biographer.submit_turn(
        session_id=session_id,
        payload=payload,
        ephemeral_provider=x_llm_provider,
        ephemeral_api_key=x_llm_api_key,
        ephemeral_model=x_llm_model,
    )
