"""Unicode NFC, Hinglish/Hindi script detection, aliases, and affect service (M3-language)."""

from __future__ import annotations

import unicodedata
from typing import Any

from app.schemas.api import AffectTag, BiographerAppError, LanguageMode


class LanguageService:
    """Provides NFC normalization, script detection, phonetic aliases, and affect tagging."""

    def normalize_nfc(self, text: str) -> str:
        # [A-TEAM-STUB:M3-language]
        return unicodedata.normalize("NFC", text)

    def detect_script_mode(self, text: str, requested: LanguageMode = "auto") -> str:
        # [A-TEAM-STUB:M3-language]
        raise BiographerAppError(
            501, "STUB_M3", "LanguageService.detect_script_mode not implemented yet."
        )

    def classify_affect(self, text: str) -> AffectTag:
        # [A-TEAM-STUB:M3-language]
        raise BiographerAppError(
            501, "STUB_M3", "LanguageService.classify_affect not implemented yet."
        )

    def build_search_aliases(self, text: str) -> str:
        # [A-TEAM-STUB:M3-language]
        raise BiographerAppError(
            501, "STUB_M3", "LanguageService.build_search_aliases not implemented yet."
        )

    def build_tts_hints(
        self, text: str, script_mode: str, affect_tag: AffectTag
    ) -> dict[str, Any]:
        # [A-TEAM-STUB:M3-language]
        raise BiographerAppError(
            501, "STUB_M3", "LanguageService.build_tts_hints not implemented yet."
        )
