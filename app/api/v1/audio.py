"""Audio upload and RFC 9110 Range streaming endpoints (M2-audio)."""

from __future__ import annotations

from fastapi import APIRouter, File, Form, Header, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.schemas.api import AudioAssetOut, BiographerAppError, ErrorDetail, ErrorEnvelope

router = APIRouter(tags=["audio"])


@router.post("/audio", response_model=AudioAssetOut, status_code=status.HTTP_201_CREATED)
def upload_audio(
    request: Request,
    profile_id: str = Form(...),
    file: UploadFile = File(...),
    duration_ms: int | None = Form(default=None),
) -> AudioAssetOut:
    container = request.app.state.container
    max_bytes = container.config.max_audio_bytes
    raw = file.file.read(max_bytes + 1)
    return container.audio.save_upload(
        profile_id=profile_id,
        filename=file.filename,
        content_type=file.content_type,
        data=raw,
        duration_ms=duration_ms,
    )


@router.get("/audio/{audio_id}/meta", response_model=AudioAssetOut)
def get_audio_meta(request: Request, audio_id: str) -> AudioAssetOut:
    return request.app.state.container.audio.get_asset_meta(audio_id)


@router.get("/audio/{audio_id}")
def stream_audio(
    request: Request,
    audio_id: str,
    range_header: str | None = Header(default=None, alias="Range"),
) -> Response:
    try:
        status_code, headers, fp, start, length = (
            request.app.state.container.audio.open_range_stream(audio_id, range_header)
        )
    except BiographerAppError as exc:
        if exc.status_code == status.HTTP_416_RANGE_NOT_SATISFIABLE:
            total = (
                exc.details.get("total_bytes")
                if isinstance(exc.details, dict)
                else None
            )
            content_range = f"bytes */{total}" if total is not None else "bytes */*"
            envelope = ErrorEnvelope(
                error=ErrorDetail(
                    code="RANGE_NOT_SATISFIABLE",
                    message=exc.message,
                    details=exc.details,
                )
            )
            return JSONResponse(
                status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
                content=envelope.model_dump(),
                headers={
                    "Content-Range": content_range,
                    "X-Content-Type-Options": "nosniff",
                },
            )
        raise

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
