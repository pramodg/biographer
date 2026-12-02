"""Memory graph and session-goal planning REST endpoints (M4-memory)."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response, status

from app.schemas.api import (
    MemoryItemCreate,
    MemoryItemOut,
    MemoryItemUpdate,
    MemoryListOut,
    SessionGoalPlanOut,
)

router = APIRouter(tags=["memory"])


@router.get("/profiles/{profile_id}/memory", response_model=MemoryListOut)
def list_memories(
    request: Request,
    profile_id: str,
    item_type: str | None = Query(default=None),
    item_status: str | None = Query(default=None, alias="status"),
) -> MemoryListOut:
    # [A-TEAM-STUB:M4-memory]
    items = request.app.state.container.memory.list_memories(
        profile_id=profile_id,
        item_type=item_type,
        status=item_status,
    )
    return MemoryListOut(items=items)


@router.post(
    "/profiles/{profile_id}/memory",
    response_model=MemoryItemOut,
    status_code=status.HTTP_201_CREATED,
)
def create_memory(
    request: Request, profile_id: str, payload: MemoryItemCreate
) -> MemoryItemOut:
    # [A-TEAM-STUB:M4-memory]
    return request.app.state.container.memory.create_memory(profile_id, payload)


@router.patch("/profiles/{profile_id}/memory/{item_id}", response_model=MemoryItemOut)
def update_memory(
    request: Request, profile_id: str, item_id: str, payload: MemoryItemUpdate
) -> MemoryItemOut:
    # [A-TEAM-STUB:M4-memory]
    return request.app.state.container.memory.update_memory(profile_id, item_id, payload)


@router.delete(
    "/profiles/{profile_id}/memory/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_memory(request: Request, profile_id: str, item_id: str) -> Response:
    # [A-TEAM-STUB:M4-memory]
    request.app.state.container.memory.delete_memory(profile_id, item_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/profiles/{profile_id}/next-session-preview", response_model=SessionGoalPlanOut)
def get_next_session_preview(request: Request, profile_id: str) -> SessionGoalPlanOut:
    # [A-TEAM-STUB:M4-memory]
    return request.app.state.container.memory.plan_next_session(profile_id)
