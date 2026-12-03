"""Outbound realtime WebSocket provider transport and adapters (M1-live-providers)."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import math
import ssl
import sys
from array import array
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import quote, urlparse

import wsproto
from wsproto.connection import ConnectionState, ConnectionType
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    Pong,
    RejectConnection,
    RejectData,
    Request,
    TextMessage,
)
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

from app.config import (
    ALLOWED_PROVIDER_HOSTS,
    DEFAULT_LIVE_MODELS,
    DEFAULT_LIVE_VOICES,
    AppConfig,
    redact_secrets,
    validate_provider_ws_url,
)
from app.schemas.api import BiographerAppError, ProviderName
from app.services.interfaces import LiveUpstreamConnection, LiveUpstreamTransport

MAX_WS_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_REJECT_BODY_BYTES = 16 * 1024

_DEFAULT_LIVE_WS_URLS: dict[str, str] = {
    "gemini": (
        "wss://generativelanguage.googleapis.com"
        "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    ),
    "openai": "wss://api.openai.com/v1/realtime",
}

_SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {"authorization", "x-goog-api-key", "x-api-key", "api-key"}
)


def _has_control_or_crlf(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _extract_header_secrets(
    headers: dict[str, str],
    extra_secrets: Iterable[str],
) -> tuple[str, ...]:
    secrets: list[str] = []
    seen: set[str] = set()

    def _add(item: str | None) -> None:
        if item:
            stripped = item.strip()
            if len(stripped) >= 4 and stripped not in seen:
                seen.add(stripped)
                secrets.append(stripped)

    for s in extra_secrets:
        _add(s)

    for key, val in headers.items():
        if key.strip().lower() in _SENSITIVE_HEADER_NAMES:
            _add(val)
            lowered = val.strip().lower()
            if lowered.startswith("bearer "):
                _add(val.strip()[7:])
    return tuple(secrets)


def _validate_api_key(provider: str, api_key: str | None) -> str:
    if not isinstance(api_key, str) or not api_key.strip():
        raise BiographerAppError(
            401,
            "LLM_AUTH_ERROR",
            f"Missing API key for live provider '{provider}'.",
        )
    if _has_control_or_crlf(api_key):
        raise BiographerAppError(
            401,
            "LLM_AUTH_ERROR",
            f"Invalid API key format for live provider '{provider}'.",
        )
    cleaned = api_key.strip()
    if not cleaned.isascii() or any(ch.isspace() for ch in cleaned):
        raise BiographerAppError(
            401,
            "LLM_AUTH_ERROR",
            f"Invalid API key format for live provider '{provider}'.",
        )
    return cleaned


def _validate_live_model(provider: str, model: str | None, default_model: str) -> str:
    resolved = (model or default_model).strip()
    if provider == "gemini" and resolved.startswith("models/"):
        resolved = resolved[len("models/") :]
    if (
        not resolved
        or any(ch in resolved for ch in ("?", "&", "#", "/", "\\", ".."))
        or any(ch.isspace() or _has_control_or_crlf(ch) for ch in resolved)
    ):
        raise BiographerAppError(
            422,
            "INVALID_MODEL",
            "Live model identifier contains disallowed characters.",
        )
    return resolved


def _parse_sample_rate_from_mime(mime_type: str | None, default_rate: int = 24000) -> int:
    if not mime_type or "rate=" not in mime_type.lower():
        return default_rate
    for part in mime_type.split(";")[1:]:
        part_clean = part.strip().lower()
        if part_clean.startswith("rate="):
            raw_val = part_clean.split("=", 1)[1].strip()
            try:
                rate = int(raw_val)
                if 8000 <= rate <= 96000:
                    return rate
            except ValueError:
                return default_rate
    return default_rate


def _clamp_pcm16(value: float) -> int:
    rounded = round(value)
    if rounded < -32768:
        return -32768
    if rounded > 32767:
        return 32767
    return rounded


class PcmResampler:
    """Stateful linear PCM16 mono resampler (e.g. 16kHz -> 24kHz) preserving boundary samples."""

    def __init__(self, src_rate: int = 16000, dst_rate: int = 24000) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError("Sample rates must be positive integers.")
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        divisor = math.gcd(src_rate, dst_rate)
        self._step_num = src_rate // divisor
        self._step_den = dst_rate // divisor
        self._prev_sample: int | None = None
        self._remainder: bytes = b""
        self._phase_num: int = -self._step_den + self._step_num

    def resample_pcm16_chunk(self, pcm_bytes: bytes) -> bytes:
        """Resample signed 16-bit LE mono PCM bytes while preserving boundary continuity."""
        if not pcm_bytes:
            return b""

        combined = self._remainder + pcm_bytes
        if len(combined) < 2:
            self._remainder = combined
            return b""

        if len(combined) % 2 == 1:
            self._remainder = combined[-1:]
            even_bytes = combined[:-1]
        else:
            self._remainder = b""
            even_bytes = combined

        samples = array("h")
        samples.frombytes(even_bytes)
        if sys.byteorder != "little":
            samples.byteswap()

        n = len(samples)
        if n == 0:
            return b""

        if self.src_rate == self.dst_rate:
            self._prev_sample = samples[-1]
            return even_bytes

        prev = samples[0] if self._prev_sample is None else self._prev_sample
        step_num = self._step_num
        step_den = self._step_den
        phase_num = self._phase_num
        max_phase_num = (n - 1) * step_den

        out = array("h")
        while phase_num <= max_phase_num:
            if phase_num < 0:
                frac_num = phase_num + step_den
                interp = (
                    prev * (step_den - frac_num) + samples[0] * frac_num
                ) / step_den
                out.append(_clamp_pcm16(interp))
            else:
                idx = phase_num // step_den
                frac_num = phase_num % step_den
                if frac_num == 0:
                    out.append(samples[idx])
                else:
                    interp = (
                        samples[idx] * (step_den - frac_num)
                        + samples[idx + 1] * frac_num
                    ) / step_den
                    out.append(_clamp_pcm16(interp))
            phase_num += step_num

        self._phase_num = phase_num - n * step_den
        self._prev_sample = samples[-1]

        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()

    def reset(self) -> None:
        """Reset resampler boundary carry state."""
        self._prev_sample = None
        self._remainder = b""
        self._phase_num = -self._step_den + self._step_num


def _transport_accepts_provider(transport: Any) -> bool:
    """Return True if transport.connect accepts a 'provider' argument or **kwargs."""
    connect_fn = getattr(transport, "connect", None)
    if connect_fn is None:
        return False
    try:
        sig = inspect.signature(connect_fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "provider" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


class WsprotoUpstreamConnection:
    """Async outbound WSS client connection built on stdlib asyncio + wsproto."""

    def __init__(
        self,
        *,
        idle_timeout: float = 60.0,
        drain_timeout: float | None = None,
        extra_secrets: Iterable[str] = (),
        reader: asyncio.StreamReader | None = None,
        writer: asyncio.StreamWriter | None = None,
        ws_conn: wsproto.WSConnection | None = None,
        pending_events: deque[Any] | None = None,
    ) -> None:
        self.idle_timeout = idle_timeout
        self.drain_timeout = drain_timeout
        self.extra_secrets = tuple(extra_secrets)
        self._reader = reader
        self._writer = writer
        self._ws_conn = ws_conn
        self._pending_events: deque[Any] = pending_events if pending_events is not None else deque()
        self._write_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._closed = False

    def _effective_drain_timeout(self, cap: float = 5.0) -> float:
        if self.drain_timeout is not None:
            return max(0.01, float(self.drain_timeout))
        if self.idle_timeout is not None:
            return min(cap, max(0.01, float(self.idle_timeout)))
        return cap

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        headers: dict[str, str],
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
        extra_secrets: Iterable[str] = (),
        stream_opener: Callable[..., Any] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> WsprotoUpstreamConnection:
        """Open TCP/TLS stream, complete wsproto HTTP upgrade, and scrub RejectData on failure."""
        secrets = _extract_header_secrets(headers, extra_secrets)
        cleaned_url = url.strip()
        parsed = urlparse(cleaned_url)
        scheme = (parsed.scheme or "").lower()
        hostname = (parsed.hostname or "").lower()

        if scheme not in ("wss", "ws") or not hostname:
            raise BiographerAppError(
                422,
                "INVALID_PROVIDER_URL",
                redact_secrets(
                    "Outbound WebSocket URL must include valid ws/wss scheme and host.",
                    secrets,
                ),
            )
        if scheme == "ws" and stream_opener is None and hostname not in (
            "127.0.0.1",
            "localhost",
            "::1",
        ):
            raise BiographerAppError(
                422,
                "INVALID_PROVIDER_URL",
                "Outbound provider WebSocket URL must use wss scheme.",
            )

        try:
            parsed_port = parsed.port
        except ValueError as exc:
            raise BiographerAppError(
                422,
                "INVALID_PROVIDER_URL",
                redact_secrets(f"Invalid WebSocket port: {exc}", secrets),
            ) from exc

        port = parsed_port or (443 if scheme == "wss" else 80)

        validated_headers: list[tuple[bytes, bytes]] = []
        for raw_name, raw_val in headers.items():
            if not isinstance(raw_name, str) or not isinstance(raw_val, str):
                raise BiographerAppError(
                    401,
                    "LLM_AUTH_ERROR",
                    "WebSocket request headers must be strings.",
                )
            if _has_control_or_crlf(raw_name) or _has_control_or_crlf(raw_val):
                raise BiographerAppError(
                    401,
                    "LLM_AUTH_ERROR",
                    "WebSocket request header contains disallowed control characters.",
                )
            if not raw_name.strip() or not raw_name.isascii() or not raw_val.isascii():
                raise BiographerAppError(
                    401,
                    "LLM_AUTH_ERROR",
                    "WebSocket request header must be non-empty ASCII.",
                )
            validated_headers.append(
                (raw_name.strip().encode("ascii"), raw_val.strip().encode("ascii"))
            )

        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.05, float(connect_timeout))

        try:
            remaining = max(0.01, deadline - loop.time())
            if stream_opener is not None:
                opener_coro = cls._invoke_stream_opener(
                    stream_opener, hostname, port, ssl_context
                )
                reader, writer = await asyncio.wait_for(opener_coro, timeout=remaining)
            else:
                effective_ssl = (
                    ssl_context if ssl_context is not None else ssl.create_default_context()
                ) if scheme == "wss" else None
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        hostname,
                        port,
                        ssl=effective_ssl,
                        server_hostname=hostname if effective_ssl is not None else None,
                    ),
                    timeout=remaining,
                )

            ws_conn = wsproto.WSConnection(ConnectionType.CLIENT)
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"
            default_port = 443 if scheme == "wss" else 80
            host_header = hostname if port == default_port else f"{hostname}:{port}"

            req_bytes = ws_conn.send(
                Request(
                    host=host_header,
                    target=target,
                    extra_headers=validated_headers,
                )
            )
            writer.write(req_bytes)
            await asyncio.wait_for(
                writer.drain(),
                timeout=max(0.01, deadline - loop.time()),
            )

            accepted = False
            rejected_status: int | None = None
            reject_body_chunks: list[bytes] = []
            reject_body_len = 0
            reject_finished = False
            pending_events: deque[Any] = deque()

            while not accepted:
                if rejected_status is not None and reject_finished:
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    if rejected_status is not None:
                        break
                    raise TimeoutError("Timed out during WebSocket upgrade handshake.")
                try:
                    chunk = await asyncio.wait_for(reader.read(65536), timeout=remaining)
                except TimeoutError:
                    if rejected_status is not None:
                        break
                    raise

                if chunk == b"":
                    ws_conn.receive_data(None)
                else:
                    ws_conn.receive_data(chunk)

                for ev in ws_conn.events():
                    if accepted:
                        pending_events.append(ev)
                        continue
                    if isinstance(ev, AcceptConnection):
                        accepted = True
                    elif isinstance(ev, RejectConnection):
                        rejected_status = ev.status_code
                        if not ev.has_body:
                            reject_finished = True
                    elif isinstance(ev, RejectData):
                        if ev.data and reject_body_len < MAX_REJECT_BODY_BYTES:
                            take = MAX_REJECT_BODY_BYTES - reject_body_len
                            piece = bytes(ev.data[:take])
                            reject_body_chunks.append(piece)
                            reject_body_len += len(piece)
                        if ev.body_finished:
                            reject_finished = True

                if chunk == b"" and not accepted:
                    if rejected_status is not None:
                        break
                    raise OSError("Upstream closed TCP socket before WebSocket handshake completed.")

            if rejected_status is not None:
                await cls._safe_close_writer(writer)
                raw_body = b"".join(reject_body_chunks).decode("utf-8", errors="replace").strip()
                safe_body = redact_secrets(raw_body, secrets)
                safe_msg = redact_secrets(
                    f"Upstream WebSocket rejected handshake with HTTP {rejected_status}"
                    + (f": {safe_body}" if safe_body else ""),
                    secrets,
                )
                if rejected_status in (401, 403):
                    raise BiographerAppError(
                        401,
                        "LLM_AUTH_ERROR",
                        safe_msg,
                        details={"upstream_status": rejected_status},
                    )
                raise BiographerAppError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    safe_msg,
                    details={"upstream_status": rejected_status},
                )

            return cls(
                idle_timeout=idle_timeout,
                extra_secrets=secrets,
                reader=reader,
                writer=writer,
                ws_conn=ws_conn,
                pending_events=pending_events,
            )
        except BiographerAppError:
            await cls._safe_close_writer(writer)
            raise
        except (
            TimeoutError,
            OSError,
            ssl.SSLError,
            RemoteProtocolError,
            LocalProtocolError,
            ValueError,
        ) as exc:
            await cls._safe_close_writer(writer)
            safe_msg = redact_secrets(
                f"Upstream WebSocket connection failed: {exc}",
                secrets,
            )
            raise BiographerAppError(502, "LLM_UPSTREAM_ERROR", safe_msg) from exc

    @staticmethod
    async def _invoke_stream_opener(
        stream_opener: Callable[..., Any],
        hostname: str,
        port: int,
        ssl_context: ssl.SSLContext | None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            sig = inspect.signature(stream_opener)
            params = sig.parameters
            accepts_kwargs = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if accepts_kwargs or "ssl" in params:
                res = stream_opener(hostname, port, ssl=ssl_context)
            else:
                res = stream_opener(hostname, port)
        except (TypeError, ValueError):
            res = stream_opener(hostname, port)
        if inspect.isawaitable(res):
            return await res
        return res

    @staticmethod
    async def _safe_close_writer(
        writer: asyncio.StreamWriter | None,
        timeout: float = 2.0,
    ) -> None:
        if writer is None:
            return
        try:
            if not writer.is_closing():
                writer.close()
            await asyncio.wait_for(
                writer.wait_closed(),
                timeout=max(0.01, float(timeout)),
            )
        except (TimeoutError, Exception):
            pass

    async def send_json(self, payload: dict[str, Any]) -> None:
        """Serialize and send a JSON text WS frame under write lock."""
        if self._closed or self._ws_conn is None or self._writer is None:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "Upstream WebSocket connection is closed.",
            )
        try:
            serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                redact_secrets(f"Failed to serialize WebSocket JSON payload: {exc}", self.extra_secrets),
            ) from exc

        close_writer_on_error = False
        send_error: Exception | None = None
        async with self._write_lock:
            if self._closed or self._ws_conn.state != ConnectionState.OPEN:
                raise BiographerAppError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    "Upstream WebSocket connection is not open.",
                )
            try:
                frame = self._ws_conn.send(TextMessage(data=serialized))
                self._writer.write(frame)
                await asyncio.wait_for(
                    self._writer.drain(),
                    timeout=self._effective_drain_timeout(),
                )
            except (
                TimeoutError,
                OSError,
                ssl.SSLError,
                LocalProtocolError,
                ConnectionError,
            ) as exc:
                self._closed = True
                close_writer_on_error = True
                send_error = exc

        if close_writer_on_error:
            await self._safe_close_writer(self._writer)
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                redact_secrets(f"Upstream WebSocket send failed: {send_error}", self.extra_secrets),
            ) from send_error

    async def recv_json(self, timeout: float | None = None) -> dict[str, Any] | None:
        """Reassemble fragmented WS frames, reply Ping->Pong, and return parsed JSON or None on Close."""
        if self._reader is None or self._ws_conn is None:
            return None

        effective_timeout = self.idle_timeout if timeout is None else timeout
        loop = asyncio.get_running_loop()
        deadline = (
            loop.time() + max(0.001, float(effective_timeout))
            if effective_timeout is not None
            else None
        )

        async with self._read_lock:
            text_fragments: list[str] = []
            text_bytes = 0
            bytes_fragments: list[bytes] = []
            bytes_len = 0

            try:
                while True:
                    while self._pending_events:
                        ev = self._pending_events.popleft()
                        if isinstance(ev, TextMessage):
                            chunk_size = len(ev.data.encode("utf-8"))
                            text_bytes += chunk_size
                            if text_bytes > MAX_WS_MESSAGE_BYTES:
                                await self._abort_on_error()
                                raise BiographerAppError(
                                    502,
                                    "LLM_UPSTREAM_ERROR",
                                    "Upstream WebSocket text message exceeded 4 MiB limit.",
                                )
                            text_fragments.append(ev.data)
                            if ev.message_finished:
                                full_text = "".join(text_fragments)
                                text_fragments.clear()
                                text_bytes = 0
                                return self._decode_json_text(full_text)
                        elif isinstance(ev, BytesMessage):
                            chunk_bytes = bytes(ev.data)
                            bytes_len += len(chunk_bytes)
                            if bytes_len > MAX_WS_MESSAGE_BYTES:
                                await self._abort_on_error()
                                raise BiographerAppError(
                                    502,
                                    "LLM_UPSTREAM_ERROR",
                                    "Upstream WebSocket binary message exceeded 4 MiB limit.",
                                )
                            bytes_fragments.append(chunk_bytes)
                            if ev.message_finished:
                                raw_payload = b"".join(bytes_fragments)
                                bytes_fragments.clear()
                                bytes_len = 0
                                try:
                                    decoded_text = raw_payload.decode("utf-8")
                                except UnicodeDecodeError as exc:
                                    raise BiographerAppError(
                                        502,
                                        "LLM_UPSTREAM_ERROR",
                                        redact_secrets(
                                            f"Upstream WebSocket binary frame is not valid UTF-8 JSON: {exc}",
                                            self.extra_secrets,
                                        ),
                                    ) from exc
                                return self._decode_json_text(decoded_text)
                        elif isinstance(ev, Ping):
                            await self._send_pong(ev)
                        elif isinstance(ev, Pong):
                            continue
                        elif isinstance(ev, CloseConnection):
                            await self._handle_remote_close(ev)
                            if text_fragments or bytes_fragments:
                                raise BiographerAppError(
                                    502,
                                    "LLM_UPSTREAM_ERROR",
                                    "Upstream WebSocket closed mid-fragment.",
                                )
                            return None

                    if self._closed:
                        return None

                    if deadline is not None:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            raise TimeoutError("Timed out waiting for upstream WebSocket message.")
                        chunk = await asyncio.wait_for(self._reader.read(65536), timeout=remaining)
                    else:
                        chunk = await self._reader.read(65536)

                    if chunk == b"":
                        self._ws_conn.receive_data(None)
                        self._pending_events.extend(self._ws_conn.events())
                        if self._pending_events:
                            continue
                        self._closed = True
                        await self._safe_close_writer(self._writer)
                        if text_fragments or bytes_fragments:
                            raise BiographerAppError(
                                502,
                                "LLM_UPSTREAM_ERROR",
                                "Upstream WebSocket closed mid-fragment.",
                            )
                        return None

                    self._ws_conn.receive_data(chunk)
                    self._pending_events.extend(self._ws_conn.events())
            except BiographerAppError:
                raise
            except (
                TimeoutError,
                OSError,
                ssl.SSLError,
                RemoteProtocolError,
                LocalProtocolError,
            ) as exc:
                await self._abort_on_error()
                raise BiographerAppError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    redact_secrets(f"Upstream WebSocket receive failed: {exc}", self.extra_secrets),
                ) from exc

    def _decode_json_text(self, text: str) -> dict[str, Any]:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                redact_secrets(f"Malformed JSON from live upstream: {exc}", self.extra_secrets),
            ) from exc
        if not isinstance(parsed, dict):
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "Unexpected non-object JSON payload from live upstream.",
            )
        return parsed

    async def _send_pong(self, ping_ev: Ping) -> None:
        if self._ws_conn is None or self._writer is None:
            return
        should_close = False
        async with self._write_lock:
            if self._closed or self._ws_conn.state != ConnectionState.OPEN:
                return
            try:
                pong_bytes = self._ws_conn.send(ping_ev.response())
                self._writer.write(pong_bytes)
                await asyncio.wait_for(
                    self._writer.drain(),
                    timeout=self._effective_drain_timeout(),
                )
            except (
                TimeoutError,
                OSError,
                ssl.SSLError,
                LocalProtocolError,
                ConnectionError,
            ):
                self._closed = True
                should_close = True
        if should_close:
            await self._safe_close_writer(self._writer)

    async def _handle_remote_close(self, close_ev: CloseConnection) -> None:
        if self._ws_conn is not None and self._writer is not None:
            async with self._write_lock:
                if not self._closed and self._ws_conn.state == ConnectionState.REMOTE_CLOSING:
                    try:
                        ack = self._ws_conn.send(close_ev.response())
                        self._writer.write(ack)
                        await asyncio.wait_for(
                            self._writer.drain(),
                            timeout=self._effective_drain_timeout(cap=2.0),
                        )
                    except (
                        TimeoutError,
                        OSError,
                        ssl.SSLError,
                        LocalProtocolError,
                        ConnectionError,
                    ):
                        pass
                self._closed = True
        else:
            self._closed = True
        await self._safe_close_writer(self._writer)

    async def _abort_on_error(self) -> None:
        self._closed = True
        await self._safe_close_writer(self._writer)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Gracefully close wsproto upstream socket."""
        async with self._write_lock:
            if self._closed:
                return
            self._closed = True
            if self._ws_conn is not None and self._writer is not None:
                if self._ws_conn.state in (
                    ConnectionState.OPEN,
                    ConnectionState.REMOTE_CLOSING,
                ):
                    try:
                        frame = self._ws_conn.send(CloseConnection(code=code, reason=reason))
                        self._writer.write(frame)
                        await asyncio.wait_for(
                            self._writer.drain(),
                            timeout=self._effective_drain_timeout(cap=2.0),
                        )
                    except (
                        TimeoutError,
                        OSError,
                        ssl.SSLError,
                        LocalProtocolError,
                        ConnectionError,
                    ):
                        pass
        await self._safe_close_writer(self._writer)


class DefaultLiveUpstreamTransport:
    """Default LiveUpstreamTransport backed by WsprotoUpstreamConnection."""

    def __init__(
        self,
        *,
        stream_opener: Callable[..., Any] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._stream_opener = stream_opener
        self._ssl_context = ssl_context

    async def connect(
        self,
        url: str,
        *,
        headers: dict[str, str],
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
        extra_secrets: Iterable[str] = (),
        provider: str | None = None,
    ) -> LiveUpstreamConnection:
        """Validate WSS URL and dial WsprotoUpstreamConnection."""
        secrets = _extract_header_secrets(headers, extra_secrets)
        try:
            safe_url = validate_provider_ws_url(url, provider=provider)
        except ValueError as exc:
            raise BiographerAppError(
                422,
                "INVALID_PROVIDER_URL",
                redact_secrets(str(exc), secrets),
            ) from exc

        return await WsprotoUpstreamConnection.connect(
            safe_url,
            headers=headers,
            connect_timeout=connect_timeout,
            idle_timeout=idle_timeout,
            extra_secrets=secrets,
            stream_opener=self._stream_opener,
            ssl_context=self._ssl_context,
        )


class GeminiLiveAdapter:
    """Gemini Multimodal Live BidiGenerateContent adapter (16kHz PCM16 in / 24kHz out)."""

    def __init__(self, transport: Any, config: AppConfig) -> None:
        self.transport = transport
        self.config = config
        self._extra_secrets: tuple[str, ...] = ()

    def _build_ws_url(self, base_url: str | None, api_key: str) -> str:
        candidate = (base_url or _DEFAULT_LIVE_WS_URLS["gemini"]).strip()
        try:
            validated = validate_provider_ws_url(
                candidate,
                provider="gemini",
                allowed_hosts=self.config.allowed_provider_hosts,
            )
            parsed = urlparse(validated)
            if parsed.path == "":
                final_url = (
                    f"wss://{parsed.hostname}"
                    "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
                )
                return validate_provider_ws_url(
                    final_url,
                    provider="gemini",
                    allowed_hosts=self.config.allowed_provider_hosts,
                )
            return validated
        except ValueError as exc:
            raise BiographerAppError(
                422,
                "INVALID_PROVIDER_URL",
                redact_secrets(str(exc), (api_key,)),
            ) from exc

    async def open_session(
        self,
        *,
        api_key: str,
        model: str | None = None,
        system_instruction: str = "",
        voice: str | None = None,
        base_url: str | None = None,
    ) -> LiveUpstreamConnection:
        """Dial Gemini Live WSS with x-goog-api-key header, send setup, and wait for setupComplete."""
        cleaned_key = _validate_api_key("gemini", api_key)
        self._extra_secrets = (cleaned_key,)
        resolved_model = _validate_live_model(
            "gemini", model, DEFAULT_LIVE_MODELS["gemini"]
        )
        ws_url = self._build_ws_url(base_url, cleaned_key)

        connect_kwargs: dict[str, Any] = {
            "headers": {"x-goog-api-key": cleaned_key},
            "connect_timeout": self.config.live_connect_timeout_seconds,
            "idle_timeout": self.config.live_idle_timeout_seconds,
            "extra_secrets": (cleaned_key,),
        }
        if _transport_accepts_provider(self.transport):
            connect_kwargs["provider"] = "gemini"
        conn = await self.transport.connect(ws_url, **connect_kwargs)

        generation_config: dict[str, Any] = {
            "responseModalities": ["AUDIO"],
        }
        cleaned_voice = voice.strip() if isinstance(voice, str) else ""
        if cleaned_voice:
            if _has_control_or_crlf(cleaned_voice):
                await conn.close()
                raise BiographerAppError(
                    422,
                    "INVALID_VOICE",
                    "Live voice identifier contains disallowed control characters.",
                )
            generation_config["speechConfig"] = {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": cleaned_voice,
                    }
                }
            }

        setup_inner: dict[str, Any] = {
            "model": f"models/{resolved_model}",
            "generationConfig": generation_config,
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        }
        if system_instruction and system_instruction.strip():
            setup_inner["systemInstruction"] = {
                "parts": [{"text": system_instruction.strip()}]
            }

        setup_payload = {"setup": setup_inner}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.05, float(self.config.live_setup_timeout_seconds))

        try:
            await conn.send_json(setup_payload)
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for Gemini Live setupComplete.")
                frame = await conn.recv_json(timeout=remaining)
                if frame is None:
                    raise BiographerAppError(
                        502,
                        "LLM_UPSTREAM_ERROR",
                        "Gemini Live closed connection before setupComplete.",
                        details={"provider": "gemini"},
                    )
                if "error" in frame:
                    raise self._map_error_frame(frame, cleaned_key)
                if "setupComplete" in frame:
                    return conn
        except BiographerAppError:
            await self._safe_close(conn)
            raise
        except (TimeoutError, OSError) as exc:
            await self._safe_close(conn)
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                redact_secrets(f"Gemini Live setup failed: {exc}", (cleaned_key,)),
                details={"provider": "gemini"},
            ) from exc

    @staticmethod
    async def _safe_close(conn: LiveUpstreamConnection) -> None:
        try:
            await conn.close()
        except Exception:
            pass

    def _map_error_frame(self, frame: dict[str, Any], api_key: str) -> BiographerAppError:
        err = frame.get("error")
        err_dict = err if isinstance(err, dict) else {"message": str(err)}
        raw_msg = str(err_dict.get("message") or err_dict or "Gemini Live upstream error")
        safe_msg = redact_secrets(raw_msg, (api_key,))
        code_val = err_dict.get("code")
        status_str = str(err_dict.get("status") or "").upper()
        lowered = raw_msg.lower()
        is_auth = (
            code_val in (401, 403)
            or status_str in ("UNAUTHENTICATED", "PERMISSION_DENIED")
            or "api key" in lowered
            or "api_key_invalid" in lowered
            or "unauthenticated" in lowered
        )
        if is_auth:
            return BiographerAppError(
                401,
                "LLM_AUTH_ERROR",
                safe_msg,
                details={"provider": "gemini"},
            )
        return BiographerAppError(
            502,
            "LLM_UPSTREAM_ERROR",
            safe_msg,
            details={"provider": "gemini"},
        )

    async def send_audio(self, conn: LiveUpstreamConnection, pcm16_16k: bytes) -> None:
        """Send realtimeInput.audio 16kHz PCM16 chunk."""
        if not pcm16_16k:
            return
        b64 = base64.b64encode(pcm16_16k).decode("ascii")
        await conn.send_json(
            {
                "realtimeInput": {
                    "audio": {
                        "mimeType": "audio/pcm;rate=16000",
                        "data": b64,
                    }
                }
            }
        )

    async def send_text(
        self,
        conn: LiveUpstreamConnection,
        text: str,
        *,
        turn_complete: bool = True,
    ) -> None:
        """Send clientContent text turn (supporting turnComplete=False resume and language-config priming)."""
        if conn is None or getattr(conn, "_closed", False) or getattr(conn, "closed", False):
            return
        if not isinstance(text, str) or not text.strip():
            return
        await conn.send_json(
            {
                "clientContent": {
                    "turns": [
                        {
                            "role": "user",
                            "parts": [{"text": text}],
                        }
                    ],
                    "turnComplete": bool(turn_complete),
                }
            }
        )

    def normalize_event(self, raw_event: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize Gemini serverContent/error frames into canonical internal events."""
        if not isinstance(raw_event, dict):
            return []

        events_out: list[dict[str, Any]] = []

        if "error" in raw_event:
            err = raw_event.get("error")
            err_dict = err if isinstance(err, dict) else {"message": str(err)}
            raw_msg = str(err_dict.get("message") or "Gemini Live upstream error")
            safe_msg = redact_secrets(raw_msg, self._extra_secrets)
            code_val = err_dict.get("code")
            status_str = str(err_dict.get("status") or "").upper()
            lowered = raw_msg.lower()
            is_auth = (
                code_val in (401, 403)
                or status_str in ("UNAUTHENTICATED", "PERMISSION_DENIED")
                or "api key" in lowered
                or "api_key_invalid" in lowered
            )
            events_out.append(
                {
                    "type": "error",
                    "code": "LLM_AUTH_ERROR" if is_auth else "LLM_UPSTREAM_ERROR",
                    "message": safe_msg,
                }
            )
            return events_out

        if "setupComplete" in raw_event:
            events_out.append({"type": "setup.complete"})

        server_content = raw_event.get("serverContent")
        if not isinstance(server_content, dict):
            return events_out

        if server_content.get("interrupted"):
            events_out.append({"type": "interrupted"})

        model_turn = server_content.get("modelTurn")
        if isinstance(model_turn, dict):
            parts = model_turn.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    inline = part.get("inlineData")
                    if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                        mime = inline.get("mimeType")
                        if mime is None or str(mime).lower().startswith("audio/"):
                            events_out.append(
                                {
                                    "type": "audio.delta",
                                    "data": inline["data"],
                                    "sample_rate": _parse_sample_rate_from_mime(
                                        mime, default_rate=24000
                                    ),
                                }
                            )

        input_tx = server_content.get("inputTranscription")
        if isinstance(input_tx, dict):
            tx_text = input_tx.get("text")
            if isinstance(tx_text, str) and tx_text:
                events_out.append(
                    {
                        "type": "user.transcript.delta",
                        "text": tx_text,
                    }
                )

        output_tx = server_content.get("outputTranscription")
        if isinstance(output_tx, dict):
            tx_text = output_tx.get("text")
            if isinstance(tx_text, str) and tx_text:
                events_out.append(
                    {
                        "type": "assistant.transcript.delta",
                        "text": tx_text,
                    }
                )

        if server_content.get("generationComplete"):
            events_out.append({"type": "generation.complete"})

        if server_content.get("turnComplete"):
            events_out.append({"type": "turn.complete"})

        return events_out


class OpenAIRealtimeAdapter:
    """OpenAI Realtime API adapter (16kHz->24kHz stateful resample in / 24kHz out)."""

    def __init__(self, transport: Any, config: AppConfig) -> None:
        self.transport = transport
        self.config = config
        self.resampler = PcmResampler(src_rate=16000, dst_rate=24000)
        self.response_active: bool = False
        self._extra_secrets: tuple[str, ...] = ()

    def _build_ws_url(
        self, base_url: str | None, model: str, api_key: str
    ) -> str:
        encoded_model = quote(model, safe="")
        if base_url is not None and base_url.strip():
            candidate = base_url.strip()
            try:
                pre_checked = validate_provider_ws_url(
                    candidate,
                    provider=None,
                    allowed_hosts=self.config.allowed_provider_hosts,
                )
                parsed = urlparse(pre_checked)
                target_path = parsed.path if parsed.path else "/v1/realtime"
                final_url = f"wss://{parsed.hostname}{target_path}?model={encoded_model}"
                return validate_provider_ws_url(
                    final_url,
                    provider="openai",
                    allowed_hosts=self.config.allowed_provider_hosts,
                )
            except ValueError as exc:
                raise BiographerAppError(
                    422,
                    "INVALID_PROVIDER_URL",
                    redact_secrets(str(exc), (api_key,)),
                ) from exc

        default_url = f"{_DEFAULT_LIVE_WS_URLS['openai']}?model={encoded_model}"
        try:
            return validate_provider_ws_url(
                default_url,
                provider="openai",
                allowed_hosts=self.config.allowed_provider_hosts,
            )
        except ValueError as exc:
            raise BiographerAppError(
                422,
                "INVALID_PROVIDER_URL",
                redact_secrets(str(exc), (api_key,)),
            ) from exc

    async def open_session(
        self,
        *,
        api_key: str,
        model: str | None = None,
        instructions: str = "",
        voice: str | None = None,
        base_url: str | None = None,
    ) -> LiveUpstreamConnection:
        """Dial OpenAI Realtime WSS with Bearer auth and send session.update."""
        cleaned_key = _validate_api_key("openai", api_key)
        self._extra_secrets = (cleaned_key,)
        self.resampler.reset()
        self.response_active = False

        resolved_model = _validate_live_model(
            "openai", model, DEFAULT_LIVE_MODELS["openai"]
        )
        resolved_voice = (
            voice.strip()
            if isinstance(voice, str) and voice.strip()
            else DEFAULT_LIVE_VOICES["openai"]
        )
        if _has_control_or_crlf(resolved_voice):
            raise BiographerAppError(
                422,
                "INVALID_VOICE",
                "Live voice identifier contains disallowed control characters.",
            )

        ws_url = self._build_ws_url(base_url, resolved_model, cleaned_key)
        connect_kwargs: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {cleaned_key}"},
            "connect_timeout": self.config.live_connect_timeout_seconds,
            "idle_timeout": self.config.live_idle_timeout_seconds,
            "extra_secrets": (cleaned_key,),
        }
        if _transport_accepts_provider(self.transport):
            connect_kwargs["provider"] = "openai"
        conn = await self.transport.connect(ws_url, **connect_kwargs)

        session_update = {
            "type": "session.update",
            "session": {
                "type": "realtime",
                "model": resolved_model,
                "output_modalities": ["audio"],
                "instructions": instructions,
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "transcription": {"model": "gpt-4o-mini-transcribe"},
                        "turn_detection": {
                            "type": "server_vad",
                            "create_response": True,
                            "interrupt_response": True,
                        },
                    },
                    "output": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "voice": resolved_voice,
                    },
                },
            },
        }
        try:
            await conn.send_json(session_update)
        except Exception:
            try:
                await conn.close()
            except Exception:
                pass
            raise
        return conn

    async def send_audio(self, conn: LiveUpstreamConnection, pcm16_16k: bytes) -> None:
        """Resample 16kHz->24kHz PCM16 statefully and send input_audio_buffer.append."""
        if not pcm16_16k:
            return
        resampled = self.resampler.resample_pcm16_chunk(pcm16_16k)
        if not resampled:
            return
        b64 = base64.b64encode(resampled).decode("ascii")
        await conn.send_json(
            {
                "type": "input_audio_buffer.append",
                "audio": b64,
            }
        )

    async def send_text(
        self,
        conn: LiveUpstreamConnection,
        text: str,
        *,
        create_response: bool = True,
    ) -> None:
        """Send conversation.item.create and optionally response.create (create_response=False for resume priming)."""
        if not text:
            return
        await conn.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": text,
                        }
                    ],
                },
            }
        )
        if create_response:
            await conn.send_json({"type": "response.create"})

    async def update_instructions(
        self,
        conn: LiveUpstreamConnection,
        instructions: str,
    ) -> None:
        """Send session.update with updated instructions when the upstream connection is open."""
        if conn is None or getattr(conn, "_closed", False) or getattr(conn, "closed", False):
            return
        cleaned = instructions.strip() if isinstance(instructions, str) else ""
        if not cleaned:
            return
        await conn.send_json(
            {
                "type": "session.update",
                "session": {
                    "instructions": cleaned,
                },
            }
        )

    async def cancel_response(self, conn: LiveUpstreamConnection) -> None:
        """Send response.cancel ONLY when response_active is True."""
        if not self.response_active:
            return
        self.response_active = False
        await conn.send_json({"type": "response.cancel"})

    def normalize_event(self, raw_event: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize OpenAI GA & Beta Realtime events into canonical internal events."""
        if not isinstance(raw_event, dict):
            return []

        event_type = str(raw_event.get("type") or "")
        if not event_type:
            return []

        if event_type == "response.created":
            self.response_active = True
            resp = raw_event.get("response")
            resp_id = resp.get("id") if isinstance(resp, dict) else None
            ev: dict[str, Any] = {"type": "response.created"}
            if isinstance(resp_id, str) and resp_id:
                ev["response_id"] = resp_id
            return [ev]

        if event_type in ("response.output_audio.delta", "response.audio.delta"):
            self.response_active = True
            delta = raw_event.get("delta")
            if isinstance(delta, str) and delta:
                return [
                    {
                        "type": "audio.delta",
                        "data": delta,
                        "sample_rate": 24000,
                    }
                ]
            return []

        if event_type in (
            "response.output_audio_transcript.delta",
            "response.audio_transcript.delta",
            "response.output_text.delta",
            "response.text.delta",
        ):
            delta = raw_event.get("delta")
            if isinstance(delta, str) and delta:
                return [{"type": "assistant.transcript.delta", "text": delta}]
            return []

        if event_type in (
            "response.output_audio_transcript.done",
            "response.audio_transcript.done",
            "response.output_text.done",
            "response.text.done",
        ):
            transcript = raw_event.get("transcript")
            if not isinstance(transcript, str):
                transcript = raw_event.get("text")
            if isinstance(transcript, str) and transcript:
                return [{"type": "assistant.transcript.done", "text": transcript}]
            return []

        if event_type == "conversation.item.input_audio_transcription.delta":
            delta = raw_event.get("delta")
            if isinstance(delta, str) and delta:
                return [{"type": "user.transcript.delta", "text": delta}]
            return []

        if event_type == "conversation.item.input_audio_transcription.completed":
            transcript = raw_event.get("transcript")
            text_val = transcript if isinstance(transcript, str) else ""
            return [{"type": "user.transcript.done", "text": text_val}]

        if event_type == "input_audio_buffer.speech_started":
            return [{"type": "speech.started"}]

        if event_type in ("response.cancelled", "response.canceled"):
            self.response_active = False
            return [{"type": "interrupted"}]

        if event_type == "response.done":
            self.response_active = False
            resp = raw_event.get("response")
            status = (
                str(resp.get("status") or "").lower()
                if isinstance(resp, dict)
                else ""
            )
            events_out: list[dict[str, Any]] = []
            if status in ("cancelled", "canceled"):
                events_out.append({"type": "interrupted"})
            elif status == "failed" and isinstance(resp, dict):
                status_details = resp.get("status_details")
                err = (
                    status_details.get("error")
                    if isinstance(status_details, dict)
                    else None
                )
                if isinstance(err, dict):
                    raw_msg = str(err.get("message") or "OpenAI Realtime response failed.")
                    events_out.append(
                        {
                            "type": "error",
                            "code": "LLM_UPSTREAM_ERROR",
                            "message": redact_secrets(raw_msg, self._extra_secrets),
                        }
                    )
            events_out.append(
                {
                    "type": "turn.complete",
                    "status": status or "completed",
                }
            )
            return events_out

        if event_type == "error":
            err = raw_event.get("error")
            err_dict = err if isinstance(err, dict) else raw_event
            err_code = str(err_dict.get("code") or "").strip()
            if err_code == "response_cancel_not_active":
                self.response_active = False
                return []
            raw_msg = str(err_dict.get("message") or "OpenAI Realtime upstream error")
            safe_msg = redact_secrets(raw_msg, self._extra_secrets)
            lowered_code = err_code.lower()
            lowered_msg = raw_msg.lower()
            is_auth = (
                lowered_code in ("invalid_api_key", "authentication_error", "unauthorized")
                or "invalid api key" in lowered_msg
                or "incorrect api key" in lowered_msg
            )
            return [
                {
                    "type": "error",
                    "code": "LLM_AUTH_ERROR" if is_auth else "LLM_UPSTREAM_ERROR",
                    "upstream_code": err_code or None,
                    "message": safe_msg,
                }
            ]

        if event_type in ("session.created", "session.updated"):
            return [{"type": event_type}]

        return []


def create_live_provider_adapter(
    provider: ProviderName,
    transport: LiveUpstreamTransport,
    config: AppConfig,
) -> GeminiLiveAdapter | OpenAIRealtimeAdapter:
    """Create a validated live upstream adapter, rejecting unsupported providers explicitly."""
    norm_provider = (provider or "").strip().lower()
    if norm_provider == "gemini":
        return GeminiLiveAdapter(transport=transport, config=config)
    if norm_provider == "openai":
        return OpenAIRealtimeAdapter(transport=transport, config=config)
    raise BiographerAppError(
        422,
        "UNSUPPORTED_LIVE_PROVIDER",
        f"Provider '{provider}' does not support live realtime audio streaming.",
        details={"provider": norm_provider},
    )
