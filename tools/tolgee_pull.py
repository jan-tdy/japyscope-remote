#!/usr/bin/env python3
"""Refresh firmware/ui/locales/*.json from the Tolgee Content Delivery (CDN).

    python3 tools/tolgee_pull.py

Run it when preparing a release and commit the result, so the device itself
never needs network access for translations. TOLGEE_CDN_URL overrides the
default CDN address. Every language in firmware.ui.i18n.LANGUAGES is fetched
as flat native JSON; nothing is written unless every language parses and its
placeholders match English. The CDN can lag a Tolgee edit by up to 15 minutes.
"""
from __future__ import annotations

import json
import os
import string
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from firmware.ui.i18n import DEFAULT_LANGUAGE, LANGUAGES, LOCALES_DIR  # noqa: E402

DEFAULT_CDN_URL = "https://cdn.tolg.ee/ddb90b88edcae2c08248faac2a20bd86"
# Language tag in the Tolgee project where it differs from the app's code.
TOLGEE_TAGS = {"sk": "sk-SK"}
TIMEOUT_SECONDS = 30


class TolgeeError(Exception):
    pass


def cdn_file_url(cdn_url: str, code: str) -> str:
    if not cdn_url.startswith("https://"):
        raise TolgeeError("TOLGEE_CDN_URL must be an https:// URL.")
    return f"{cdn_url.rstrip('/')}/{TOLGEE_TAGS.get(code, code)}.json"


def parse_translations(body: bytes, code: str) -> dict[str, str]:
    """Flat key -> text from a CDN file."""
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise TolgeeError(f"{code}: file is not valid JSON.") from exc
    if not isinstance(data, dict) or not data:
        raise TolgeeError(f"{code}: file is empty or not a JSON object.")
    if not all(isinstance(key, str) and isinstance(text, str) for key, text in data.items()):
        raise TolgeeError(f"{code}: every translation must be a flat string.")
    return data


def placeholders(text: str) -> set[str]:
    try:
        fields = {field for _, field, _, _ in string.Formatter().parse(text) if field is not None}
    except ValueError as exc:
        raise TolgeeError(f"Unusable placeholder syntax in {text!r}: {exc}") from exc
    if not all(field.isidentifier() for field in fields):
        raise TolgeeError(f"Only plain {{name}} placeholders are supported: {text!r}")
    return fields


def check_placeholders(translations: dict[str, dict[str, str]]) -> None:
    english = translations[DEFAULT_LANGUAGE]
    for code, texts in translations.items():
        for key, text in texts.items():
            if placeholders(text) != placeholders(english.get(key, text)):
                raise TolgeeError(f"{code}: placeholders of {key!r} differ from English.")


def fetch_language(cdn_url: str, code: str, urlopen=urllib.request.urlopen) -> dict[str, str]:
    try:
        with urlopen(cdn_file_url(cdn_url, code), timeout=TIMEOUT_SECONDS) as response:
            return parse_translations(response.read(), code)
    except OSError as exc:
        raise TolgeeError(f"{code}: could not fetch the file: {exc}") from exc


def pull(cdn_url: str, locales_dir: Path = LOCALES_DIR, urlopen=urllib.request.urlopen) -> dict[str, int]:
    """Fetch every language, validate them all, then write; nothing is written on any error."""
    translations = {code: fetch_language(cdn_url, code, urlopen) for _, code in LANGUAGES}
    check_placeholders(translations)
    for code, texts in translations.items():
        (locales_dir / f"{code}.json").write_text(
            json.dumps(texts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return {code: len(texts) for code, texts in translations.items()}


def main() -> int:
    try:
        counts = pull(os.environ.get("TOLGEE_CDN_URL", DEFAULT_CDN_URL))
    except TolgeeError as exc:
        print(f"tolgee_pull: {exc}", file=sys.stderr)
        return 1
    for code, count in counts.items():
        print(f"{code}: {count} strings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
