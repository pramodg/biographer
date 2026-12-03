"""Idempotent multi-persona mock biography seeder via real loopback Uvicorn + wsproto (M8-mock-seed)."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import re
import shutil
import sqlite3
import struct
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import wave
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import uvicorn
import wsproto
from wsproto.connection import ConnectionState, ConnectionType
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    RejectConnection,
    RejectData,
    Request,
    TextMessage,
)

from app.config import AppConfig
from app.db.schema import begin_immediate, get_connection, init_db
from app.services.language import LanguageService
from app.services.transcript_logs import TranscriptLogService

_DEMO_TAG_RE = re.compile(r"\[demo-persona:([a-z0-9-]+)\]")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

DEMO_PERSONA_SPECS: tuple[dict[str, str], ...] = (
    {
        "slug": "kamala-sharma",
        "display_name": "Kamala Sharma",
        "preferred_language": "hinglish",
        "bio_note": (
            "[demo-persona:kamala-sharma] Retired schoolteacher from Lucknow; "
            "bilingual Hinglish memoir spanning 4 sessions."
        ),
    },
    {
        "slug": "rameshwar-mishra",
        "display_name": "रामेश्वर प्रसाद मिश्र",
        "preferred_language": "hindi",
        "bio_note": (
            "[demo-persona:rameshwar-mishra] वाराणसी के सेवानिवृत्त रेलवे अभियंता; "
            "देवनागरी हिंदी में 3 सत्रों की जीवन-कथा।"
        ),
    },
    {
        "slug": "harpreet-kaur",
        "display_name": "Harpreet Kaur",
        "preferred_language": "auto",
        "bio_note": (
            "[demo-persona:harpreet-kaur] Amritsar & Chandigarh architect; "
            "code-mixed Roman Hinglish and Devanagari memoir across 3 sessions."
        ),
    },
)


def _make_pcm16_samples(
    duration_ms: int = 480,
    sample_rate: int = 16000,
    amp: int = 3800,
) -> bytes:
    num_samples = int(sample_rate * duration_ms / 1000)
    samples = bytearray()
    for idx in range(num_samples):
        val = amp if (idx // 26) % 2 == 0 else -amp
        samples.extend(struct.pack("<h", val))
    return bytes(samples)


def _make_wav_bytes(
    duration_ms: int = 480,
    sample_rate: int = 16000,
    amp: int = 3600,
) -> bytes:
    pcm = _make_pcm16_samples(duration_ms=duration_ms, sample_rate=sample_rate, amp=amp)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data: bytes | None = None
    req_headers: dict[str, str] = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"HTTP {err.code} from {method} {url}: {raw}"
        ) from err


def _upload_wav(
    base_api_url: str,
    profile_id: str,
    wav_bytes: bytes,
    *,
    duration_ms: int = 480,
    filename: str = "seed_clip.wav",
) -> dict[str, Any]:
    boundary = f"----BiographerSeedBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    def _add_field(name: str, value: str) -> None:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    _add_field("profile_id", profile_id)
    _add_field("duration_ms", str(duration_ms))
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + wav_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"{base_api_url}/audio"
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            assert isinstance(parsed, dict)
            return parsed
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Audio upload failed HTTP {err.code}: {raw}") from err


@contextmanager
def _running_loopback_server(config: AppConfig) -> Iterator[tuple[int, str]]:
    from app.main import create_app

    app = create_app(config)
    uvi_cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    srv = uvicorn.Server(uvi_cfg)
    thread_exc: list[BaseException] = []

    def _run_srv() -> None:
        try:
            srv.run()
        except BaseException as exc:  # pragma: no cover - defensive surfacing
            thread_exc.append(exc)

    thread = threading.Thread(target=_run_srv, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 12.0
        while not srv.started:
            if thread_exc:
                raise RuntimeError("Loopback Uvicorn failed during startup.") from thread_exc[0]
            if not thread.is_alive():
                raise RuntimeError("Loopback Uvicorn thread exited before starting.")
            if time.monotonic() > deadline:
                raise RuntimeError("Loopback Uvicorn failed to start within 12s.")
            time.sleep(0.02)
        port = srv.servers[0].sockets[0].getsockname()[1]
        yield port, f"http://127.0.0.1:{port}/api/v1"
    finally:
        srv.should_exit = True
        thread.join(timeout=6.0)


class _LoopbackWsClient:
    """Real TCP + wsproto WebSocket client driving LiveSessionService end-to-end."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ws_conn: wsproto.WSConnection,
        initial_events: list[Any],
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._ws = ws_conn
        self._events: list[Any] = list(initial_events)
        self._text_frags: list[str] = []
        self.closed = False
        self.close_code: int | None = None
        self.close_reason: str | None = None

    @classmethod
    async def connect(cls, port: int, target: str) -> _LoopbackWsClient:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        ws_conn = wsproto.WSConnection(ConnectionType.CLIENT)
        req = ws_conn.send(Request(host=f"127.0.0.1:{port}", target=target))
        writer.write(req)
        await writer.drain()

        accepted = False
        rejected_status: int | None = None
        reject_chunks: list[bytes] = []
        initial_events: list[Any] = []

        while not accepted:
            data = await asyncio.wait_for(reader.read(65536), timeout=8.0)
            if not data:
                if rejected_status is not None:
                    break
                raise OSError("Server closed before WebSocket accept.")
            ws_conn.receive_data(data)
            for ev in ws_conn.events():
                if accepted:
                    initial_events.append(ev)
                elif isinstance(ev, AcceptConnection):
                    accepted = True
                elif isinstance(ev, RejectConnection):
                    rejected_status = ev.status_code
                elif isinstance(ev, RejectData):
                    reject_chunks.append(bytes(ev.data))
            if rejected_status is not None:
                writer.close()
                await writer.wait_closed()
                body = b"".join(reject_chunks).decode("utf-8", errors="replace")
                raise RuntimeError(f"WS rejected HTTP {rejected_status}: {body}")

        return cls(reader, writer, ws_conn, initial_events)

    async def send_json(self, payload: dict[str, Any]) -> None:
        frame = self._ws.send(TextMessage(data=json.dumps(payload, ensure_ascii=False)))
        self._writer.write(frame)
        await self._writer.drain()

    async def send_bytes(self, data: bytes) -> None:
        frame = self._ws.send(BytesMessage(data=data))
        self._writer.write(frame)
        await self._writer.drain()

    async def recv_event(self, timeout: float = 10.0) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            while self._events:
                ev = self._events.pop(0)
                if isinstance(ev, TextMessage):
                    self._text_frags.append(ev.data)
                    if ev.message_finished:
                        full = "".join(self._text_frags)
                        self._text_frags.clear()
                        return json.loads(full)
                elif isinstance(ev, Ping):
                    self._writer.write(self._ws.send(ev.response()))
                    await self._writer.drain()
                elif isinstance(ev, CloseConnection):
                    self.close_code = ev.code
                    self.close_reason = ev.reason
                    self.closed = True
                    try:
                        if self._ws.state == ConnectionState.REMOTE_CLOSING:
                            self._writer.write(self._ws.send(ev.response()))
                            await self._writer.drain()
                    except OSError:
                        pass
                    return None
            if self.closed:
                return None
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for WS server event.")
            chunk = await asyncio.wait_for(self._reader.read(65536), timeout=remaining)
            if not chunk:
                self.closed = True
                return None
            self._ws.receive_data(chunk)
            self._events.extend(self._ws.events())

    async def recv_until(
        self,
        predicate: Callable[[dict[str, Any], list[dict[str, Any]]], bool],
        *,
        timeout: float = 12.0,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for WS condition; got={[m.get('type') for m in collected]}"
                )
            msg = await self.recv_event(timeout=remaining)
            if msg is None:
                return collected
            if msg.get("type") == "error":
                raise RuntimeError(f"Live WS returned error event: {msg}")
            collected.append(msg)
            if predicate(msg, collected):
                return collected

    async def close(self) -> None:
        try:
            if not self.closed and self._ws.state == ConnectionState.OPEN:
                self._writer.write(self._ws.send(CloseConnection(code=1000, reason="seed_done")))
                await self._writer.drain()
                deadline = asyncio.get_running_loop().time() + 3.0
                while not self.closed:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    msg = await self.recv_event(timeout=remaining)
                    if msg is None:
                        break
        except (OSError, TimeoutError):
            pass
        finally:
            self.closed = True
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError:
                pass


def _run_coro(coro_factory: Callable[[], Any]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())

    result_box: list[Any] = []
    err_box: list[BaseException] = []

    def _worker() -> None:
        try:
            result_box.append(asyncio.run(coro_factory()))
        except BaseException as exc:  # pragma: no cover
            err_box.append(exc)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join()
    if err_box:
        raise err_box[0]
    return result_box[0] if result_box else None


def _find_anchor_in_chapter(
    content: str,
    preferred_needle: str | None = None,
) -> tuple[int, int, str, str, str]:
    nfc = unicodedata.normalize("NFC", content)
    paragraphs = [p for p in nfc.split("\n\n") if p.strip()]
    search_para = paragraphs[1] if len(paragraphs) > 1 else (paragraphs[0] if paragraphs else nfc)
    para_start = nfc.find(search_para)
    if para_start < 0:
        para_start = 0

    quote = ""
    start_offset = -1
    if preferred_needle:
        norm_needle = unicodedata.normalize("NFC", preferred_needle)
        idx = nfc.find(norm_needle, para_start)
        if idx >= 0:
            quote = norm_needle
            start_offset = idx

    if start_offset < 0:
        # Pick a clean non-empty substring from the first non-intro paragraph
        trimmed = search_para.strip()
        quote_len = min(36, len(trimmed))
        quote = trimmed[:quote_len].strip()
        if not quote:
            quote = trimmed[:1]
        start_offset = nfc.find(quote, para_start)
        if start_offset < 0:
            start_offset = nfc.find(quote)

    if start_offset < 0 or not quote:
        raise RuntimeError("Could not locate non-empty quote anchor in chapter content.")

    end_offset = start_offset + len(quote)
    prefix = nfc[max(0, start_offset - 24) : start_offset]
    suffix = nfc[end_offset : min(len(nfc), end_offset + 24)]
    return start_offset, end_offset, quote, prefix, suffix


def _extract_demo_slug(bio_note: str | None) -> str | None:
    if not bio_note:
        return None
    match = _DEMO_TAG_RE.search(bio_note)
    return match.group(1) if match else None


def reset_demo_personas(config: AppConfig) -> dict[str, Any]:
    """Delete ONLY [demo-persona:<slug>] profiles and cascade all DB/FTS5/provenance/media/JSONL artifacts."""
    if not config.db_path.exists():
        return {
            "deleted_profiles": [],
            "deleted_count": 0,
            "deleted_audio_files": 0,
            "deleted_transcript_dirs": 0,
        }

    init_db(config.db_path)
    with closing(get_connection(config.db_path)) as conn:
        rows = conn.execute(
            "SELECT id, display_name, bio_note FROM profiles ORDER BY created_at ASC, id ASC"
        ).fetchall()

    demo_targets: list[tuple[str, str, str]] = []
    for row in rows:
        slug = _extract_demo_slug(row["bio_note"])
        if slug is not None:
            demo_targets.append((str(row["id"]), str(row["display_name"]), slug))

    if not demo_targets:
        return {
            "deleted_profiles": [],
            "deleted_count": 0,
            "deleted_audio_files": 0,
            "deleted_transcript_dirs": 0,
        }

    transcript_svc = TranscriptLogService(config=config, language=LanguageService())
    media_root = config.media_dir.resolve()
    transcript_root = (
        config.transcript_dir
        if config.transcript_dir is not None
        else config.db_path.parent / "transcripts"
    ).resolve()

    deleted_profiles: list[dict[str, str]] = []
    deleted_audio_files = 0
    deleted_transcript_dirs = 0

    for profile_id, display_name, slug in demo_targets:
        audio_relpaths: list[str] = []
        with transcript_svc.profile_write_guard(profile_id):
            with closing(get_connection(config.db_path)) as conn:
                with begin_immediate(conn):
                    check_row = conn.execute(
                        "SELECT id, bio_note FROM profiles WHERE id = ?",
                        (profile_id,),
                    ).fetchone()
                    if check_row is None or _extract_demo_slug(check_row["bio_note"]) is None:
                        continue

                    audio_rows = conn.execute(
                        "SELECT storage_relpath FROM audio_assets WHERE profile_id = ?",
                        (profile_id,),
                    ).fetchall()
                    audio_relpaths = [str(r["storage_relpath"]) for r in audio_rows if r["storage_relpath"]]

                    entry_rows = conn.execute(
                        "SELECT id FROM story_entries WHERE profile_id = ?",
                        (profile_id,),
                    ).fetchall()
                    entry_ids = [str(r["id"]) for r in entry_rows]

                    # Clean FTS5 virtual table + polymorphic provenance_links + all profile tables atomically
                    conn.execute("DELETE FROM story_fts WHERE profile_id = ?", (profile_id,))
                    if entry_ids:
                        placeholders = ",".join("?" for _ in entry_ids)
                        conn.execute(
                            f"DELETE FROM story_fts WHERE entry_id IN ({placeholders})",
                            tuple(entry_ids),
                        )
                    conn.execute("DELETE FROM provenance_links WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM transcript_logs WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM annotations WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM chapter_revisions WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM chapters WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM story_entries WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM memory_items WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM turns WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM sessions WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM audio_assets WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM settings WHERE profile_id = ?", (profile_id,))
                    conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))

            # Filesystem cleanup strictly contained under media_root and transcript_root
            for relpath in audio_relpaths:
                clean_rel = relpath.strip().lstrip("/\\")
                if not clean_rel:
                    continue
                candidate = (media_root / clean_rel).resolve()
                if candidate.is_relative_to(media_root) and candidate.is_file():
                    candidate.unlink()
                    deleted_audio_files += 1

            if _SAFE_ID_RE.fullmatch(profile_id):
                p_transcript_dir = (transcript_root / profile_id).resolve()
                if (
                    p_transcript_dir.is_relative_to(transcript_root)
                    and p_transcript_dir != transcript_root
                    and p_transcript_dir.exists()
                ):
                    shutil.rmtree(p_transcript_dir)
                    deleted_transcript_dirs += 1

        deleted_profiles.append(
            {"id": profile_id, "display_name": display_name, "slug": slug}
        )

    return {
        "deleted_profiles": deleted_profiles,
        "deleted_count": len(deleted_profiles),
        "deleted_audio_files": deleted_audio_files,
        "deleted_transcript_dirs": deleted_transcript_dirs,
    }


async def _drive_ws_kamala(port: int, session_id: str, profile_id: str) -> None:
    ws = await _LoopbackWsClient.connect(port, f"/api/v1/sessions/{session_id}/live")
    try:
        await ws.send_json(
            {
                "type": "session.start",
                "profile_id": profile_id,
                "action": "greeting",
                "interaction_mode": "live_audio",
                "language_mode": "hinglish",
            }
        )
        greeting_events = await ws.recv_until(
            lambda msg, _all: msg.get("type") == "assistant.speak",
            timeout=12.0,
        )
        speak_msg = next((m for m in greeting_events if m.get("type") == "assistant.speak"), None)
        greeting_rid = speak_msg.get("response_id") if speak_msg else None

        await ws.send_json(
            {
                "type": "barge_in",
                "reason": "user_spoke_early",
                "response_id": greeting_rid,
            }
        )
        await ws.recv_until(
            lambda msg, _all: msg.get("type") == "live.state" and msg.get("state") == "listening",
            timeout=12.0,
        )

        # Interim + final browser caption + >=480ms PCM16 binary frames + input.commit
        await ws.send_json(
            {
                "type": "user.transcript",
                "text": "1998 mein jab mujhe State Best Teacher Award",
                "is_final": False,
            }
        )
        await ws.send_json(
            {
                "type": "user.transcript",
                "text": (
                    "1998 mein jab mujhe State Best Teacher Award mila, woh meri mehnat "
                    "aur safalta ka sabse garv bhara milestone tha."
                ),
                "is_final": True,
            }
        )
        await ws.send_bytes(_make_pcm16_samples(duration_ms=480))
        await ws.send_json({"type": "input.commit"})

        await ws.recv_until(
            lambda msg, seen: (
                any(m.get("type") == "turn.committed" for m in seen)
                and msg.get("type") == "live.state"
                and msg.get("state") == "listening"
            ),
            timeout=15.0,
        )
    finally:
        await ws.close()


async def _drive_ws_rameshwar(port: int, session_id: str, profile_id: str) -> None:
    ws = await _LoopbackWsClient.connect(port, f"/api/v1/sessions/{session_id}/live")
    try:
        await ws.send_json(
            {
                "type": "session.start",
                "profile_id": profile_id,
                "action": "greeting",
                "interaction_mode": "live_audio",
                "language_mode": "hindi",
            }
        )
        await ws.recv_until(
            lambda msg, _all: msg.get("type") == "live.state" and msg.get("state") == "listening",
            timeout=15.0,
        )
        await ws.send_json(
            {
                "type": "user.transcript",
                "text": "1995 में रेलवे सेवा के लिए मुझे विशेष सम्मान",
                "is_final": False,
            }
        )
        await ws.send_json(
            {
                "type": "user.transcript",
                "text": (
                    "1995 में रेलवे सेवा के लिए मुझे विशेष सम्मान मिला और पूरे परिवार "
                    "को मेरी मेहनत पर बहुत गर्व हुआ।"
                ),
                "is_final": True,
            }
        )
        await ws.send_bytes(_make_pcm16_samples(duration_ms=480))
        await ws.send_json({"type": "input.commit"})

        await ws.recv_until(
            lambda msg, seen: (
                any(m.get("type") == "turn.committed" for m in seen)
                and msg.get("type") == "live.state"
                and msg.get("state") == "listening"
            ),
            timeout=15.0,
        )
    finally:
        await ws.close()


async def _drive_ws_harpreet(port: int, session_id: str, profile_id: str) -> None:
    ws = await _LoopbackWsClient.connect(port, f"/api/v1/sessions/{session_id}/live")
    try:
        await ws.send_json(
            {
                "type": "session.start",
                "profile_id": profile_id,
                "action": "greeting",
                "interaction_mode": "live_audio",
                "language_mode": "auto",
            }
        )
        await ws.recv_until(
            lambda msg, _all: msg.get("type") == "live.state" and msg.get("state") == "listening",
            timeout=15.0,
        )
        await ws.send_json(
            {
                "type": "text.input",
                "text": (
                    "Zindagi ke is safar mein मेहनत, परिवार aur दोस्ती ne har मुश्किल "
                    "ko aasan banaya aur nayi umeed di."
                ),
                "language_mode": "auto",
            }
        )
        await ws.recv_until(
            lambda msg, seen: (
                any(m.get("type") == "turn.committed" for m in seen)
                and msg.get("type") == "live.state"
                and msg.get("state") == "listening"
            ),
            timeout=15.0,
        )
    finally:
        await ws.close()


def _seed_kamala_sharma(port: int, base_api: str, spec: dict[str, str]) -> dict[str, Any]:
    _status, profile = _http_json(
        f"{base_api}/profiles",
        method="POST",
        payload={
            "display_name": spec["display_name"],
            "preferred_language": spec["preferred_language"],
            "bio_note": spec["bio_note"],
        },
    )
    pid = profile["id"]

    # Session 1: bachpan (Lucknow / Nani / aangan) + WAV upload + local audio-only turn (INV-4)
    _, s1 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "hinglish", "title": "Bachpan aur Lucknow ka Aangan"},
    )
    wav1 = _upload_wav(base_api, pid, _make_wav_bytes(480), duration_ms=480, filename="kamala_s1.wav")
    _http_json(
        f"{base_api}/sessions/{s1['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "Mera bachpan 1958 mein Lucknow ke purane ghar mein beeta. "
                "Nani ke aangan mein aam ke ped aur barish ki khushbu aaj bhi yaad hai, "
                "shaam ko sab chai aur kheer saath khate the."
            ),
            "audio_id": wav1["id"],
            "transcript_status": "user_edited",
        },
    )
    # Local audio-only turn (transcript_status='none', empty user_text) for INV-4 verification
    wav_only = _upload_wav(
        base_api, pid, _make_wav_bytes(500), duration_ms=500, filename="kamala_audio_only.wav"
    )
    _http_json(
        f"{base_api}/sessions/{s1['id']}/turns",
        method="POST",
        payload={
            "user_text": "",
            "audio_id": wav_only["id"],
            "transcript_status": "none",
        },
    )
    _http_json(
        f"{base_api}/sessions/{s1['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "Nani humein sone se pehle purani kahaniyan sunati thin aur subah school "
                "ke liye ghar ke bane laddu bandh kar deti thin."
            ),
        },
    )

    # Session 2: youth (college / hostel)
    _, s2 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "hinglish", "title": "College aur Hostel ke Din"},
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1972 mein jab main Delhi college aur hostel gayi, shuru mein bahut mushkil "
                "aur akelapan laga, par dost Meera ke saath padhai mein himmat mili."
            ),
        },
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "Hostel ki chhat par chai peete hue hum apne sapne aur exams ki taiyari "
                "discuss karte the."
            ),
        },
    )

    # Session 3: career / family + grief_loss
    _, s3 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "hinglish", "title": "Naukri, Parivar aur Kathin Mod"},
    )
    _http_json(
        f"{base_api}/sessions/{s3['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1982 mein meri school teacher ki naukri lagi aur shaadi ke baad hamari "
                "beti Ananya aur parivar ke saath naya safar shuru hua."
            ),
        },
    )
    _http_json(
        f"{base_api}/sessions/{s3['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1994 mein jab Nani guzar gayin, ghar aur aangan bilkul suna ho gaya tha; "
                "hospital ke woh din aur aansu aaj bhi dil ko dukh dete hain."
            ),
        },
    )

    # Session 4: milestones + hesitant_skip deferral + live WS (barge_in + user.transcript + input.commit)
    _, s4 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "hinglish", "title": "Pehchan, Seemayein aur Safalta"},
    )
    _http_json(
        f"{base_api}/sessions/{s4['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1996 mein Kanpur office mein ek senior ke saath kaam ka vivad aur "
                "transfer ki pareshani aayi thi."
            ),
        },
    )
    _http_json(
        f"{base_api}/sessions/{s4['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "Kanpur office ke us vivad ke baare mein mujhe baat nahi karni, "
                "please skip karo."
            ),
        },
    )

    _run_coro(lambda: _drive_ws_kamala(port, s4["id"], pid))

    # Book compile, annotate, expand, and restore
    _, compiled = _http_json(f"{base_api}/profiles/{pid}/book/compile", method="POST", payload={})
    chapters = compiled.get("chapters", [])
    if chapters:
        target_ch = next((c for c in chapters if c["era"] == "bachpan"), chapters[0])
        cid = target_ch["id"]
        _, detail = _http_json(f"{base_api}/chapters/{cid}")
        rev_v1 = detail["revision"]
        s_off, e_off, quote, prefix, suffix = _find_anchor_in_chapter(
            rev_v1["content"], preferred_needle="Lucknow"
        )
        ann_wav = _upload_wav(
            base_api, pid, _make_wav_bytes(440), duration_ms=440, filename="kamala_ann.wav"
        )
        _, ann1 = _http_json(
            f"{base_api}/chapters/{cid}/annotations",
            method="POST",
            payload={
                "chapter_revision_id": rev_v1["id"],
                "start_offset": s_off,
                "end_offset": e_off,
                "selected_quote": quote,
                "prefix_context": prefix,
                "suffix_context": suffix,
                "intent": "expand",
                "note_text": (
                    "Garmiyon ki chhuttiyon mein chhat par sone aur aam ke pedon ki "
                    "thandi chhaaon ki yaad bhi jodiye."
                ),
                "audio_id": ann_wav["id"],
            },
        )
        _, detail_v2 = _http_json(
            f"{base_api}/chapters/{cid}/expand",
            method="POST",
            payload={"expected_version": rev_v1["version"], "annotation_ids": [ann1["id"]]},
        )
        rev_v2 = detail_v2["revision"]
        s2_off, e2_off, q2, p2, su2 = _find_anchor_in_chapter(
            rev_v2["content"], preferred_needle="1958"
        )
        _, ann2 = _http_json(
            f"{base_api}/chapters/{cid}/annotations",
            method="POST",
            payload={
                "chapter_revision_id": rev_v2["id"],
                "start_offset": s2_off,
                "end_offset": e2_off,
                "selected_quote": q2,
                "prefix_context": p2,
                "suffix_context": su2,
                "intent": "add_detail",
                "note_text": "Nani ki haath ki bani aam ki chutney aur shaam ki chai aaj bhi yaad hai.",
            },
        )
        _, detail_v3 = _http_json(
            f"{base_api}/chapters/{cid}/expand",
            method="POST",
            payload={"expected_version": rev_v2["version"], "annotation_ids": [ann2["id"]]},
        )
        rev_v3 = detail_v3["revision"]
        _http_json(
            f"{base_api}/chapters/{cid}/revisions/{rev_v2['version']}/restore",
            method="POST",
            payload={
                "expected_version": rev_v3["version"],
                "reason": "Keep balanced v2 expansion",
            },
        )

    return {
        **profile,
        "slug": spec["slug"],
        "sessions_count": 4,
        "chapters_count": len(chapters),
    }


def _seed_rameshwar_mishra(port: int, base_api: str, spec: dict[str, str]) -> dict[str, Any]:
    _status, profile = _http_json(
        f"{base_api}/profiles",
        method="POST",
        payload={
            "display_name": spec["display_name"],
            "preferred_language": spec["preferred_language"],
            "bio_note": spec["bio_note"],
        },
    )
    pid = profile["id"]

    # Manual memory create + update to populate memory.* logs & cross-script memory
    _, mem_created = _http_json(
        f"{base_api}/profiles/{pid}/memory",
        method="POST",
        payload={
            "item_type": "place",
            "label": "वाराणसी",
            "era": "bachpan",
            "emotional_valence": "warm",
        },
    )
    _http_json(
        f"{base_api}/profiles/{pid}/memory/{mem_created['id']}",
        method="PATCH",
        payload={"emotional_valence": "nostalgic_warm"},
    )

    # Session 1: bachpan in Devanagari Hindi
    _, s1 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "hindi", "title": "वाराणसी का बचपन और गंगा घाट"},
    )
    wav1 = _upload_wav(base_api, pid, _make_wav_bytes(480), duration_ms=480, filename="rameshwar_s1.wav")
    _http_json(
        f"{base_api}/sessions/{s1['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "मेरा बचपन 1955 में वाराणसी के घाटों और पुराने घर में बीता। "
                "दादा जी सुबह गंगा किनारे ले जाते थे और बगीचे में आम की खुशबू रहती थी।"
            ),
            "audio_id": wav1["id"],
            "transcript_status": "user_edited",
        },
    )
    _http_json(
        f"{base_api}/sessions/{s1['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "स्कूल से लौटने के बाद शाम को आँगन में चाय और दादा जी की कहानियाँ "
                "सुनने का अलग ही आनंद था।"
            ),
        },
    )

    # Session 2: career / family in Devanagari Hindi
    _, s2 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "hindi", "title": "रेलवे की नौकरी और परिवार"},
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1978 में रेलवे में मेरी नौकरी लगी और बहुत मेहनत व संघर्ष के बाद "
                "परिवार के साथ स्थिर जीवन शुरू हुआ।"
            ),
        },
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1999 में जब पिताजी गुज़र गए तो बहुत दुख हुआ, लेकिन उनकी दी हुई "
                "ईमानदारी की सीख हमेशा मेरे साथ रही।"
            ),
        },
    )

    # Session 3: milestones + live WS + Book compile/expand
    _, s3 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "hindi", "title": "सम्मान और जीवन की सीख"},
    )
    _run_coro(lambda: _drive_ws_rameshwar(port, s3["id"], pid))

    _, compiled = _http_json(
        f"{base_api}/profiles/{pid}/book/compile",
        method="POST",
        payload={"language_mode": "hindi"},
    )
    chapters = compiled.get("chapters", [])
    if chapters:
        target_ch = next((c for c in chapters if c["era"] == "bachpan"), chapters[0])
        cid = target_ch["id"]
        _, detail = _http_json(f"{base_api}/chapters/{cid}")
        rev_v1 = detail["revision"]
        s_off, e_off, quote, prefix, suffix = _find_anchor_in_chapter(
            rev_v1["content"], preferred_needle="वाराणसी"
        )
        _, ann1 = _http_json(
            f"{base_api}/chapters/{cid}/annotations",
            method="POST",
            payload={
                "chapter_revision_id": rev_v1["id"],
                "start_offset": s_off,
                "end_offset": e_off,
                "selected_quote": quote,
                "prefix_context": prefix,
                "suffix_context": suffix,
                "intent": "expand",
                "note_text": "सुबह के समय नावों की आवाज़ और मंदिर की घंटियों का विवरण भी जोड़ें।",
            },
        )
        _http_json(
            f"{base_api}/chapters/{cid}/expand",
            method="POST",
            payload={"expected_version": rev_v1["version"], "annotation_ids": [ann1["id"]]},
        )

    return {
        **profile,
        "slug": spec["slug"],
        "sessions_count": 3,
        "chapters_count": len(chapters),
    }


def _seed_harpreet_kaur(port: int, base_api: str, spec: dict[str, str]) -> dict[str, Any]:
    _status, profile = _http_json(
        f"{base_api}/profiles",
        method="POST",
        payload={
            "display_name": spec["display_name"],
            "preferred_language": spec["preferred_language"],
            "bio_note": spec["bio_note"],
        },
    )
    pid = profile["id"]

    # Session 1: mixed Roman Hinglish + Devanagari
    _, s1 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "auto", "title": "Amritsar Bachpan aur दादी की यादें"},
    )
    _http_json(
        f"{base_api}/sessions/{s1['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "Mera bachpan 1965 mein Amritsar mein beeta; दादी के साथ सुबह की सैर "
                "aur आँगन में चाय ki khushbu aaj bhi dil mein basi hai."
            ),
        },
    )
    _http_json(
        f"{base_api}/sessions/{s1['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "School ki chhuttiyon mein hum Chandigarh aur Shimla jaate the, "
                "जहाँ पहाड़ों की ठंडी हवा aur परिवार का प्यार मिलता था।"
            ),
        },
    )

    # Session 2: career/youth + pause & resume
    _, s2 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "auto", "title": "College, Architecture aur Pause-Resume"},
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1984 mein Chandigarh college se architecture ki padhai poori karke "
                "maine apna studio aur naukri shuru ki."
            ),
        },
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/pause",
        method="POST",
        payload={
            "profile_id": pid,
            "draft_user_text": "Mere pehle studio project ke baare mein...",
            "interrupted_assistant_text": "Aapke pehle studio project ke baare mein aur bataiye",
            "reason": "tea_break",
        },
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/resume",
        method="POST",
        payload={"profile_id": pid},
    )
    _http_json(
        f"{base_api}/sessions/{s2['id']}/turns",
        method="POST",
        payload={
            "user_text": (
                "1990 mein mera pehla community library design award ke liye chuna gaya, "
                "bahut खुशी aur गर्व का पल था।"
            ),
        },
    )

    # Session 3: live WS + Book compile/expand
    _, s3 = _http_json(
        f"{base_api}/profiles/{pid}/sessions",
        method="POST",
        payload={"language_mode": "auto", "title": "Zindagi ka Safar aur Reflections"},
    )
    _run_coro(lambda: _drive_ws_harpreet(port, s3["id"], pid))

    _, compiled = _http_json(
        f"{base_api}/profiles/{pid}/book/compile",
        method="POST",
        payload={},
    )
    chapters = compiled.get("chapters", [])
    if chapters:
        target_ch = next((c for c in chapters if c["era"] == "bachpan"), chapters[0])
        cid = target_ch["id"]
        _, detail = _http_json(f"{base_api}/chapters/{cid}")
        rev_v1 = detail["revision"]
        s_off, e_off, quote, prefix, suffix = _find_anchor_in_chapter(
            rev_v1["content"], preferred_needle="Amritsar"
        )
        _, ann1 = _http_json(
            f"{base_api}/chapters/{cid}/annotations",
            method="POST",
            payload={
                "chapter_revision_id": rev_v1["id"],
                "start_offset": s_off,
                "end_offset": e_off,
                "selected_quote": quote,
                "prefix_context": prefix,
                "suffix_context": suffix,
                "intent": "add_detail",
                "note_text": "शाम को लस्सी और गलियों की रौनक वाली बात भी शामिल करें।",
            },
        )
        _http_json(
            f"{base_api}/chapters/{cid}/expand",
            method="POST",
            payload={"expected_version": rev_v1["version"], "annotation_ids": [ann1["id"]]},
        )

    return {
        **profile,
        "slug": spec["slug"],
        "sessions_count": 3,
        "chapters_count": len(chapters),
    }


_PERSONA_RUNNERS: dict[str, Callable[[int, str, dict[str, str]], dict[str, Any]]] = {
    "kamala-sharma": _seed_kamala_sharma,
    "rameshwar-mishra": _seed_rameshwar_mishra,
    "harpreet-kaur": _seed_harpreet_kaur,
}


def seed_demo_personas(config: AppConfig, *, reset_demo: bool = False) -> dict[str, Any]:
    """Idempotently seed 3 bilingual demo personas through live loopback Uvicorn REST + wsproto WS."""
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    config.media_dir.mkdir(parents=True, exist_ok=True)
    if config.transcript_dir is not None:
        config.transcript_dir.mkdir(parents=True, exist_ok=True)

    reset_summary: dict[str, Any] | None = None
    if reset_demo:
        reset_summary = reset_demo_personas(config)

    init_db(config.db_path)
    existing_by_slug: dict[str, dict[str, Any]] = {}
    with closing(get_connection(config.db_path)) as conn:
        rows = conn.execute(
            """
            SELECT id, display_name, preferred_language, bio_note, created_at, updated_at
            FROM profiles
            ORDER BY created_at ASC, id ASC
            """
        ).fetchall()
        for row in rows:
            slug = _extract_demo_slug(row["bio_note"])
            if slug is not None and slug not in existing_by_slug:
                existing_by_slug[slug] = {
                    "id": row["id"],
                    "display_name": row["display_name"],
                    "preferred_language": row["preferred_language"],
                    "bio_note": row["bio_note"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "slug": slug,
                }

    missing_specs = [spec for spec in DEMO_PERSONA_SPECS if spec["slug"] not in existing_by_slug]
    if not missing_specs:
        ordered = [existing_by_slug[spec["slug"]] for spec in DEMO_PERSONA_SPECS]
        return {
            "status": "skipped",
            "skipped": True,
            "reset": reset_summary,
            "seeded_count": 0,
            "profiles": ordered,
        }

    seeded_by_slug: dict[str, dict[str, Any]] = dict(existing_by_slug)
    with _running_loopback_server(config) as (port, base_api):
        for spec in missing_specs:
            runner = _PERSONA_RUNNERS[spec["slug"]]
            seeded_by_slug[spec["slug"]] = runner(port, base_api, spec)

    ordered = [seeded_by_slug[spec["slug"]] for spec in DEMO_PERSONA_SPECS]
    return {
        "status": "seeded",
        "skipped": False,
        "reset": reset_summary,
        "seeded_count": len(missing_specs),
        "profiles": ordered,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Seed or reset Biographer demo personas via real loopback REST + wsproto WS."
    )
    parser.add_argument(
        "--db-path",
        "--db",
        dest="db_path",
        default=None,
        help="Path to SQLite DB (defaults to AppConfig db_path).",
    )
    parser.add_argument(
        "--media-dir",
        dest="media_dir",
        default=None,
        help="Directory for uploaded audio assets (defaults to <db_dir>/media when --db-path is set).",
    )
    parser.add_argument(
        "--transcript-dir",
        dest="transcript_dir",
        default=None,
        help="Directory for append-only JSONL transcript logs (defaults to <db_dir>/transcripts).",
    )
    parser.add_argument(
        "--reset-demo",
        action="store_true",
        help="Delete existing [demo-persona:*] profiles and cascade artifacts, then re-seed freshly.",
    )
    parser.add_argument(
        "--reset-only",
        action="store_true",
        help="Delete existing [demo-persona:*] profiles and cascade artifacts without re-seeding.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)

    cfg_kwargs: dict[str, Any] = {}
    if args.db_path is not None:
        db_p = Path(args.db_path)
        cfg_kwargs["db_path"] = db_p
        if args.media_dir is None and not os.getenv("BIOGRAPHER_MEDIA_DIR", "").strip():
            cfg_kwargs["media_dir"] = db_p.parent / "media"
    if args.media_dir is not None:
        cfg_kwargs["media_dir"] = Path(args.media_dir)
    if args.transcript_dir is not None:
        cfg_kwargs["transcript_dir"] = Path(args.transcript_dir)

    config = AppConfig(**cfg_kwargs)
    if args.reset_only:
        summary = reset_demo_personas(config)
    else:
        summary = seed_demo_personas(config, reset_demo=bool(args.reset_demo))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
