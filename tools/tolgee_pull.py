#!/usr/bin/env python3
"""Refresh firmware/ui/locales/*.json from the Tolgee project.

    TOLGEE_API_KEY=tgpak_... python3 tools/tolgee_pull.py

TOLGEE_API_URL defaults to https://app.tolgee.io; set it for a self-hosted
Tolgee. Every language in firmware.ui.i18n.LANGUAGES is fetched as flat
native JSON; a language is only written when the whole export parses and
its placeholders match English.
"""
from __future__ import annotations

import io
import json
import os
import string
import sys
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from firmware.ui.i18n import DEFAULT_LANGUAGE, LANGUAGES, LOCALES_DIR  # noqa: E402

DEFAULT_API_URL = "https://app.tolgee.io"
TIMEOUT_SECONDS = 30


class TolgeeError(Exception):
    pass


def export_url(api_url: str, code: str) -> str:
    if not api_url.startswith("https://"):
        raise TolgeeError("TOLGEE_API_URL must be an https:// URL.")
    query = urllib.parse.urlencode(
        {"format": "JSON", "languages": code, "zip": "false", "structureDelimiter": "", "supportArrays": "false"}
    )
    return f"{api_url.rstrip('/')}/v2/projects/export?{query}"


def parse_export(body: bytes, code: str) -> dict[str, str]:
    """Flat key -> text from an export response, plain JSON or a one-file zip."""
    if zipfile.is_zipfile(io.BytesIO(body)):
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            names = [name for name in archive.namelist() if name.endswith(".json")]
            if len(names) != 1:
                raise TolgeeError(f"{code}: expected one JSON file in the export, got {len(names)}.")
            body = archive.read(names[0])
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise TolgeeError(f"{code}: export is not valid JSON.") from exc
    if isinstance(data, dict) and set(data) == {code} and isinstance(data[code], dict):
        data = data[code]
    if not isinstance(data, dict) or not data:
        raise TolgeeError(f"{code}: export is empty or not a JSON object.")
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


def fetch_language(api_url: str, api_key: str, code: str, urlopen=urllib.request.urlopen) -> dict[str, str]:
    request = urllib.request.Request(export_url(api_url, code), headers={"X-API-Key": api_key})
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return parse_export(response.read(), code)
    except OSError as exc:
        raise TolgeeError(f"{code}: could not fetch the export: {exc}") from exc


def pull(api_url: str, api_key: str, locales_dir: Path = LOCALES_DIR, urlopen=urllib.request.urlopen) -> dict[str, int]:
    """Fetch every language, validate them all, then write; nothing is written on any error."""
    translations = {code: fetch_language(api_url, api_key, code, urlopen) for _, code in LANGUAGES}
    check_placeholders(translations)
    for code, texts in translations.items():
        (locales_dir / f"{code}.json").write_text(
            json.dumps(texts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return {code: len(texts) for code, texts in translations.items()}


def main() -> int:
    api_key = os.environ.get("TOLGEE_API_KEY", "")
    if not api_key:
        print("Set TOLGEE_API_KEY to a Tolgee project API key.", file=sys.stderr)
        return 2
    try:
        counts = pull(os.environ.get("TOLGEE_API_URL", DEFAULT_API_URL), api_key)
    except TolgeeError as exc:
        print(f"tolgee_pull: {exc}", file=sys.stderr)
        return 1
    for code, count in counts.items():
        print(f"{code}: {count} strings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
