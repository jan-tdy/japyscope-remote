"""Request parsing and validation shared by the HTML pages and the JSON API."""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import re
import subprocess
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import request
from werkzeug.routing import IntegerConverter

from firmware.ui.i18n import DEFAULT_LANGUAGE, LANGUAGES
from firmware.ui.i18n import t as translate
from firmware.ui.menu import MENU_ORDER_SETTING, menu_order
from firmware.ui.layouts import (
    CUSTOM_LAYOUTS_SETTING, DEFAULT_LAYOUT, LAYOUT_SETTING, MAX_CUSTOM_LAYOUTS, all_layouts,
    custom_layout_to_dict, load_custom_layouts,
)
from firmware.ui.themes import CUSTOM_THEMES_SETTING, DEFAULT_THEME, MAX_CUSTOM_THEMES, all_themes, custom_theme_to_dict, load_custom_themes
from shared.db import HARDWARE_COMPONENTS, SettingsRepo
from shared.scripts import list_custom_scripts, list_official_scripts

logger = logging.getLogger(__name__)


PARK_MODES = ("zenith", "home", "custom")


# (label, min, max, max exclusive). Longitude is this project's -180..180 east-positive
# convention (shared/astro.py); park alt/az are horizon-up degrees, az clockwise from north.
SETTINGS_NUMBER_RANGES = {
    "latitude": ("Latitude", -90.0, 90.0, False),
    "longitude": ("Longitude", -180.0, 180.0, False),
    "elevation_m": ("Elevation", -1000.0, 10000.0, False),
    "park_alt": ("Custom park altitude", 0.0, 90.0, False),
    "park_az": ("Custom park azimuth", 0.0, 360.0, True),
    "japyscope_min_duration_seconds": ("Minimum tracked duration", 0.0, 86400.0, False),
}


SETTINGS_FIELDS = (*SETTINGS_NUMBER_RANGES, "timezone", "park_mode")


TOGGLE_FIELDS = tuple(f"hw_sim_{name}" for name in HARDWARE_COMPONENTS) + ("joystick_enabled", "debug_logging")


def _menu_items(repo: SettingsRepo) -> list[tuple[str, str]]:
    """(key, English label) of the controller's Menu in its configured order."""
    return [(key, translate(key, "en")) for key in menu_order(repo.get(MENU_ORDER_SETTING, ""))]


WIFI_CREDENTIALS_MESSAGE = (
    "Enter an SSID (up to 32 bytes, no control characters) and a password of "
    "8 to 63 characters (printable ASCII only)."
)


def _text(value) -> str:
    """A JSON field as text: strings as-is, numbers via str(), and anything
    else (null, booleans, lists, objects) as "" -- str(None) would otherwise
    be stored as the literal name "None"."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _toggle_value(value) -> bool | None:
    """A JSON toggle as a bool, or None when it isn't recognisably one
    (so the API can answer 400 instead of silently switching it off)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no"):
            return False
    return None


def _wifi_credentials_valid(ssid: str, password: str) -> bool:
    """The limits install/wifi-config.sh enforces (WPA passphrase: 8-63).

    A WPA passphrase is 8-63 printable ASCII characters (0x20-0x7e); anything
    else (newlines, other control characters, non-ASCII) is rejected here
    instead of reaching nmcli, where a newline would be silently truncated or
    mangled. SSIDs may be any UTF-8 up to 32 bytes, but no control characters
    or line/paragraph separators."""
    if not ssid or len(ssid.encode("utf-8")) > 32:
        return False
    if any(unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp") for ch in ssid):
        return False
    return 8 <= len(password) <= 63 and all(0x20 <= ord(ch) <= 0x7E for ch in password)


class _RowIdConverter(IntegerConverter):
    """Path integer that fits SQLite's signed 64-bit INTEGER; larger ids 404."""

    def __init__(self, url_map):
        super().__init__(url_map, max=2**63 - 1)


def _json_payload() -> dict:
    """The request's JSON body, or {} when it is missing, not an object, or
    holds a string SQLite cannot store (a lone surrogate)."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {}
    try:
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return {}
    return payload


def _public_settings(repo: SettingsRepo) -> dict[str, str]:
    """The JSON API's view of `settings` -- the same fields settings.html
    actually renders (SETTINGS_FIELDS + TOGGLE_FIELDS), never the full
    `repo.all()`, which also holds secrets (sudo_password's hash,
    visual_astro_device_token, ...) that only belong on the server."""
    return {key: repo.get(key, "") for key in (*SETTINGS_FIELDS, *TOGGLE_FIELDS)}


# State keys that must never leave the device over HTTP.
_SECRET_STATE_KEYS = frozenset({"sudo_password_first_boot"})


def _public_state(values: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in values.items() if key not in _SECRET_STATE_KEYS}


def _safe_list_official_scripts() -> list[str]:
    try:
        return list_official_scripts()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("CTRL-002 could not list official scripts: %s", exc)
        return []


def _controls_state(repo: SettingsRepo, *, include_official_scripts: bool = False) -> dict:
    """The Android app's Controls tab -- physical-controller-only settings
    (display language/theme, sudo password, maintenance scripts) that have
    no other HTTP exposure. Excludes backlight and mount
    interface/Bluetooth pairing: those live entirely in the controller
    process's own runtime state (hardware HAL, live INDI connection), which
    this Flask process has no handle on.

    The official script list is fetched over the network (up to 15 s on a Pi
    without internet), so it is only included when asked for
    (``GET /api/v1/controls?scripts=official``); every other call, and every
    POST, answers immediately with ``official_scripts: []``."""
    return {
        "language": repo.get("language", DEFAULT_LANGUAGE),
        "languages": [{"code": code, "label": label} for label, code in LANGUAGES],
        "theme": repo.get("ui_theme", DEFAULT_THEME),
        "themes": [{"key": theme.key, "label": theme.label} for theme in all_themes(repo.get(CUSTOM_THEMES_SETTING, ""))],
        "custom_themes": [
            {"key": theme.key, **custom_theme_to_dict(theme)}
            for theme in load_custom_themes(repo.get(CUSTOM_THEMES_SETTING, ""))
        ],
        "max_custom_themes": MAX_CUSTOM_THEMES,
        "layout": repo.get(LAYOUT_SETTING, DEFAULT_LAYOUT),
        "layouts": [
            {"key": layout.key, "label": layout.label}
            for layout in all_layouts(repo.get(CUSTOM_LAYOUTS_SETTING, ""))
        ],
        "custom_layouts": [
            {"key": layout.key, **custom_layout_to_dict(layout)}
            for layout in load_custom_layouts(repo.get(CUSTOM_LAYOUTS_SETTING, ""))
        ],
        "max_custom_layouts": MAX_CUSTOM_LAYOUTS,
        "sudo_password_is_default": repo.get("sudo_password_is_default") == "1",
        "custom_scripts": list_custom_scripts(),
        "official_scripts": _safe_list_official_scripts() if include_official_scripts else [],
        "official_scripts_included": include_official_scripts,
    }


_PLAIN_NUMBER_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_IPV6_SCOPE_RE = re.compile(r"[A-Za-z0-9_.-]{1,15}")
MOUNT_HOST_MAX_LENGTH = 45


def valid_mount_host(host: str) -> bool:
    """An IPv4/IPv6 literal, optionally with a short interface scope ("fe80::1%wlan0").
    The value ends up in an indi_setprop argument, so the scope is kept to plain
    interface-name characters and the whole string to the length of the form field."""
    if not host or len(host) > MOUNT_HOST_MAX_LENGTH:
        return False
    address, _, scope = host.partition("%")
    if "%" in scope:
        return False
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    return not scope or (":" in address and _IPV6_SCOPE_RE.fullmatch(scope) is not None)


def validate_settings_form(form) -> tuple[dict[str, str], list[str]]:
    """The submitted editable settings (fields left out of the form are not
    touched) and one error message per invalid field."""
    values = {key: form[key].strip() for key in SETTINGS_FIELDS if key in form}
    errors = []
    for key, (label, low, high, high_exclusive) in SETTINGS_NUMBER_RANGES.items():
        if key not in values:
            continue
        # float() also accepts "1_0" and non-ASCII digits, which then read back as blank.
        if _PLAIN_NUMBER_RE.fullmatch(values[key]) is None:
            errors.append(f"{label} must be a number.")
            continue
        number = float(values[key])
        if not math.isfinite(number) or number < low or (number >= high if high_exclusive else number > high):
            upper = f"below {high:g}" if high_exclusive else f"at most {high:g}"
            errors.append(f"{label} must be at least {low:g} and {upper}.")
    if "park_mode" in values and values["park_mode"] not in PARK_MODES:
        errors.append(f"Park mode must be one of: {', '.join(PARK_MODES)}.")
    if "timezone" in values:
        try:
            ZoneInfo(values["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            errors.append("Timezone must be an IANA name such as Europe/Madrid or UTC.")
    return values, errors
