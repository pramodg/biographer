"""Profile REST endpoints (M1-storage)."""

from __future__ import annotations

from fastapi import APIRouter, Request, status

from app.schemas.api import ProfileCreate, ProfileListOut, ProfileOut, ProfileUpdate

router = APIRouter(tags=["profiles"])


@router.get("/profiles", response_model=ProfileListOut)
def list_profiles(request: Request) -> ProfileListOut:
    # [A-TEAM-STUB:M1-storage]
    profiles = request.app.state.container.store.list_profiles()
    return ProfileListOut(profiles=profiles)


@router.post("/profiles", response_model=ProfileOut, status_code=status.HTTP_201_CREATED)
def create_profile(request: Request, payload: ProfileCreate) -> ProfileOut:
    # [A-TEAM-STUB:M1-storage]
    return request.app.state.container.store.create_profile(payload)


@router.get("/profiles/{profile_id}", response_model=ProfileOut)
def get_profile(request: Request, profile_id: str) -> ProfileOut:
    # [A-TEAM-STUB:M1-storage]
    return request.app.state.container.store.get_profile(profile_id)


@router.patch("/profiles/{profile_id}", response_model=ProfileOut)
def update_profile(request: Request, profile_id: str, payload: ProfileUpdate) -> ProfileOut:
    # [A-TEAM-STUB:M1-storage]
    return request.app.state.container.store.update_profile(profile_id, payload)
