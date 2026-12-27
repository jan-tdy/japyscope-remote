"""Catalog CSV import/export and online object lookup."""
from __future__ import annotations

import csv
import io
import logging
import re
from typing import Optional

import requests
from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

from firmware.ui.search import SmartSearch
from shared import astro

logger = logging.getLogger(__name__)


_FILENAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9 _.-]+")


def _safe_download_filename(name: str, extension: str) -> str:
    """A Content-Disposition filename derived from arbitrary user text (a
    catalog name can be almost anything up to 80 chars) -- strips
    whatever could break the header (quotes, control characters, CRLF)
    or be awkward to save as a literal filename. Never empty."""
    cleaned = _FILENAME_UNSAFE_RE.sub("_", name).strip(" ._") or "catalog"
    return f"{cleaned}{extension}"


CATALOG_TEXT_MAX_LENGTH = 1000  # type and note; the CSV importer rejects longer fields


MAX_CATALOG_ITEMS = 5000  # /catalog and /api/v1/catalog render every item; the Pi Zero W has 512 MB


def _catalog_full_error(existing: int, adding: int) -> Optional[str]:
    """Why `adding` more objects would not fit into a catalog holding `existing`."""
    if existing + adding > MAX_CATALOG_ITEMS:
        return f"A catalog holds at most {MAX_CATALOG_ITEMS} objects ({existing} already in this one)"
    return None


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_text_cell(value: str) -> str:
    """Free text exported so a spreadsheet shows it instead of evaluating it:
    a leading apostrophe marks text, and the importer removes it again. A
    value that already has apostrophes in front of a formula character gets
    one more, so the importer's removal restores it unchanged."""
    return "'" + value if value.lstrip("'").startswith(_CSV_FORMULA_PREFIXES) else value


def _csv_text_value(value: str) -> str:
    return value[1:] if value.startswith("'") and value.lstrip("'").startswith(_CSV_FORMULA_PREFIXES) else value


def _item_text_error(item_type: str, note: str) -> Optional[str]:
    if len(item_type) > CATALOG_TEXT_MAX_LENGTH or len(note) > CATALOG_TEXT_MAX_LENGTH:
        return f"Type and note must be at most {CATALOG_TEXT_MAX_LENGTH} characters"
    return None


def _catalog_csv_rows(items) -> str:
    """Renders catalog items into the same name,ra,dec,type,note shape
    catalog_import_template() documents and _parse_catalog_csv() reads
    back, so export -> edit -> re-import round-trips losslessly."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["name", "ra", "dec", "type", "note"])
    for item in items:
        writer.writerow([
            _csv_text_cell(item["name"]), item["ra"], item["dec"],
            _csv_text_cell(item["type"]), _csv_text_cell(item["note"]),
        ])
    return buffer.getvalue()


def _coordinate_error(ra: str, dec: str) -> Optional[str]:
    """First reason RA/Dec can't be stored, or None (empty values are allowed)."""
    return astro.ra_error(ra) or astro.dec_error(dec)


def _csv_delimiter(text: str) -> str:
    """The delimiter of the first non-blank line: comma, or the semicolon or
    tab that spreadsheets export in comma-decimal locales. Quoted text is
    ignored so a comma inside a quoted name does not decide it."""
    for line in text.splitlines():
        if line.strip():
            unquoted = re.sub(r'"[^"]*"', "", line)
            counts = {delimiter: unquoted.count(delimiter) for delimiter in (",", ";", "\t")}
            best = max(counts, key=counts.get)
            return best if counts[best] else ","
    return ","


def _parse_catalog_csv(upload) -> list[tuple[str, str, str, str, str]]:
    """Parses an uploaded catalog CSV into (name, ra, dec, type, note) rows,
    raising ValueError with a user-facing message on any problem. Used by
    both the Web UI's catalog_import() and the JSON API's equivalent."""
    if upload is None:
        raise ValueError("Choose a CSV file")
    try:
        decoded = upload.read().decode("utf-8-sig", errors="strict")
        rows = list(csv.reader(io.StringIO(decoded, newline=""), delimiter=_csv_delimiter(decoded), strict=True))
    except (UnicodeDecodeError, csv.Error):
        raise ValueError("The upload must be valid UTF-8 CSV")
    items: list[tuple[str, str, str, str, str]] = []
    for number, row in enumerate(rows, start=1):
        if number == 1 and [cell.strip().casefold() for cell in row[:2]] == ["name", "ra"]:
            continue
        if not row or all(not value.strip() for value in row):
            continue
        if len(row) > 5:
            raise ValueError(f"CSV row {number} has more than five columns")
        values = [value.strip() for value in row] + [""] * (5 - len(row))
        values[0], values[3], values[4] = _csv_text_value(values[0]), _csv_text_value(values[3]), _csv_text_value(values[4])
        if not values[0] or len(values[0]) > 120:
            raise ValueError(f"CSV row {number} has an invalid object name")
        if any(len(value) > CATALOG_TEXT_MAX_LENGTH for value in values[1:]):
            raise ValueError(f"CSV row {number} contains an overlong field")
        coordinate_error = _coordinate_error(values[1], values[2])
        if coordinate_error:
            raise ValueError(f"CSV row {number} ({values[0]}): {coordinate_error}")
        items.append((values[0], values[1], values[2], values[3], values[4]))
    return items


def _catalog_lookup(name: str) -> tuple[dict[str, str], int]:
    """Resolves `name` to RA/Dec via CDS Sesame, reusing the same
    firmware/ui/search.py SmartSearch the on-device SmartSearch feature
    uses, for prefilling the catalog item add/edit forms. Returns either
    ({"name", "ra", "dec", "type"}, 200) or ({"error"}, 404/502)."""
    try:
        result = SmartSearch().resolve_online(name)
    except (requests.RequestException, ParseError, DefusedXmlException, ValueError) as exc:
        logger.warning("CATALOG-LOOKUP-001 online lookup failed for %r: %s", name, exc)
        return {"error": "Online lookup failed -- check the device's network connection."}, 502
    if result is None:
        return {"error": f'No match found for "{name}".'}, 404
    return {"name": result.name, "ra": result.ra, "dec": result.dec, "type": result.type}, 200
