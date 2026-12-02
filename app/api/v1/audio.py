"""Audio upload and RFC 9110 Range streaming endpoints (M2-audio)."""

from __future__ import annotations

from fastapi import APIRouter, File, Form, Header, Request, UploadFile, status
from fastapi.responses import StreamingResponse

from app.schemas.api import AudioAssetOut

router = APIRouter(tags=["audio"])


@router.post("/audio", response_model=AudioAssetOut, status_code=status.HTTP_201_CREATED)
def upload_audio(
    request: Request,
    profile_id: str = Form(...),
    file: UploadFile = File(...),
    duration_ms: int | None = Form(default=None),
) -> AudioAssetOut:
    # [A-TEAM-STUB:M2-audio]
    raw = file.file.read()
    return request.app.state.container.audio.save_upload(
        profile_id=profile_id,
        filename=file.filename,
        content_type=file.content_type,
        data=raw,
        duration_ms=duration_ms,
    )


@router.get("/audio/{audio_id}/meta", response_model=AudioAssetOut)
def get_audio_meta(request: Request, audio_id: str) -> AudioAssetOut:
    # [A-TEAM-STUB:M2-audio]
    return request.app.state.container.audio.get_asset_meta(audio_id)


@router.get("/audio/{audio_id}")
def stream_audio(
    request: Request,
    audio_id: str,
    range_header: str | None = Header(default=None, alias="Range"),
) -> StreamingResponse:
    # [A-TEAM-STUB:M2-audio]
    status_code, headers, fp, start, length = (
        request.app.state.container.audio.open_range_stream(audio_id, range_header)
    )

    def _iter_chunks():
        try:
            fp.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fp.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            fp.close()

    return StreamingResponse(_iter_chunks(), status_code=status_code, headers=headers)
