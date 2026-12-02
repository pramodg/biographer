"""Profile-scoped BYOK settings REST endpoints (M1-storage)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.schemas.api import SettingsOut, SettingsUpdate

router = APIRouter(tags=["settings"])


@router.get("/profiles/{profile_id}/settings", response_model=SettingsOut)
def get_settings(request: Request, profile_id: str) -> SettingsOut:
    # [A-TEAM-STUB:M1-storage]
    return request.app.state.container.store.get_settings(profile_id)


@router.put("/profiles/{profile_id}/settings", response_model=SettingsOut)
def update_settings(request: Request, profile_id: str, payload: SettingsUpdate) -> SettingsOut:
    # [A-TEAM-STUB:M1-storage]
    return request.app.state.container.store.update_settings(profile_id, payload)
