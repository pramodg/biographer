"""Integration and unit tests for M2-audio (real SQLite + disk + live Uvicorn)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import uvicorn

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.main import create_app
from app.schemas.api import BiographerAppError
from app.services.audio import AudioService


def _encode_multipart(
    fields: dict[str, str],
    file_field: str,
    filename: str,
    content_type: str | None,
    payload: bytes,
) -> tuple[bytes, str]:
    boundary = "----BiographerM2AudioBoundary7f8a9b"
    chunks: list[bytes] = []
    for key, val in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(f"{val}\r\n".encode("utf-8"))

    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode(
            "utf-8"
        )
    )
    if content_type is not None:
        chunks.append(f"Content-Type: {content_type}\r\n".encode("utf-8"))
    chunks.append(b"\r\n")
    chunks.append(payload)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _seed_profile(db_path: Path, profile_id: str = "prof-m2-test") -> str:
    init_db(db_path)
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection(db_path)
    try:
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO profiles (id, display_name, preferred_language, bio_note, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (profile_id, "Nani Storyteller", "auto", "Test profile", now, now),
            )
    finally:
        conn.close()
    return profile_id


class _LiveServer:
    def __init__(self, config: AppConfig) -> None:
        self.app = create_app(config)
        self.srv = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning")
        )
        self.thread = threading.Thread(target=self.srv.run, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while not self.srv.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Uvicorn test server failed to start.")
            time.sleep(0.02)
        port = self.srv.servers[0].sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    def __exit__(self, *_args: object) -> None:
        self.srv.should_exit = True
        self.thread.join(timeout=5.0)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as err:
        resp_headers = {k.lower(): v for k, v in err.headers.items()}
        return err.code, resp_headers, err.read()


class TestM2Audio(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "bio.db"
        self.media_dir = self.root / "media"
        self.profile_id = _seed_profile(self.db_path)
        self.config = AppConfig(
            db_path=self.db_path,
            media_dir=self.media_dir,
            max_audio_bytes=4096,
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_upload_all_supported_formats_and_meta(self) -> None:
        samples: list[tuple[str, str, bytes, int | None]] = [
            ("audio/webm;codecs=opus", "audio/webm", b"\x1a\x45\xdf\xa3" + b"webm-body-012345", 1200),
            ("audio/ogg; codecs=opus", "audio/ogg", b"OggS" + b"\x00\x02ogg-opus-payload", 2500),
            ("audio/wav", "audio/wav", b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16, None),
            ("audio/mp4", "audio/mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16, 900),
            ("audio/mpeg", "audio/mpeg", b"ID3\x03\x00\x00\x00\x00\x00\x00mp3-frames", 1800),
            ("audio/mpeg", "audio/mpeg", b"\xff\xfb\x90\x00" + b"\x11" * 20, 450),
        ]

        with _LiveServer(self.config) as base_url:
            for raw_mime, expected_mime, payload, duration_ms in samples:
                with self.subTest(raw_mime=raw_mime, prefix=payload[:4]):
                    fields = {"profile_id": self.profile_id}
                    if duration_ms is not None:
                        fields["duration_ms"] = str(duration_ms)
                    body, ctype = _encode_multipart(
                        fields,
                        "file",
                        "../../evil/clip.webm",
                        raw_mime,
                        payload,
                    )
                    status_code, _, resp_bytes = _http_request(
                        f"{base_url}/api/v1/audio",
                        method="POST",
                        data=body,
                        headers={"Content-Type": ctype},
                    )
                    self.assertEqual(status_code, 201, resp_bytes.decode("utf-8", "replace"))
                    meta = json.loads(resp_bytes)
                    self.assertEqual(meta["profile_id"], self.profile_id)
                    self.assertEqual(meta["mime_type"], expected_mime)
                    self.assertEqual(meta["size_bytes"], len(payload))
                    self.assertEqual(meta["duration_ms"], duration_ms)
                    self.assertEqual(meta["sha256"], hashlib.sha256(payload).hexdigest())
                    self.assertEqual(meta["playback_url"], f"/api/v1/audio/{meta['id']}")

                    meta_code, _, meta_bytes = _http_request(
                        f"{base_url}/api/v1/audio/{meta['id']}/meta"
                    )
                    self.assertEqual(meta_code, 200)
                    self.assertEqual(json.loads(meta_bytes), meta)

                    # Client traversal filename must never escape media_dir
                    disk_files = list(self.media_dir.iterdir())
                    self.assertTrue(any(p.name.startswith(meta["id"]) for p in disk_files))
                    self.assertFalse((self.media_dir / "evil").exists())

    def test_validation_guards_404_422_413_415_and_no_orphans(self) -> None:
        with _LiveServer(self.config) as base_url:
            # 404 on missing profile
            body, ctype = _encode_multipart(
                {"profile_id": "missing-profile"},
                "file",
                "clip.webm",
                "audio/webm",
                b"\x1a\x45\xdf\xa3data",
            )
            code, _, resp = _http_request(
                f"{base_url}/api/v1/audio",
                method="POST",
                data=body,
                headers={"Content-Type": ctype},
            )
            self.assertEqual(code, 404)
            self.assertEqual(json.loads(resp)["error"]["code"], "PROFILE_NOT_FOUND")

            # 422 on 0-byte upload
            body, ctype = _encode_multipart(
                {"profile_id": self.profile_id},
                "file",
                "empty.webm",
                "audio/webm",
                b"",
            )
            code, _, resp = _http_request(
                f"{base_url}/api/v1/audio",
                method="POST",
                data=body,
                headers={"Content-Type": ctype},
            )
            self.assertEqual(code, 422)
            self.assertEqual(json.loads(resp)["error"]["code"], "EMPTY_AUDIO")

            # 413 on oversized upload
            oversized = b"\x1a\x45\xdf\xa3" + b"x" * 4093  # 4097 > max_audio_bytes=4096
            body, ctype = _encode_multipart(
                {"profile_id": self.profile_id},
                "file",
                "big.webm",
                "audio/webm",
                oversized,
            )
            code, _, resp = _http_request(
                f"{base_url}/api/v1/audio",
                method="POST",
                data=body,
                headers={"Content-Type": ctype},
            )
            self.assertEqual(code, 413)
            self.assertEqual(json.loads(resp)["error"]["code"], "AUDIO_TOO_LARGE")

            # 415 on unsupported MIME & spoofed magic bytes
            bad_cases = [
                ("text/html", b"<html><script>alert(1)</script></html>", "UNSUPPORTED_AUDIO_TYPE"),
                ("audio/flac", b"fLaC\x00\x00\x00\x22", "UNSUPPORTED_AUDIO_TYPE"),
                ("audio/webm", b"<html><script>alert(1)</script></html>", "INVALID_AUDIO_SIGNATURE"),
                ("audio/ogg", b"\x1a\x45\xdf\xa3not-ogg", "INVALID_AUDIO_SIGNATURE"),
                ("audio/wav", b"RIFF\x00\x00\x00\x00AVI ", "INVALID_AUDIO_SIGNATURE"),
                ("audio/mp4", b"\x00\x00\x00\x18moovxxxx", "INVALID_AUDIO_SIGNATURE"),
                ("audio/mpeg", b"NOT_MP3_HEADER", "INVALID_AUDIO_SIGNATURE"),
                ("audio/webm", b"\x1a\x45", "INVALID_AUDIO_SIGNATURE"),
            ]
            for mime, payload, expected_err_code in bad_cases:
                with self.subTest(mime=mime, expected=expected_err_code):
                    body, ctype = _encode_multipart(
                        {"profile_id": self.profile_id},
                        "file",
                        "spoof.bin",
                        mime,
                        payload,
                    )
                    code, _, resp = _http_request(
                        f"{base_url}/api/v1/audio",
                        method="POST",
                        data=body,
                        headers={"Content-Type": ctype},
                    )
                    self.assertEqual(code, 415)
                    self.assertEqual(json.loads(resp)["error"]["code"], expected_err_code)

        # Direct service call with content_type=None or blank -> 415
        svc = AudioService(self.config)
        for blank_mime in (None, "", "   "):
            with self.assertRaises(BiographerAppError) as ctx:
                svc.save_upload(
                    profile_id=self.profile_id,
                    filename="x.webm",
                    content_type=blank_mime,
                    data=b"\x1a\x45\xdf\xa3payload",
                )
            self.assertEqual(ctx.exception.status_code, 415)

        # Ensure zero files were created in media_dir across all rejected uploads
        if self.media_dir.exists():
            self.assertEqual(list(self.media_dir.iterdir()), [])

    def test_atomic_rollback_unlinks_orphan_file_on_db_error(self) -> None:
        conn = get_connection(self.db_path)
        try:
            with begin_immediate(conn):
                conn.execute(
                    """
                    CREATE TRIGGER fail_audio_insert
                    BEFORE INSERT ON audio_assets
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated DB write failure');
                    END;
                    """
                )
        finally:
            conn.close()

        svc = AudioService(self.config)
        with self.assertRaises(sqlite3.DatabaseError):
            svc.save_upload(
                profile_id=self.profile_id,
                filename="clip.webm",
                content_type="audio/webm",
                data=b"\x1a\x45\xdf\xa3atomic-check",
            )

        self.assertEqual(list(self.media_dir.iterdir()), [])

    def test_rfc9110_streaming_200_206_416_and_restart_persistence(self) -> None:
        payload = b"\x1a\x45\xdf\xa3" + b"0123456789ABCDEF"  # total = 20 bytes
        total = len(payload)

        with _LiveServer(self.config) as base_url:
            body, ctype = _encode_multipart(
                {"profile_id": self.profile_id, "duration_ms": "777"},
                "file",
                "recording.webm",
                "audio/webm;codecs=opus",
                payload,
            )
            code, _, resp_bytes = _http_request(
                f"{base_url}/api/v1/audio",
                method="POST",
                data=body,
                headers={"Content-Type": ctype},
            )
            self.assertEqual(code, 201)
            audio_id = json.loads(resp_bytes)["id"]
            stream_url = f"{base_url}/api/v1/audio/{audio_id}"

            # 200 full stream
            s_code, s_headers, s_body = _http_request(stream_url)
            self.assertEqual(s_code, 200)
            self.assertEqual(s_headers.get("accept-ranges"), "bytes")
            self.assertEqual(s_headers.get("content-length"), str(total))
            self.assertEqual(s_headers.get("content-type"), "audio/webm")
            self.assertEqual(s_headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(s_body, payload)

            # 206 single-range variants
            range_cases = [
                ("bytes=0-", 0, total - 1),
                ("bytes=2-5", 2, 5),
                ("bytes=-4", total - 4, total - 1),
                ("bytes=-9999", 0, total - 1),
                ("bytes=5-9999", 5, total - 1),
            ]
            for rng_header, exp_start, exp_end in range_cases:
                with self.subTest(range=rng_header):
                    r_code, r_headers, r_body = _http_request(
                        stream_url, headers={"Range": rng_header}
                    )
                    exp_len = exp_end - exp_start + 1
                    self.assertEqual(r_code, 206)
                    self.assertEqual(r_headers.get("accept-ranges"), "bytes")
                    self.assertEqual(
                        r_headers.get("content-range"),
                        f"bytes {exp_start}-{exp_end}/{total}",
                    )
                    self.assertEqual(r_headers.get("content-length"), str(exp_len))
                    self.assertEqual(r_headers.get("content-type"), "audio/webm")
                    self.assertEqual(r_headers.get("x-content-type-options"), "nosniff")
                    self.assertEqual(r_body, payload[exp_start : exp_end + 1])

            # 416 out-of-bounds / malformed ranges
            invalid_ranges = [
                "bytes=999999-",
                f"bytes={total}-",
                "bytes=10-5",
                "bytes=-0",
                "bytes=0-1, 2-3",
                "bytes=abc-def",
                "bytes=-",
                "items=0-5",
            ]
            for bad_rng in invalid_ranges:
                with self.subTest(bad_range=bad_rng):
                    e_code, e_headers, e_body = _http_request(
                        stream_url, headers={"Range": bad_rng}
                    )
                    self.assertEqual(e_code, 416)
                    self.assertEqual(e_headers.get("content-range"), f"bytes */{total}")
                    self.assertEqual(e_headers.get("x-content-type-options"), "nosniff")
                    err_json = json.loads(e_body)
                    self.assertEqual(err_json["error"]["code"], "RANGE_NOT_SATISFIABLE")

            # 404 on unknown audio_id
            m404_code, _, _ = _http_request(f"{base_url}/api/v1/audio/nonexistent/meta")
            self.assertEqual(m404_code, 404)
            s404_code, _, _ = _http_request(f"{base_url}/api/v1/audio/nonexistent")
            self.assertEqual(s404_code, 404)

        # Restart simulation: fresh AppConfig + create_app + Uvicorn on new port
        restarted_config = AppConfig(
            db_path=self.db_path,
            media_dir=self.media_dir,
            max_audio_bytes=4096,
        )
        with _LiveServer(restarted_config) as base_url_2:
            meta_code, _, meta_bytes = _http_request(
                f"{base_url_2}/api/v1/audio/{audio_id}/meta"
            )
            self.assertEqual(meta_code, 200)
            self.assertEqual(json.loads(meta_bytes)["size_bytes"], total)

            p_code, p_headers, p_body = _http_request(
                f"{base_url_2}/api/v1/audio/{audio_id}",
                headers={"Range": "bytes=4-9"},
            )
            self.assertEqual(p_code, 206)
            self.assertEqual(p_headers.get("content-range"), f"bytes 4-9/{total}")
            self.assertEqual(p_body, payload[4:10])

            # Delete file on disk -> 404 AUDIO_FILE_MISSING
            for f in self.media_dir.iterdir():
                if f.name.startswith(audio_id):
                    f.unlink()
            miss_code, _, miss_body = _http_request(f"{base_url_2}/api/v1/audio/{audio_id}")
            self.assertEqual(miss_code, 404)
            self.assertEqual(json.loads(miss_body)["error"]["code"], "AUDIO_FILE_MISSING")


if __name__ == "__main__":
    unittest.main()
