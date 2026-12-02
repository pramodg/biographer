"""Audio validation, atomic persistence, and RFC 9110 streaming service (M2-audio)."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection
from app.schemas.api import AudioAssetOut, BiographerAppError

_MIME_TO_EXT: dict[str, str] = {
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/mp4": ".mp4",
    "audio/mpeg": ".mp3",
}

_RANGE_SPEC_RE = re.compile(r"^(\d*)-(\d*)$")


def _normalize_mime(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def _matches_magic_bytes(mime_type: str, data: bytes) -> bool:
    if mime_type == "audio/webm":
        return len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3"
    if mime_type == "audio/ogg":
        return len(data) >= 4 and data[:4] == b"OggS"
    if mime_type == "audio/wav":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if mime_type == "audio/mp4":
        return len(data) >= 8 and data[4:8] == b"ftyp"
    if mime_type == "audio/mpeg":
        if len(data) >= 3 and data[:3] == b"ID3":
            return True
        return len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
    return False


def _parse_single_range(range_header: str, total: int) -> tuple[int, int]:
    raw = range_header.strip()
    if len(raw) < 7 or raw[:6].lower() != "bytes=":
        raise BiographerAppError(
            416,
            "RANGE_NOT_SATISFIABLE",
            "Only single 'bytes=' range requests are supported.",
            details={"total_bytes": total, "range": range_header},
        )
    spec = raw[6:].strip()
    if not spec or "," in spec:
        raise BiographerAppError(
            416,
            "RANGE_NOT_SATISFIABLE",
            "Malformed or multi-range byte specification.",
            details={"total_bytes": total, "range": range_header},
        )
    match = _RANGE_SPEC_RE.match(spec)
    if not match:
        raise BiographerAppError(
            416,
            "RANGE_NOT_SATISFIABLE",
            "Malformed byte range syntax.",
            details={"total_bytes": total, "range": range_header},
        )
    start_str, end_str = match.groups()
    if not start_str and not end_str:
        raise BiographerAppError(
            416,
            "RANGE_NOT_SATISFIABLE",
            "Empty byte range specification.",
            details={"total_bytes": total, "range": range_header},
        )

    if total <= 0:
        raise BiographerAppError(
            416,
            "RANGE_NOT_SATISFIABLE",
            "Audio asset is empty; byte range cannot be satisfied.",
            details={"total_bytes": total, "range": range_header},
        )

    if not start_str:
        suffix = int(end_str)
        if suffix <= 0:
            raise BiographerAppError(
                416,
                "RANGE_NOT_SATISFIABLE",
                "Suffix byte range must be positive.",
                details={"total_bytes": total, "range": range_header},
            )
        start = max(0, total - suffix)
        end = total - 1
        return start, end

    start = int(start_str)
    if start >= total:
        raise BiographerAppError(
            416,
            "RANGE_NOT_SATISFIABLE",
            "Requested range start exceeds asset length.",
            details={"total_bytes": total, "range": range_header},
        )

    if not end_str:
        return start, total - 1

    end = int(end_str)
    if start > end:
        raise BiographerAppError(
            416,
            "RANGE_NOT_SATISFIABLE",
            "Requested range start exceeds range end.",
            details={"total_bytes": total, "range": range_header},
        )
    return start, min(end, total - 1)


class AudioService:
    """Handles magic-byte validated audio uploads and Range streaming."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def save_upload(
        self,
        profile_id: str,
        filename: str | None,  # noqa: ARG002 - client filename intentionally ignored (INV-4)
        content_type: str | None,
        data: bytes,
        duration_ms: int | None = None,
    ) -> AudioAssetOut:
        del filename
        if duration_ms is not None and duration_ms < 0:
            raise BiographerAppError(
                422,
                "INVALID_DURATION",
                "Audio duration_ms must be non-negative.",
            )

        conn = get_connection(self.config.db_path)
        try:
            profile_row = conn.execute(
                "SELECT id FROM profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if profile_row is None:
                raise BiographerAppError(
                    404,
                    "PROFILE_NOT_FOUND",
                    f"Profile '{profile_id}' not found.",
                )

            size_bytes = len(data)
            if size_bytes == 0:
                raise BiographerAppError(
                    422,
                    "EMPTY_AUDIO",
                    "Uploaded audio payload is empty (0 bytes).",
                )
            if size_bytes > self.config.max_audio_bytes:
                raise BiographerAppError(
                    413,
                    "AUDIO_TOO_LARGE",
                    f"Audio upload exceeds maximum allowed size of {self.config.max_audio_bytes} bytes.",
                    details={"max_audio_bytes": self.config.max_audio_bytes},
                )

            normalized_mime = _normalize_mime(content_type)
            if not normalized_mime or normalized_mime not in self.config.allowed_audio_mimes:
                raise BiographerAppError(
                    415,
                    "UNSUPPORTED_AUDIO_TYPE",
                    f"Unsupported audio MIME type: {content_type or 'none'}.",
                )
            if not _matches_magic_bytes(normalized_mime, data):
                raise BiographerAppError(
                    415,
                    "INVALID_AUDIO_SIGNATURE",
                    f"Audio payload magic bytes do not match declared type '{normalized_mime}'.",
                )

            self.config.media_dir.mkdir(parents=True, exist_ok=True)
            audio_id = str(uuid.uuid4())
            ext = _MIME_TO_EXT[normalized_mime]
            storage_relpath = f"{audio_id}{ext}"
            target_path = self.config.media_dir / storage_relpath
            sha256_hex = hashlib.sha256(data).hexdigest()
            created_at = datetime.now(timezone.utc).isoformat()

            tmp_path: Path | None = None
            try:
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{audio_id}-",
                    suffix=".tmp",
                    dir=str(self.config.media_dir),
                )
                tmp_path = Path(tmp_name)
                with os.fdopen(fd, "wb") as tmp_fp:
                    tmp_fp.write(data)
                    tmp_fp.flush()
                    os.fsync(tmp_fp.fileno())
                os.replace(tmp_path, target_path)
            except Exception:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                raise

            try:
                with begin_immediate(conn):
                    conn.execute(
                        """
                        INSERT INTO audio_assets (
                            id, profile_id, storage_relpath, mime_type,
                            size_bytes, duration_ms, sha256, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            audio_id,
                            profile_id,
                            storage_relpath,
                            normalized_mime,
                            size_bytes,
                            duration_ms,
                            sha256_hex,
                            created_at,
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                target_path.unlink(missing_ok=True)
                if "FOREIGN KEY" in str(exc).upper():
                    raise BiographerAppError(
                        404,
                        "PROFILE_NOT_FOUND",
                        f"Profile '{profile_id}' not found.",
                    ) from exc
                raise
            except Exception:
                target_path.unlink(missing_ok=True)
                raise

            return AudioAssetOut(
                id=audio_id,
                profile_id=profile_id,
                mime_type=normalized_mime,
                size_bytes=size_bytes,
                duration_ms=duration_ms,
                sha256=sha256_hex,
                created_at=created_at,
                playback_url=f"/api/v1/audio/{audio_id}",
            )
        finally:
            conn.close()

    def get_asset_meta(self, audio_id: str) -> AudioAssetOut:
        conn = get_connection(self.config.db_path)
        try:
            row = conn.execute(
                """
                SELECT id, profile_id, mime_type, size_bytes, duration_ms, sha256, created_at
                FROM audio_assets
                WHERE id = ?
                """,
                (audio_id,),
            ).fetchone()
            if row is None:
                raise BiographerAppError(
                    404,
                    "AUDIO_NOT_FOUND",
                    f"Audio asset '{audio_id}' not found.",
                )
            return AudioAssetOut(
                id=row["id"],
                profile_id=row["profile_id"],
                mime_type=row["mime_type"],
                size_bytes=row["size_bytes"],
                duration_ms=row["duration_ms"],
                sha256=row["sha256"],
                created_at=row["created_at"],
                playback_url=f"/api/v1/audio/{row['id']}",
            )
        finally:
            conn.close()

    def open_range_stream(
        self,
        audio_id: str,
        range_header: str | None,
    ) -> tuple[int, dict[str, str], BinaryIO, int, int]:
        conn = get_connection(self.config.db_path)
        try:
            row = conn.execute(
                """
                SELECT id, storage_relpath, mime_type, size_bytes
                FROM audio_assets
                WHERE id = ?
                """,
                (audio_id,),
            ).fetchone()
            if row is None:
                raise BiographerAppError(
                    404,
                    "AUDIO_NOT_FOUND",
                    f"Audio asset '{audio_id}' not found.",
                )
            mime_type: str = row["mime_type"]
            storage_relpath: str = row["storage_relpath"]
        finally:
            conn.close()

        media_root = self.config.media_dir.resolve()
        file_path = (media_root / storage_relpath).resolve()
        if not file_path.is_relative_to(media_root) or not file_path.is_file():
            raise BiographerAppError(
                404,
                "AUDIO_FILE_MISSING",
                f"Audio file for asset '{audio_id}' is missing on disk.",
            )

        total = file_path.stat().st_size
        if range_header is None or not range_header.strip():
            headers = {
                "Accept-Ranges": "bytes",
                "Content-Length": str(total),
                "Content-Type": mime_type,
                "X-Content-Type-Options": "nosniff",
            }
            fp = file_path.open("rb")
            return 200, headers, fp, 0, total

        start, end = _parse_single_range(range_header, total)
        length = end - start + 1
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(length),
            "Content-Type": mime_type,
            "X-Content-Type-Options": "nosniff",
        }
        fp = file_path.open("rb")
        return 206, headers, fp, start, length
