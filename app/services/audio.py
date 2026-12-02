"""Audio validation, atomic persistence, and RFC 9110 streaming service (M2-audio)."""

from __future__ import annotations

from typing import BinaryIO

from app.config import AppConfig
from app.schemas.api import AudioAssetOut, BiographerAppError


class AudioService:
    """Handles magic-byte validated audio uploads and Range streaming."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def save_upload(
        self,
        profile_id: str,
        filename: str | None,
        content_type: str | None,
        data: bytes,
        duration_ms: int | None = None,
    ) -> AudioAssetOut:
        # [A-TEAM-STUB:M2-audio]
        raise BiographerAppError(501, "STUB_M2", "AudioService.save_upload not implemented yet.")

    def get_asset_meta(self, audio_id: str) -> AudioAssetOut:
        # [A-TEAM-STUB:M2-audio]
        raise BiographerAppError(501, "STUB_M2", "AudioService.get_asset_meta not implemented yet.")

    def open_range_stream(
        self,
        audio_id: str,
        range_header: str | None,
    ) -> tuple[int, dict[str, str], BinaryIO, int, int]:
        # [A-TEAM-STUB:M2-audio]
        raise BiographerAppError(
            501, "STUB_M2", "AudioService.open_range_stream not implemented yet."
        )
