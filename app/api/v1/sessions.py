"""Interview session and turn REST endpoints (M5-biographer)."""

from __future__ import annotations

from fastapi import APIRouter, Header, Request, WebSocket, status

from app.schemas.api import (
    ProviderName,
    SessionCreate,
    SessionDetailOut,
    SessionListOut,
    SessionOut,
    SessionPauseOut,
    SessionPauseRequest,
    SessionResumeOut,
    SessionResumeRequest,
    TurnCreate,
    TurnPairOut,
)

router = APIRouter(tags=["sessions"])


@router.get("/profiles/{profile_id}/sessions", response_model=SessionListOut)
def list_sessions(request: Request, profile_id: str) -> SessionListOut:
    sessions = request.app.state.container.biographer.list_sessions(profile_id)
    return SessionListOut(sessions=sessions)


@router.post(
    "/profiles/{profile_id}/sessions",
    response_model=SessionOut,
    status_code=status.HTTP_201_CREATED,
)
def create_session(request: Request, profile_id: str, payload: SessionCreate) -> SessionOut:
    return request.app.state.container.biographer.create_session(profile_id, payload)


@router.get("/sessions/{session_id}", response_model=SessionDetailOut)
def get_session_detail(request: Request, session_id: str) -> SessionDetailOut:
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
    return request.app.state.container.biographer.submit_turn(
        session_id=session_id,
        payload=payload,
        ephemeral_provider=x_llm_provider,
        ephemeral_api_key=x_llm_api_key,
        ephemeral_model=x_llm_model,
    )


@router.post("/sessions/{session_id}/pause", response_model=SessionPauseOut)
def pause_session(
    request: Request,
    session_id: str,
    payload: SessionPauseRequest,
) -> SessionPauseOut:
    container = request.app.state.container
    pause_out = container.biographer.pause_session(session_id, payload)
    container.live_session.notify_session_paused(session_id, pause_out)
    return pause_out


@router.post("/sessions/{session_id}/resume", response_model=SessionResumeOut)
def resume_session(
    request: Request,
    session_id: str,
    payload: SessionResumeRequest,
) -> SessionResumeOut:
    return request.app.state.container.biographer.resume_session(session_id, payload)


@router.websocket("/sessions/{session_id}/live")
async def live_session_websocket(websocket: WebSocket, session_id: str) -> None:
    await websocket.app.state.container.live_session.handle_websocket(
        websocket, session_id
    )
