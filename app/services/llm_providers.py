"""Header-authenticated outbound LLM provider adapters (M3-language)."""

from __future__ import annotations

import base64
import http.client
import json
import re
import urllib.error
import urllib.request
import uuid
from typing import Any
from urllib.parse import urlparse

from app.config import (
    ALLOWED_AUDIO_MIMES,
    DEFAULT_PROVIDER_MODELS,
    AppConfig,
    redact_secrets,
    validate_provider_url,
)
from app.schemas.api import BiographerAppError, ProviderName
from app.services.interfaces import HttpTransport, ProviderResult, TranscriptionResult

_DEFAULT_BASE_URLS: dict[str, str] = {
    "gemini": "https://generativelanguage.googleapis.com",
    "openai": "https://api.openai.com",
    "anthropic": "https://api.anthropic.com",
}

_EXPECTED_PROVIDER_HOSTS: dict[str, str] = {
    "gemini": "generativelanguage.googleapis.com",
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
}

_ALLOWED_BASE_PATHS: dict[str, tuple[str, ...]] = {
    "gemini": ("", "/v1beta"),
    "openai": ("", "/v1"),
    "anthropic": ("", "/v1"),
}

_MIME_EXTENSIONS: dict[str, str] = {
    "audio/webm": "audio.webm",
    "audio/ogg": "audio.ogg",
    "audio/wav": "audio.wav",
    "audio/mp4": "audio.mp4",
    "audio/mpeg": "audio.mp3",
}


_SAFE_AUDIO_MIME_RE = re.compile(r"audio/[a-z0-9][a-z0-9.+-]*")


def _normalize_mime(
    mime: str | None,
    allowed_mimes: frozenset[str] = ALLOWED_AUDIO_MIMES,
) -> str:
    if mime is None:
        return "audio/webm"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in mime):
        raise BiographerAppError(
            422,
            "INVALID_AUDIO_MIME",
            "Audio MIME type contains disallowed control characters.",
        )
    base = mime.split(";", 1)[0].strip().lower()
    if not base or not _SAFE_AUDIO_MIME_RE.fullmatch(base) or base not in allowed_mimes:
        raise BiographerAppError(
            422,
            "INVALID_AUDIO_MIME",
            f"Unsupported or invalid audio MIME type '{base or mime}'.",
        )
    return base


def _normalize_language_hint(language_hint: str | None) -> str | None:
    if not language_hint:
        return None
    hint = language_hint.strip().lower()
    if not hint or hint in ("auto", "mixed"):
        return None
    if hint in ("hi", "hi-in", "hindi"):
        return "hi"
    if hint in ("en", "en-in", "english"):
        return "en"
    if hint == "hinglish":
        return "hi"
    if "-" in hint:
        prefix = hint.split("-", 1)[0]
        if len(prefix) == 2 and prefix.isalpha():
            return prefix
    if len(hint) == 2 and hint.isalpha():
        return hint
    return None


def _strip_markdown_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
        match = re.fullmatch(r"```[A-Za-z0-9_-]*\s*([\s\S]*?)\s*```", stripped)
        if match:
            return match.group(1).strip()
    return stripped


class LLMProviderClient:
    """Adapter for Gemini v1beta, OpenAI, and Anthropic REST endpoints."""

    def __init__(
        self,
        config: AppConfig,
        transport: HttpTransport | None = None,
    ) -> None:
        self.config = config
        self.transport: HttpTransport = transport or urllib.request.urlopen

    def _validate_provider_and_key(
        self, provider: ProviderName, api_key: str
    ) -> tuple[str, str]:
        norm_provider = (provider or "").strip().lower()
        if norm_provider == "local" or norm_provider not in _DEFAULT_BASE_URLS:
            raise BiographerAppError(
                422,
                "UNSUPPORTED_PROVIDER",
                f"Provider '{provider}' does not accept outbound LLM API calls.",
            )
        if not isinstance(api_key, str) or not api_key.strip():
            raise BiographerAppError(
                401,
                "LLM_AUTH_ERROR",
                f"Missing API key for provider '{norm_provider}'.",
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in api_key):
            raise BiographerAppError(
                401,
                "LLM_AUTH_ERROR",
                f"Invalid API key format for provider '{norm_provider}'.",
            )
        cleaned_key = api_key.strip()
        if not cleaned_key.isascii() or any(ch.isspace() for ch in cleaned_key):
            raise BiographerAppError(
                401,
                "LLM_AUTH_ERROR",
                f"Invalid API key format for provider '{norm_provider}'.",
            )
        return norm_provider, cleaned_key

    def _resolve_base_url(
        self, provider: str, base_url: str | None, api_key: str
    ) -> str:
        if base_url is not None and base_url.strip():
            candidate = base_url.strip()
            try:
                validated = validate_provider_url(
                    candidate, self.config.allowed_provider_hosts
                )
                parsed = urlparse(validated)
                if parsed.username or parsed.password or parsed.query or parsed.fragment:
                    raise ValueError(
                        "Provider base_url must not contain credentials, queries, or fragments."
                    )
                if parsed.port not in (None, 443):
                    raise ValueError("Provider base_url must use standard HTTPS port 443.")
                hostname = (parsed.hostname or "").lower()
                expected_host = _EXPECTED_PROVIDER_HOSTS[provider]
                if hostname != expected_host:
                    raise ValueError(
                        f"Base URL host '{hostname}' does not match provider '{provider}'."
                    )
                norm_path = parsed.path.rstrip("/")
                if norm_path not in _ALLOWED_BASE_PATHS[provider]:
                    raise ValueError(
                        f"Unsupported base_url path '{parsed.path}' for provider '{provider}'."
                    )
            except ValueError as exc:
                raise BiographerAppError(
                    422,
                    "INVALID_PROVIDER_URL",
                    redact_secrets(str(exc), [api_key]),
                ) from exc
            return f"https://{hostname}"
        return _DEFAULT_BASE_URLS[provider]

    def _validate_model_name(
        self, provider: str, model: str | None, default_model: str
    ) -> str:
        resolved = (model or default_model).strip()
        if provider == "gemini" and resolved.startswith("models/"):
            resolved = resolved[len("models/") :]
        if (
            not resolved
            or any(ch in resolved for ch in ("?", "&", "#", "/", "\\", ".."))
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in resolved)
        ):
            raise BiographerAppError(
                422,
                "INVALID_MODEL",
                "Model identifier contains disallowed characters.",
            )
        return resolved

    def _build_and_validate_url(
        self, url: str, api_key: str
    ) -> str:
        try:
            return validate_provider_url(url, self.config.allowed_provider_hosts)
        except ValueError as exc:
            raise BiographerAppError(
                422,
                "INVALID_PROVIDER_URL",
                redact_secrets(str(exc), [api_key]),
            ) from exc

    def _send_request(
        self,
        *,
        provider: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
        api_key: str,
    ) -> dict[str, Any]:
        safe_url = self._build_and_validate_url(url, api_key)
        req = urllib.request.Request(
            safe_url,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with self.transport(
                req, timeout=self.config.provider_timeout_seconds
            ) as resp:
                status = getattr(resp, "status", 200)
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                raw_err = exc.read()
                err_body = raw_err.decode("utf-8", errors="replace")[:500]
            except Exception:
                err_body = str(exc.reason or "")
            raise self._map_http_error(provider, exc.code, err_body, api_key) from exc
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
        ) as exc:
            safe_msg = redact_secrets(
                f"Upstream {provider} transport error: {exc}", [api_key]
            )
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                safe_msg,
                details={"provider": provider},
            ) from exc

        text_body = raw_bytes.decode("utf-8", errors="replace")
        if status >= 400:
            raise self._map_http_error(provider, status, text_body[:500], api_key)

        try:
            parsed = json.loads(text_body)
        except json.JSONDecodeError as exc:
            safe_msg = redact_secrets(
                f"Malformed JSON response from {provider}: {exc}", [api_key]
            )
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                safe_msg,
                details={"provider": provider},
            ) from exc

        if not isinstance(parsed, dict):
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                f"Unexpected non-object JSON payload from {provider}.",
                details={"provider": provider},
            )
        return parsed

    def _map_http_error(
        self, provider: str, status_code: int, err_body: str, api_key: str
    ) -> BiographerAppError:
        safe_body = redact_secrets(err_body, [api_key]).strip()
        lowered = err_body.lower()
        is_auth_error = status_code in (401, 403) or (
            status_code == 400
            and (
                "api_key_invalid" in lowered
                or "api key not valid" in lowered
                or "invalid api key" in lowered
                or "authentication" in lowered
            )
        )
        safe_msg = redact_secrets(
            f"Upstream {provider} HTTP {status_code}"
            + (f": {safe_body}" if safe_body else ""),
            [api_key],
        )
        if is_auth_error:
            return BiographerAppError(
                401,
                "LLM_AUTH_ERROR",
                safe_msg,
                details={"provider": provider, "upstream_status": status_code},
            )
        return BiographerAppError(
            502,
            "LLM_UPSTREAM_ERROR",
            safe_msg,
            details={"provider": provider, "upstream_status": status_code},
        )

    def generate_reply(
        self,
        *,
        provider: ProviderName,
        api_key: str,
        model: str | None,
        system_prompt: str,
        messages: list[dict[str, str]],
        audio_bytes: bytes | None = None,
        audio_mime: str | None = None,
        base_url: str | None = None,
    ) -> ProviderResult:
        norm_provider, cleaned_key = self._validate_provider_and_key(provider, api_key)
        resolved_base = self._resolve_base_url(norm_provider, base_url, cleaned_key)
        resolved_model = self._validate_model_name(
            norm_provider, model, DEFAULT_PROVIDER_MODELS[norm_provider]
        )

        if norm_provider == "gemini":
            return self._gemini_generate(
                base=resolved_base,
                api_key=cleaned_key,
                model=resolved_model,
                system_prompt=system_prompt,
                messages=messages,
                audio_bytes=audio_bytes,
                audio_mime=audio_mime,
            )

        if norm_provider == "openai":
            return self._openai_generate(
                base=resolved_base,
                api_key=cleaned_key,
                model=resolved_model,
                system_prompt=system_prompt,
                messages=messages,
                audio_bytes=audio_bytes,
                audio_mime=audio_mime,
                base_url=base_url,
            )

        return self._anthropic_generate(
            base=resolved_base,
            api_key=cleaned_key,
            model=resolved_model,
            system_prompt=system_prompt,
            messages=messages,
            audio_bytes=audio_bytes,
        )

    def transcribe_audio(
        self,
        *,
        provider: ProviderName,
        api_key: str,
        model: str | None,
        audio_bytes: bytes,
        audio_mime: str,
        language_hint: str | None = None,
        base_url: str | None = None,
    ) -> TranscriptionResult:
        norm_provider, cleaned_key = self._validate_provider_and_key(provider, api_key)
        if norm_provider == "anthropic":
            raise BiographerAppError(
                422,
                "UNSUPPORTED_AUDIO_PROVIDER",
                "Anthropic does not provide an audio transcription endpoint.",
            )
        if not audio_bytes:
            raise BiographerAppError(
                422,
                "EMPTY_AUDIO",
                "Audio payload for transcription must not be empty.",
            )

        resolved_base = self._resolve_base_url(norm_provider, base_url, cleaned_key)
        norm_mime = _normalize_mime(audio_mime, self.config.allowed_audio_mimes)

        if norm_provider == "gemini":
            resolved_model = self._validate_model_name(
                norm_provider, model, DEFAULT_PROVIDER_MODELS["gemini"]
            )
            hint_clause = (
                f" Language hint: {language_hint.strip()}."
                if language_hint and language_hint.strip()
                else ""
            )
            prompt = (
                "Transcribe the spoken audio faithfully in its original language/script "
                "(Hinglish, Hindi Devanagari, or English). Return only the spoken words."
                + hint_clause
            )
            b64_audio = base64.b64encode(audio_bytes).decode("ascii")
            payload = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"text": prompt},
                            {"inlineData": {"mimeType": norm_mime, "data": b64_audio}},
                        ],
                    }
                ],
                "generationConfig": {"temperature": 0.0},
            }
            url = f"{resolved_base}/v1beta/models/{resolved_model}:generateContent"
            data = self._send_request(
                provider="gemini",
                url=url,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "x-goog-api-key": cleaned_key,
                },
                body=json.dumps(payload).encode("utf-8"),
                api_key=cleaned_key,
            )
            transcript = self._extract_gemini_text(data, cleaned_key)
            return TranscriptionResult(
                text=transcript,
                provider="gemini",
                model=resolved_model,
                language=_normalize_language_hint(language_hint) or language_hint,
            )

        # OpenAI /v1/audio/transcriptions using CRLF multipart/form-data
        requested_tx_model = model
        if requested_tx_model and requested_tx_model.strip().lower() in {
            "gpt-4o-mini",
            "gpt-4o",
            "gpt-4.1",
            "gpt-4.1-mini",
            "gpt-4-turbo",
            "gpt-3.5-turbo",
        }:
            requested_tx_model = "whisper-1"
        resolved_model = self._validate_model_name(
            norm_provider, requested_tx_model, "whisper-1"
        )
        filename = _MIME_EXTENSIONS.get(norm_mime, "audio.bin")
        boundary = f"----BiographerBoundary{uuid.uuid4().hex}"
        iso_lang = _normalize_language_hint(language_hint)

        parts: list[bytes] = [
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                f"Content-Type: {norm_mime}\r\n\r\n"
            ).encode("utf-8")
            + audio_bytes
            + b"\r\n",
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="model"\r\n\r\n'
                f"{resolved_model}\r\n"
            ).encode("utf-8"),
        ]
        if iso_lang:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="language"\r\n\r\n'
                    f"{iso_lang}\r\n"
                ).encode("utf-8")
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body_bytes = b"".join(parts)

        url = f"{resolved_base}/v1/audio/transcriptions"
        data = self._send_request(
            provider="openai",
            url=url,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
                "Authorization": f"Bearer {cleaned_key}",
            },
            body=body_bytes,
            api_key=cleaned_key,
        )
        raw_text = data.get("text")
        if not isinstance(raw_text, str):
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "OpenAI transcription response missing 'text' field.",
                details={"provider": "openai"},
            )
        return TranscriptionResult(
            text=_strip_markdown_fences(raw_text),
            provider="openai",
            model=resolved_model,
            language=data.get("language") if isinstance(data.get("language"), str) else iso_lang,
        )

    def _gemini_generate(
        self,
        *,
        base: str,
        api_key: str,
        model: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        audio_bytes: bytes | None,
        audio_mime: str | None,
    ) -> ProviderResult:
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = "model" if msg.get("role") == "assistant" else "user"
            content_text = str(msg.get("content", "") or "")
            if content_text.strip():
                contents.append({"role": role, "parts": [{"text": content_text}]})

        if audio_bytes:
            norm_mime = _normalize_mime(audio_mime, self.config.allowed_audio_mimes)
            audio_part = {
                "inlineData": {
                    "mimeType": norm_mime,
                    "data": base64.b64encode(audio_bytes).decode("ascii"),
                }
            }
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"].append(audio_part)
            else:
                contents.append({"role": "user", "parts": [audio_part]})
        elif not contents:
            raise BiographerAppError(
                422,
                "EMPTY_PROMPT",
                "Either messages or audio_bytes must be provided.",
            )

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": 0.7},
        }
        if system_prompt.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

        url = f"{base}/v1beta/models/{model}:generateContent"
        data = self._send_request(
            provider="gemini",
            url=url,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "x-goog-api-key": api_key,
            },
            body=json.dumps(payload).encode("utf-8"),
            api_key=api_key,
        )
        reply_text = self._extract_gemini_text(data, api_key)
        usage = (
            data.get("usageMetadata")
            if isinstance(data.get("usageMetadata"), dict)
            else {}
        )
        return ProviderResult(
            text=reply_text,
            provider="gemini",
            model=model,
            raw_usage=usage,
        )

    def _extract_gemini_text(self, data: dict[str, Any], api_key: str) -> str:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            safe_msg = redact_secrets(
                "Gemini response missing non-empty 'candidates' list.", [api_key]
            )
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                safe_msg,
                details={"provider": "gemini"},
            )
        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        texts = [
            p["text"]
            for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip()
        ]
        joined = _strip_markdown_fences("\n".join(texts))
        if not joined:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "Gemini candidate contained no text output.",
                details={"provider": "gemini"},
            )
        return joined

    def _openai_generate(
        self,
        *,
        base: str,
        api_key: str,
        model: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        audio_bytes: bytes | None,
        audio_mime: str | None,
        base_url: str | None,
    ) -> ProviderResult:
        transcript_text: str | None = None
        prepared_messages = [dict(m) for m in messages]
        if audio_bytes:
            tx = self.transcribe_audio(
                provider="openai",
                api_key=api_key,
                model=None,
                audio_bytes=audio_bytes,
                audio_mime="audio/webm" if audio_mime is None else audio_mime,
                base_url=base_url,
            )
            transcript_text = tx.text
            if (
                prepared_messages
                and prepared_messages[-1].get("role", "user") == "user"
            ):
                existing = str(prepared_messages[-1].get("content", "") or "").strip()
                prepared_messages[-1]["content"] = (
                    f"{existing}\n\n{transcript_text}" if existing else transcript_text
                )
            else:
                prepared_messages.append({"role": "user", "content": transcript_text})

        wire_messages: list[dict[str, str]] = []
        if system_prompt.strip():
            wire_messages.append({"role": "system", "content": system_prompt})
        for msg in prepared_messages:
            role = str(msg.get("role", "user")).strip().lower()
            if role not in ("system", "user", "assistant"):
                role = "user"
            content = str(msg.get("content", "") or "")
            if content.strip():
                wire_messages.append({"role": role, "content": content})

        if not any(m["role"] != "system" for m in wire_messages):
            raise BiographerAppError(
                422,
                "EMPTY_PROMPT",
                "Either messages or audio_bytes must be provided.",
            )

        payload = {
            "model": model,
            "messages": wire_messages,
            "temperature": 0.7,
        }
        url = f"{base}/v1/chat/completions"
        data = self._send_request(
            provider="openai",
            url=url,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            body=json.dumps(payload).encode("utf-8"),
            api_key=api_key,
        )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "OpenAI response missing non-empty 'choices' list.",
                details={"provider": "openai"},
            )
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        raw_content = message.get("content")
        if not isinstance(raw_content, str):
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "OpenAI choice missing text content.",
                details={"provider": "openai"},
            )
        cleaned_content = _strip_markdown_fences(raw_content)
        if not cleaned_content:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "OpenAI choice missing text content.",
                details={"provider": "openai"},
            )
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return ProviderResult(
            text=cleaned_content,
            provider="openai",
            model=model,
            raw_usage=usage,
            transcript_text=transcript_text,
        )

    def _anthropic_generate(
        self,
        *,
        base: str,
        api_key: str,
        model: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        audio_bytes: bytes | None,
    ) -> ProviderResult:
        if audio_bytes:
            raise BiographerAppError(
                422,
                "UNSUPPORTED_AUDIO_PROVIDER",
                "Anthropic does not support direct audio attachments.",
            )

        wire_messages: list[dict[str, str]] = []
        for msg in messages:
            role = "assistant" if msg.get("role") == "assistant" else "user"
            content = str(msg.get("content", "") or "").strip()
            if not content:
                continue
            if wire_messages and wire_messages[-1]["role"] == role:
                wire_messages[-1]["content"] = (
                    f"{wire_messages[-1]['content']}\n\n{content}"
                )
            else:
                wire_messages.append({"role": role, "content": content})

        if not wire_messages:
            raise BiographerAppError(
                422,
                "EMPTY_PROMPT",
                "Messages must not be empty for Anthropic generation.",
            )
        if wire_messages[0]["role"] != "user":
            wire_messages.insert(0, {"role": "user", "content": "Please continue."})

        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": 1024,
            "messages": wire_messages,
        }
        if system_prompt.strip():
            payload["system"] = system_prompt

        url = f"{base}/v1/messages"
        data = self._send_request(
            provider="anthropic",
            url=url,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            body=json.dumps(payload).encode("utf-8"),
            api_key=api_key,
        )
        blocks = data.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "Anthropic response missing non-empty 'content' blocks.",
                details={"provider": "anthropic"},
            )
        texts = [
            b["text"]
            for b in blocks
            if isinstance(b, dict)
            and b.get("type") == "text"
            and isinstance(b.get("text"), str)
            and b["text"].strip()
        ]
        joined = _strip_markdown_fences("\n".join(texts))
        if not joined:
            raise BiographerAppError(
                502,
                "LLM_UPSTREAM_ERROR",
                "Anthropic response contained no text blocks.",
                details={"provider": "anthropic"},
            )
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return ProviderResult(
            text=joined,
            provider="anthropic",
            model=model,
            raw_usage=usage,
        )
