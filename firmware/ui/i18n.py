"""Minimal UI localization for the hand controller.

Strings live in ``locales/<code>.json`` (flat key -> text, Tolgee's native
JSON export format) and are refreshed from Tolgee with ``tools/tolgee_pull.py``.
Anything not translated falls back to English, and a key missing everywhere
falls back to the key itself, so new screens can adopt this incrementally.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

LANGUAGES: tuple[tuple[str, str], ...] = (
    ("English", "en"),
    ("Slovenčina", "sk"),
)

DEFAULT_LANGUAGE = "en"

LOCALES_DIR = Path(__file__).parent / "locales"


def load_locale(code: str) -> dict[str, str]:
    """The translations for one language; empty (and logged) when the file is missing or invalid."""
    try:
        data = json.loads((LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Locale %s unavailable: %s", code, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("Locale %s is not a JSON object", code)
        return {}
    return {key: text for key, text in data.items() if isinstance(key, str) and isinstance(text, str)}


STRINGS: dict[str, dict[str, str]] = {code: load_locale(code) for _, code in LANGUAGES}


def t(key: str, lang: str, **kwargs: object) -> str:
    text = STRINGS.get(lang, {}).get(key) or STRINGS[DEFAULT_LANGUAGE].get(key) or key
    return text.format(**kwargs) if kwargs else text
