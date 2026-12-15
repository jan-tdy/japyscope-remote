"""Server-rendered JapyScope administration UI."""
from __future__ import annotations

import argparse
import csv
import io
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import platform
import socket
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from defusedxml.common import DefusedXmlException
from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.routing import IntegerConverter
from xml.etree.ElementTree import ParseError

from firmware.indi.manager import DEFAULT_DRIVER_BINARY, find_driver_child
from firmware.ui.i18n import DEFAULT_LANGUAGE, LANGUAGES
from firmware.ui.i18n import t as translate
from firmware.ui.menu import MENU_KEYS, MENU_ORDER_SETTING, menu_order, serialize_menu_order
from firmware.ui.search import SmartSearch
from firmware.ui.themes import DEFAULT_THEME, THEMES
from shared import astro
from shared.db import (
    AccessCodeRepo, CatalogRepo, HARDWARE_COMPONENTS, SettingsRepo, StateRepo, TelescopeEventOutboxRepo,
    TelescopePairingRepo, db_session,
)
from shared.scripts import custom_scripts_dir, list_custom_scripts, list_official_scripts
from shared.version import current_version
from shared.visual_astro import AUTH_FAILED_SETTING as VISUAL_ASTRO_AUTH_FAILED_SETTING, VisualAstroClient

logger = logging.getLogger(__name__)
DEVELOPER_EMAIL = "j44soft@gmail.com"
ISSUES_NEW_URL = "https://github.com/jan-tdy/japyscope-remote/issues/new"
MAILTO_MAX_LENGTH = 1800
LOG_BUNDLE_UNITS = ["japyscope-app", "japyscope-webui", "japyscope-wifi-ap", "japyscope-splash", "japyscope-update"]
_SECRET_RE = re.compile(r"(?i)((?<![a-z])(?:password|passwd|passphrase|psk|secret\w*|token|access[_ -]?code)\s*[=:]\s*)\S+")
# How long a Visual Astro pairing code stays valid once shown on the
# Connectors page (TelescopePairingRepo.start()'s ttl_seconds).
VISUAL_ASTRO_PAIRING_TTL_SECONDS = 600
# Visual Astro's own web app, for the Connectors page's "Open" link.
VISUAL_ASTRO_WEB_URL = "https://visastro-dev.bombol.space"

MAX_UPLOAD_BYTES = 1_000_000
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 30

_JOURNAL_LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}[T ][^\s]+|"
    r"[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})"
    r"\s+\S+\s+(?P<unit>[^:\s]+):\s?(?P<message>.*)$"
)
_LEVEL_RE = re.compile(
    r"^\s*(?:\[(?P<bracket>emerg|alert|crit(?:ical)?|err(?:or)?|warning|warn|notice|info|debug)\]"
    r"|(?P<plain>emerg|alert|crit(?:ical)?|err(?:or)?|warning|warn|notice|info|debug)\s*[:\]])"
    r"|(?:^|[-*:\s])(?P<embedded>emerg|alert|crit(?:ical)?|err(?:or)?|warning|warn|notice|info|debug)(?=[-*:\s]|$)",
    re.IGNORECASE,
)
_PRIORITY_RE = re.compile(r"^\s*priority\s*[=:]\s*([0-7])(?:\s|$)", re.IGNORECASE)
_LEVEL_NAMES = {
    "emerg": "error", "alert": "error", "crit": "error", "critical": "error",
    "err": "error", "error": "error", "warning": "warning", "warn": "warning",
    "notice": "info", "info": "info", "debug": "info",
}
_PRIORITY_LEVELS = {"0": "error", "1": "error", "2": "error", "3": "error",
                    "4": "warning", "5": "info", "6": "info", "7": "info"}


def parse_journal_entries(log_text: str) -> list[dict[str, str]]:
    """Parse journalctl's default short output while retaining each raw entry."""
    entries: list[dict[str, str]] = []
    for line in log_text.splitlines():
        match = _JOURNAL_LINE_RE.match(line)
        if match:
            message = match.group("message")
            level_match = _LEVEL_RE.search(message)
            priority_match = _PRIORITY_RE.match(message)
            if level_match:
                level = _LEVEL_NAMES[(level_match.group("bracket") or level_match.group("plain") or level_match.group("embedded")).lower()]
                if level_match.start() == 0:
                    message = message[level_match.end():].lstrip()
            elif priority_match:
                level = _PRIORITY_LEVELS[priority_match.group(1)]
                message = message[priority_match.end():].lstrip()
            else:
                level = "info"
            identifier = match.group("unit")
            unit = re.sub(r"\[\d+\]$", "", identifier)
            entries.append({
                "timestamp": match.group("timestamp"),
                "unit": unit,
                "level": level,
                "message": message,
                "raw": line,
                "details": "",
            })
        elif entries:
            entries[-1]["raw"] += "\n" + line
            entries[-1]["details"] += ("\n" if entries[-1]["details"] else "") + line
        else:
            entries.append({
                "timestamp": "", "unit": "journalctl", "level": "info",
                "message": line, "raw": line, "details": "",
            })
    return entries


def collect_journal(active_units: list[str], lines: int) -> tuple[str, str]:
    """Newest `lines` journal entries for the units, oldest-on-top, plus the
    reason retrieval failed ("" when it didn't)."""
    args = []
    for u in active_units:
        args.extend(["-u", u])
    # --reverse forces journalctl to seek from the tail and collect
    # backward, guaranteeing the newest N entries. Without it, -n
    # combined with multiple -u filters is unreliable on some systemd
    # versions (it can return the OLDEST N matches instead) — the
    # Lines dropdown was cutting off the newest entries, not the
    # oldest. Output comes back newest-first; reversed below to
    # restore the usual oldest-on-top display order.
    args.extend(["--reverse", "-n", str(lines), "--no-pager"])

    permission_hints = (
        "Hint: You are currently not seeing messages",
        "Permission denied",
        "No journal files were opened due to insufficient permissions",
    )

    def run_journalctl(use_sudo: bool) -> subprocess.CompletedProcess:
        command = (["sudo", "-n"] if use_sudo else []) + ["journalctl"] + args
        return subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)

    # The webui service account has no journal/adm group membership (see
    # install/systemd/japyscope-webui.service) — the plain call below
    # almost always needs the sudo fallback. We still try it first so a
    # future group grant works without a sudo hop, but the real bug this
    # replaces was swallowing every failure (bad sudoers, no tty, sudo
    # itself missing) into a generic "no entries" message that hid a real
    # permission problem from whoever was looking at Diagnostics.
    raw = ""
    failure_detail = ""
    direct = None
    try:
        direct = run_journalctl(use_sudo=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.exception("journalctl failed")
        failure_detail = "journalctl failed; see server log for details"

    needs_sudo = True
    if direct is not None:
        raw = (direct.stdout or "").strip()
        direct_err = (direct.stderr or "").strip()
        needs_sudo = (
            direct.returncode != 0
            or not raw
            or any(hint in raw or hint in direct_err for hint in permission_hints)
        )

    if needs_sudo:
        try:
            sudo_proc = run_journalctl(use_sudo=True)
        except (OSError, subprocess.SubprocessError) as exc:
            if not raw:
                logger.exception("sudo journalctl failed")
                failure_detail = "sudo journalctl failed; see server log for details"
        else:
            if sudo_proc.returncode == 0:
                raw = (sudo_proc.stdout or "").strip()
                failure_detail = ""
            elif not raw:
                failure_detail = (
                    (sudo_proc.stderr or "").strip()
                    or f"sudo journalctl exited with status {sudo_proc.returncode}"
                )

    log_text = raw

    if log_text:
        cleaned = [
            line for line in log_text.splitlines()
            if not line.strip().startswith("Hint: You are currently not seeing messages")
            and not line.strip().startswith("Users in the 'adm' or 'systemd-journal' group")
        ]
        # --reverse above made journalctl emit entries newest-first; flip
        # back to the usual oldest-on-top, newest-on-bottom reading order.
        # An entry's continuation lines are indented and stay with it.
        entries: list[list[str]] = []
        for line in cleaned:
            if entries and line[:1] in (" ", "\t"):
                entries[-1].append(line)
            else:
                entries.append([line])
        log_text = "\n".join(line for entry in reversed(entries) for line in entry).strip()
    return log_text, failure_detail


def redact_secrets(text: str) -> str:
    return _SECRET_RE.sub(r"\1<redacted>", text)


def build_log_bundle(version: str, log_text: str, failure_detail: str) -> str:
    try:
        uptime = get_system_telemetry()["uptime"]
    except Exception:
        uptime = "N/A"
    header = [
        "JapyScope Remote log bundle",
        f"Version: {version}",
        f"Host: {socket.gethostname()}",
        f"Platform: {platform.platform()}",
        f"Uptime: {uptime}",
        "",
    ]
    body = log_text or f"No log entries. {failure_detail}".strip()
    return redact_secrets("\n".join(header) + body) + "\n"


def build_mailto(version: str, log_text: str) -> str:
    """mailto: cannot carry attachments, so the body only holds the version
    and the newest warning/error lines; the full bundle is downloaded
    separately. Stays under MAILTO_MAX_LENGTH once percent-encoded."""
    subject = f"JapyScope Remote logs ({version}, {socket.gethostname()})"
    intro = f"Version: {version}\nFull log bundle attached (downloaded from Diagnostics).\n\nRecent warnings/errors:\n"
    errors = [
        line for line in redact_secrets(log_text).splitlines()
        if re.search(r"\b(error|warning|critical)\b|[A-Z]{2,5}-\d{3}", line, re.IGNORECASE)
    ]
    chosen: list[str] = []
    for line in reversed(errors[-15:]):
        candidate = intro + "\n".join([line[:200], *chosen])
        if len(build_mailto_url(subject, candidate)) > MAILTO_MAX_LENGTH:
            break
        chosen.insert(0, line[:200])
    return build_mailto_url(subject, intro + "\n".join(chosen))


def build_mailto_url(subject: str, body: str) -> str:
    query = urllib.parse.urlencode({"subject": subject, "body": body}, quote_via=urllib.parse.quote)
    return f"mailto:{DEVELOPER_EMAIL}?{query}"


def build_issue_url(version: str) -> str:
    query = urllib.parse.urlencode(
        {"template": "bug_report.yml", "component": "Web UI (webui/)", "version": version},
        quote_via=urllib.parse.quote,
    )
    return f"{ISSUES_NEW_URL}?{query}"


def build_crash_issue_url(version: str, code: str) -> str:
    query = urllib.parse.urlencode(
        {"template": "bug_report.yml", "title": f"[{code}] japyscope-app crashed", "version": version},
        quote_via=urllib.parse.quote,
    )
    return f"{ISSUES_NEW_URL}?{query}"


FATAL_ALERT_ACK_SETTING = "fatal_alert_ack"


def _fatal_alert(conn) -> Optional[dict]:
    """The controller's last crash (written by firmware.main) until the owner dismisses it."""
    state = StateRepo(conn)
    code = state.get("last_fatal_code", "")
    at = state.get("last_fatal_at", "")
    if not code or SettingsRepo(conn).get(FATAL_ALERT_ACK_SETTING, "") == at:
        return None
    try:
        when = float(at)
    except ValueError:
        when = 0.0
    return {
        "code": code,
        "detail": state.get("last_fatal_detail", ""),
        "at": when,
        "id": at,
        "issue_url": build_crash_issue_url(current_version() or "dev", code),
    }


def get_system_telemetry() -> dict[str, str]:
    telemetry = {
        "cpu_temp": "N/A",
        "cpu_load": "N/A",
        "ram_usage": "N/A",
        "disk_usage": "N/A",
        "uptime": "N/A",
    }
    # CPU Temp
    try:
        temp_val = None
        if os.path.exists("/sys/class/thermal/thermal_zone0/temp"):
            with open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="utf-8") as f:
                raw = f.read().strip()
                if raw and raw.isdigit():
                    t = float(raw) / 1000.0
                    if t > 0:
                        temp_val = f"{t:.1f}°C"
        if not temp_val:
            try:
                proc = subprocess.run(
                    ["vcgencmd", "measure_temp"],
                    capture_output=True,
                    text=True,
                    timeout=1,
                    check=False,
                )
                if proc.stdout and "temp=" in proc.stdout:
                    temp_val = proc.stdout.strip().replace("temp=", "").replace("'", "°")
            except Exception:
                pass
        if temp_val:
            telemetry["cpu_temp"] = temp_val
    except Exception:
        pass

    # CPU Load
    try:
        l1, l5, l15 = os.getloadavg()
        telemetry["cpu_load"] = f"{l1:.2f}, {l5:.2f}, {l15:.2f}"
    except Exception:
        pass

    # RAM
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            lines = f.readlines()
        info = {}
        for line in lines:
            parts = line.split(":")
            if len(parts) == 2:
                info[parts[0].strip()] = int(parts[1].split()[0])
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        pct = int(used_kb / total_kb * 100) if total_kb else 0
        telemetry["ram_usage"] = f"{used_kb // 1024} MB / {total_kb // 1024} MB ({pct}%)"
    except Exception:
        pass

    # Disk
    try:
        usage = shutil.disk_usage("/")
        used_gb = (usage.total - usage.free) / (1024**3)
        total_gb = usage.total / (1024**3)
        pct = int((usage.total - usage.free) / usage.total * 100) if usage.total else 0
        telemetry["disk_usage"] = f"{used_gb:.1f} GB / {total_gb:.1f} GB ({pct}%)"
    except Exception:
        pass

    # Uptime
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            secs = float(f.readline().split()[0])
        mins, secs = divmod(int(secs), 60)
        hours, mins = divmod(mins, 60)
        days, hours = divmod(hours, 24)
        if days > 0:
            telemetry["uptime"] = f"{days}d {hours}h {mins}m"
        elif hours > 0:
            telemetry["uptime"] = f"{hours}h {mins}m"
        else:
            telemetry["uptime"] = f"{mins}m"
    except Exception:
        pass

    return telemetry


def _default_wifi_configurator(ssid: str, password: str, slot: str = "primary") -> None:
    subprocess.run(
        ["sudo", "/usr/local/sbin/japyscope-wifi", "--slot", slot, ssid],
        input=password + "\n", text=True, check=True, timeout=30,
    )


ACTION_EARLY_FAILURE_WAIT_S = 2.0


def _default_action_runner(command: list[str]) -> None:
    """Starts `command` in the background, raising CalledProcessError if it
    fails straight away (e.g. sudo refusing a missing sudoers grant); a
    command still running after the short wait is left to finish on its own."""
    process = subprocess.Popen(command, start_new_session=True)
    try:
        returncode = process.wait(timeout=ACTION_EARLY_FAILURE_WAIT_S)
    except subprocess.TimeoutExpired:
        return
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, command)


def _local_ip() -> str:
    # UDP "connect" never sends a packet -- just asks the routing table
    # which local address would be used, which is all we need here.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "unknown"
    finally:
        sock.close()


def _visual_astro_client(settings: SettingsRepo) -> VisualAstroClient:
    return VisualAstroClient(
        project_url=settings.get("visual_astro_project_url", "") or VisualAstroClient().project_url,
        anon_key=settings.get("visual_astro_anon_key", "") or VisualAstroClient().anon_key,
    )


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


WIFI_CREDENTIALS_MESSAGE = "Enter an SSID (up to 32 bytes) and a password of 8 to 63 characters."


def _wifi_credentials_valid(ssid: str, password: str) -> bool:
    """The limits install/wifi-config.sh enforces (WPA passphrase: 8-63)."""
    return bool(ssid) and len(ssid.encode("utf-8")) <= 32 and 8 <= len(password) <= 63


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


def _controls_state(repo: SettingsRepo) -> dict:
    """The Android app's Controls tab -- physical-controller-only settings
    (display language/theme, sudo password, maintenance scripts) that have
    no other HTTP exposure. Excludes backlight and mount
    interface/Bluetooth pairing: those live entirely in the controller
    process's own runtime state (hardware HAL, live INDI connection), which
    this Flask process has no handle on."""
    return {
        "language": repo.get("language", DEFAULT_LANGUAGE),
        "languages": [{"code": code, "label": label} for label, code in LANGUAGES],
        "theme": repo.get("ui_theme", DEFAULT_THEME),
        "themes": [{"key": theme.key, "label": theme.label} for theme in THEMES],
        "sudo_password_is_default": repo.get("sudo_password_is_default") == "1",
        "custom_scripts": list_custom_scripts(),
        "official_scripts": _safe_list_official_scripts(),
    }

# Commands system() (and the JSON API's equivalent) may queue. Keyed by the
# same "action" value the Web UI's System page forms and the Android app's
# JSON API both submit.
SYSTEM_COMMANDS = {
    # The controller's IndiServerManager watchdog respawns indiserver
    # (and its driver) a few seconds after it dies.
    "restart-indi": ["pkill", "-x", "indiserver"],
    "restart-controller": ["sudo", "systemctl", "restart", "japyscope-app.service"],
    "wifi-setup": ["sudo", "/usr/local/sbin/japyscope-wifi-ap", "--force"],
    "update-now": ["sudo", "systemctl", "start", "japyscope-update-now.service"],
    "reboot": ["sudo", "systemctl", "reboot"],
    "poweroff": ["sudo", "systemctl", "poweroff"],
}

UPDATE_SCOPES = ("apt", "fw")
UPDATE_UNITS = ("japyscope-update-now.service", "japyscope-update.service")


def _update_unit_active() -> bool:
    """True while the manual or the scheduled updater unit is active (the latter publishes no state)."""
    try:
        return any(
            subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0
            for unit in UPDATE_UNITS
        )
    except OSError:
        return False


def _update_busy(conn) -> bool:
    return _update_status(conn)["running"] or _update_unit_active()


def _update_status(conn) -> dict:
    """Progress the update unit (install/update.py run-scoped) publishes to `state.update_*`."""
    state = StateRepo(conn)
    status = state.get("update_status", "") or ""
    age = time.time() - (state.get_updated_at("update_status") or 0)
    running = status == "running" and age < 3 * 3600
    if running and age > 60:
        try:
            running = any(
                subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0
                for unit in UPDATE_UNITS
            )
        except OSError:
            pass
    return {
        "running": running,
        "step": state.get("update_step", "") or "",
        "phase": state.get("update_phase", "") or "",
        "tag": state.get("update_tag", "") or "",
        "error": state.get("update_error", "") or "",
        "apt_error": state.get("update_apt_error", "") or "",
        "scope": [s for s in (state.get("update_scope", "") or "").split(",") if s],
        "result": state.get("update_result", "") or "",
        "result_at": state.get("update_result_at", "") or "",
        "version": current_version() or "dev",
    }


# Header the Android app (android/) sends on every mutating JSON API request.
# Standing in for the HTML pages' csrf_token field, which a JSON caller has no
# session-backed form to carry: a cross-site page can submit a form without
# JavaScript, but can't attach a custom header to it, so this still rules out
# a browser blindly replaying the app's session cookie into these routes.
ANDROID_API_HEADER = "X-Japyscope-App"
ANDROID_API_HEADER_VALUE = "android"


_FILENAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9 _.-]+")


def _safe_download_filename(name: str, extension: str) -> str:
    """A Content-Disposition filename derived from arbitrary user text (a
    catalog name can be almost anything up to 80 chars) -- strips
    whatever could break the header (quotes, control characters, CRLF)
    or be awkward to save as a literal filename. Never empty."""
    cleaned = _FILENAME_UNSAFE_RE.sub("_", name).strip(" ._") or "catalog"
    return f"{cleaned}{extension}"


CATALOG_TEXT_MAX_LENGTH = 1000  # type and note; the CSV importer rejects longer fields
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
        if number == 1 and row and row[0].strip().casefold() == "name":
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


def validate_settings_form(form) -> tuple[dict[str, str], list[str]]:
    """The submitted editable settings (fields left out of the form are not
    touched) and one error message per invalid field."""
    values = {key: form[key].strip() for key in SETTINGS_FIELDS if key in form}
    errors = []
    for key, (label, low, high, high_exclusive) in SETTINGS_NUMBER_RANGES.items():
        if key not in values:
            continue
        try:
            number = float(values[key])
        except ValueError:
            errors.append(f"{label} must be a number.")
            continue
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


def indi_process_status() -> dict[str, bool]:
    """Whether the indiserver and mount driver processes are alive. Both run
    as children of the controller's IndiServerManager under the same
    account as the Web UI, so pgrep can see them without privileges."""
    try:
        result = subprocess.run(["pgrep", "-x", "indiserver"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        return {"indiserver": False, "driver": False}
    pids = [int(line) for line in result.stdout.split() if line.isdigit()] if result.returncode == 0 else []
    # Not `pgrep -x <driver>`: process names are truncated to 15 characters, so it never matches.
    try:
        driver = any(find_driver_child(pid, DEFAULT_DRIVER_BINARY) is not None for pid in pids)
    except OSError:
        driver = False
    return {"indiserver": bool(pids), "driver": driver}


# "wake_access_code" (shared.db.StateRepo) asks firmware/ui/controller.py to
# wake the e-ink display and show the current Wi-Fi/Web access code, so
# nobody has to walk over to the device just to read it off before logging
# in. Rate-limited to this one shared window regardless of how many clients
# or IPs ask -- a script hammering the login page from the LAN must not be
# able to keep forcing the display to refresh (docs/CODES.md's access-code
# section: a deterrent-level control, not something worth a per-request
# cryptographic check).
WAKE_ACCESS_CODE_INTERVAL_SECONDS = 600


def request_access_code_wake(conn: sqlite3.Connection) -> None:
    runtime = StateRepo(conn)
    last = runtime.get("wake_access_code")
    now = time.time()
    if last is not None:
        try:
            if now - float(last) < WAKE_ACCESS_CODE_INTERVAL_SECONDS:
                return
        except ValueError:
            pass
    runtime.set("wake_access_code", str(now))


def create_app(
    db_path: Optional[str] = None,
    wifi_configurator: Callable[..., None] = _default_wifi_configurator,
    action_runner: Callable[[list[str]], None] = _default_action_runner,
) -> Flask:
    app = Flask(__name__)
    app.url_map.converters["rowid"] = _RowIdConverter
    app.config.update(
        DATABASE=db_path or os.environ.get("JAPYSCOPE_DB_PATH", "/var/lib/japyscope/japyscope.db"),
        # Whatever level this process actually started at (main()'s --log-level/
        # JAPYSCOPE_LOG_LEVEL, via logging.basicConfig() before create_app() is
        # called) -- settings()'s debug_logging toggle restores this on turn-off
        # rather than hardcoding INFO.
        BASE_LOG_LEVEL=logging.getLogger().level,
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SECRET_KEY=os.environ.get("JAPYSCOPE_SECRET_KEY") or secrets.token_hex(32),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # 14 days: long enough that a legitimate user (Android app or browser) isn't bounced back
        # to the access-code screen between visits, short enough to bound a stolen cookie's
        # lifetime. A `japyscope-webui` service restart (new random SECRET_KEY, see below)
        # invalidates every outstanding session regardless of this.
        PERMANENT_SESSION_LIFETIME=timedelta(days=14),
        # release.yml packs the signed Android app into the release tree next to webui/.
        ANDROID_APP_DIR=os.environ.get(
            "JAPYSCOPE_ANDROID_APP_DIR",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "android-app"),
        ),
    )
    # A service restart while Settings -> Debug logging was already on must
    # not silently drop back to the process's base level until the next
    # unrelated settings() save happens to run.
    with db_session(app.config["DATABASE"]) as conn:
        if SettingsRepo(conn).get("debug_logging", "0") == "1":
            logging.getLogger().setLevel(logging.DEBUG)
    attempts: dict[str, dict[str, float]] = {}
    attempts_lock = threading.Lock()

    def auth_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("authenticated"):
                if request.path.startswith("/api/v1/"):
                    return jsonify(error="Not logged in."), 401
                return redirect(url_for("login"))
            return view(*args, **kwargs)
        return wrapped

    @app.before_request
    def verify_csrf():
        if request.method != "POST":
            return None
        if request.path.startswith("/api/v1/"):
            # JSON requests have no session-backed form to carry csrf_token
            # in; the Android app's custom header stands in for it instead
            # (see ANDROID_API_HEADER's docstring above).
            if request.headers.get(ANDROID_API_HEADER) != ANDROID_API_HEADER_VALUE:
                abort(400, "Missing app header")
            return None
        supplied = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not supplied or not expected or not secrets.compare_digest(supplied, expected):
            abort(400, "Invalid CSRF token")
        return None

    def consume_access_code(code: str, address: str) -> tuple[bool, Optional[str], int]:
        """Validates+consumes a login code under the per-address lockout
        shared by the HTML login page and the JSON API. Returns
        (ok, error_message, http_status); error_message is None on success."""
        now = time.monotonic()
        with attempts_lock:
            for stale_address, stale_record in list(attempts.items()):
                if now - stale_record.get("last_attempt", now) > 600:
                    del attempts[stale_address]
            record = attempts.setdefault(address, {"count": 0, "until": 0, "last_attempt": now})
            record["last_attempt"] = now
            if record["until"] > now:
                return False, f"Locked out. Try again in {int(record['until'] - now) + 1}s.", 429
            # The attempt is counted before the code is checked: concurrent
            # requests that all pass the lock test above must not each get a
            # free guess while the first ones are still in the database.
            record["count"] += 1
            attempt = record["count"]
            if attempt > MAX_LOGIN_ATTEMPTS:
                return False, "Too many attempts in progress. Try again shortly.", 429
        with db_session(app.config["DATABASE"]) as conn:
            codes = AccessCodeRepo(conn)
            codes.purge_expired()
            valid = bool(code) and codes.consume(code)
        with attempts_lock:
            record = attempts[address]
            if not valid:
                if attempt >= MAX_LOGIN_ATTEMPTS:
                    record.update(count=0, until=now + LOCKOUT_SECONDS)
                    return False, "5 wrong attempts — locked out for 30 seconds.", 429
                return False, f"Wrong or expired code ({attempt}/5 attempts).", 401
            record.update(count=0, until=0, last_attempt=now)
        return True, None, 200

    @app.context_processor
    def common_template_values():
        token = session.setdefault("csrf_token", secrets.token_urlsafe(24))
        fatal_alert = None
        if session.get("authenticated"):
            with db_session(app.config["DATABASE"]) as conn:
                fatal_alert = _fatal_alert(conn)
        return {
            "fatal_alert": fatal_alert,
            "csrf_token": token,
            "telemetry": get_system_telemetry(),
            # Set by the Android wrapper app's WebView (see android/), which
            # appends this token to its User-Agent so templates can drop the
            # in-page header/chrome that the native app already provides.
            "app_mode": "JapyScopeApp/" in request.headers.get("User-Agent", ""),
        }

    @app.route("/", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            if not session.get("authenticated"):
                with db_session(app.config["DATABASE"]) as conn:
                    request_access_code_wake(conn)
            return render_template("login.html")
        address = request.remote_addr or "unknown"
        code = request.form.get("code", "").strip()
        ok, message, status = consume_access_code(code, address)
        if not ok:
            flash(message, "error")
            return render_template("login.html"), status
        session.clear()
        session.permanent = True
        session["authenticated"] = True
        session["csrf_token"] = secrets.token_urlsafe(24)
        return redirect(url_for("status"))

    @app.route("/healthz")
    def healthz():
        with db_session(app.config["DATABASE"]) as conn:
            conn.execute("SELECT 1").fetchone()
        return jsonify(status="ok")

    # Unauthenticated: the Android app checks for its own update before anyone logs in.
    @app.route("/app/version.json")
    def android_app_version():
        response = send_from_directory(app.config["ANDROID_APP_DIR"], "version.json", mimetype="application/json")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.route("/app/latest.apk")
    def android_app_apk():
        return send_from_directory(
            app.config["ANDROID_APP_DIR"], "japyscope.apk",
            mimetype="application/vnd.android.package-archive",
            as_attachment=True, download_name="japyscope.apk",
        )

    @app.route("/sw.js")
    def service_worker():
        # Served at the site root, not /static/sw.js: a service worker's
        # maximum allowed scope defaults to its own script's directory,
        # and Flask's static route sends no Service-Worker-Allowed header
        # to widen it -- base.html registers this with scope '/', which
        # the browser rejects outright unless the script itself already
        # lives at '/'.
        response = send_from_directory(app.static_folder, "sw.js")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.route("/logout", methods=["POST"])
    @auth_required
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        try:
            client_ip = ipaddress.ip_address(request.remote_addr or "")
        except ValueError:
            abort(403)
        if client_ip not in ipaddress.ip_network("192.168.4.0/24") and not app.testing:
            abort(403)
        if request.method == "POST":
            ssid = request.form.get("ssid", "").strip()
            password = request.form.get("password", "")
            if not _wifi_credentials_valid(ssid, password):
                flash(WIFI_CREDENTIALS_MESSAGE, "error")
            else:
                try:
                    wifi_configurator(ssid, password)
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.error("WIFI-001 Wi-Fi configuration failed: %s", exc)
                    flash("Wi-Fi configuration failed; check Diagnostics.", "error")
                else:
                    with db_session(app.config["DATABASE"]) as conn:
                        repo = SettingsRepo(conn)
                        repo.set("wifi_ssid", ssid)
                        repo.set("wifi_active_slot", "primary")
                    flash(f"Connecting to {ssid}. Rejoin that network to continue.", "ok")
        return render_template("setup.html")

    @app.route("/status", methods=["GET", "POST"])
    @auth_required
    def status():
        if request.method == "POST":
            session["live_position"] = request.form.get("action") == "start"
            return redirect(url_for("status"))
        with db_session(app.config["DATABASE"]) as conn:
            state_repo = StateRepo(conn)
            values = _public_state(state_repo.all())
            # diagnostics_polled_at is written unconditionally on every
            # successful _refresh_diagnostics() read -- unlike the actual
            # value keys (indi_time_utc etc.), which only write when the
            # value changed, and so would freeze this timestamp if the
            # driver kept reporting the same TIME_UTC. None means never
            # successfully polled.
            diagnostics_at = state_repo.get_updated_at("diagnostics_polled_at")
        diagnostics_label = (
            datetime.fromtimestamp(diagnostics_at, tz=timezone.utc).strftime("%H:%M:%S UTC")
            if diagnostics_at is not None else "never"
        )
        return render_template(
            "status.html", state=values, live=session.get("live_position", False), indi=indi_process_status(),
            diagnostics_updated_at=diagnostics_label,
        )

    @app.route("/catalog")
    @auth_required
    def catalog():
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            catalogs = [(row, repo.list_items(row["id"])) for row in repo.list_catalogs()]
        return render_template("catalog.html", catalogs=catalogs)

    @app.route("/catalog/create", methods=["POST"])
    @auth_required
    def catalog_create():
        name = request.form.get("name", "").strip()
        if not name or len(name) > 80: abort(400, "Catalog name is required and must be at most 80 characters")
        try:
            with db_session(app.config["DATABASE"]) as conn: CatalogRepo(conn).create_catalog(name)
        except sqlite3.IntegrityError:
            flash("A catalog with that name already exists.", "error")
        return redirect(url_for("catalog"))

    @app.route("/catalog/<rowid:catalog_id>/rename", methods=["POST"])
    @auth_required
    def catalog_rename(catalog_id: int):
        name = request.form.get("name", "").strip()
        if not name or len(name) > 80: abort(400)
        try:
            with db_session(app.config["DATABASE"]) as conn:
                repo = CatalogRepo(conn)
                if repo.get_catalog(catalog_id) is None: abort(404)
                repo.rename_catalog(catalog_id, name)
        except sqlite3.IntegrityError:
            flash("A catalog with that name already exists.", "error")
        return redirect(url_for("catalog"))

    @app.route("/catalog/<rowid:catalog_id>/delete", methods=["POST"])
    @auth_required
    def catalog_delete(catalog_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None: abort(404)
            repo.delete_catalog(catalog_id)
        return redirect(url_for("catalog"))

    @app.route("/catalog/<rowid:catalog_id>/items", methods=["POST"])
    @auth_required
    def item_add(catalog_id: int):
        name = request.form.get("name", "").strip()
        if not name or len(name) > 120: abort(400)
        coordinate_error = _coordinate_error(request.form.get("ra", "").strip(), request.form.get("dec", "").strip())
        coordinate_error = coordinate_error or _item_text_error(request.form.get("type", "").strip(), request.form.get("note", "").strip())
        if coordinate_error:
            flash(f"{name}: {coordinate_error}. Nothing was saved.", "error")
            return redirect(url_for("catalog"))
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None: abort(404)
            repo.add_item(catalog_id, name, request.form.get("ra", "").strip(), request.form.get("dec", "").strip(), request.form.get("type", "").strip(), request.form.get("note", "").strip())
        return redirect(url_for("catalog"))

    @app.route("/catalog/items/<rowid:item_id>/delete", methods=["POST"])
    @auth_required
    def item_delete(item_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None: abort(404)
            repo.delete_item(item_id)
        return redirect(url_for("catalog"))

    @app.route("/catalog/items/<rowid:item_id>/edit", methods=["POST"])
    @auth_required
    def item_edit(item_id: int):
        name = request.form.get("name", "").strip()
        if not name or len(name) > 120: abort(400)
        coordinate_error = _coordinate_error(request.form.get("ra", "").strip(), request.form.get("dec", "").strip())
        coordinate_error = coordinate_error or _item_text_error(request.form.get("type", "").strip(), request.form.get("note", "").strip())
        if coordinate_error:
            flash(f"{name}: {coordinate_error}. Nothing was saved.", "error")
            return redirect(url_for("catalog"))
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None: abort(404)
            repo.update_item(item_id, name, request.form.get("ra", "").strip(), request.form.get("dec", "").strip(), request.form.get("type", "").strip(), request.form.get("note", "").strip())
        return redirect(url_for("catalog"))

    @app.route("/catalog/lookup")
    @auth_required
    def catalog_lookup():
        name = request.args.get("name", "").strip()
        if not name or len(name) > 120:
            return jsonify(error="Enter an object name to look up"), 400
        payload, status = _catalog_lookup(name)
        return jsonify(payload), status

    @app.route("/catalog/import-template")
    @auth_required
    def catalog_import_template():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["name", "ra", "dec", "type", "note"])
        writer.writerow(["M31", "00:42:44", "+41:16:09", "Galaxy", "Andromeda Galaxy"])
        writer.writerow(["M42", "05:35:17", "-05:23:28", "Nebula", "Orion Nebula"])
        return Response(
            buffer.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=japyscope-catalog-import-template.csv"},
        )

    @app.route("/catalog/<rowid:catalog_id>/export")
    @auth_required
    def catalog_export(catalog_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            row = repo.get_catalog(catalog_id)
            if row is None: abort(404)
            items = repo.list_items(catalog_id)
        filename = _safe_download_filename(row["name"], ".csv")
        return Response(
            _catalog_csv_rows(items),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/catalog/<rowid:catalog_id>/import", methods=["POST"])
    @auth_required
    def catalog_import(catalog_id: int):
        try:
            items = _parse_catalog_csv(request.files.get("file"))
        except ValueError as exc:
            abort(400, str(exc))
        merge = request.form.get("merge") == "1"
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None: abort(404)
            if merge:
                inserted, updated = repo.merge_items(catalog_id, items)
                flash(f"Imported {inserted} new object(s), updated {updated} existing.", "ok")
            else:
                repo.add_items(catalog_id, items)
                flash(f"Imported {len(items)} object(s).", "ok")
        return redirect(url_for("catalog"))

    @app.route("/connectors")
    @auth_required
    def connectors():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            linked = bool(settings.get("visual_astro_device_token"))
            auth_failed = linked and settings.get(VISUAL_ASTRO_AUTH_FAILED_SETTING) == "1"
            pairing = TelescopePairingRepo(conn).current()
            queued = TelescopeEventOutboxRepo(conn).count()
        remaining = max(0, int(pairing["expires_at"] - time.time())) if pairing is not None else 0
        return render_template(
            "connectors.html",
            visual_astro_linked=linked,
            visual_astro_auth_failed=auth_failed,
            visual_astro_queued=queued,
            visual_astro_code=(pairing["code"] if pairing is not None else None),
            visual_astro_remaining=remaining,
            visual_astro_web_url=VISUAL_ASTRO_WEB_URL,
            device_ip=_local_ip(),
        )

    @app.route("/connectors/visual-astro/start", methods=["POST"])
    @auth_required
    def visual_astro_pair_start():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            client = _visual_astro_client(settings)
            # pairing_id and code are both minted by Visual Astro itself, not
            # here -- telescope-pair-init has no auth, so a value this device
            # picked and merely reported the hash of could be pre-empted by
            # anyone else calling the same endpoint first (see its docstring).
            result = client.pair_init()
            if result is None:
                flash("Could not reach Visual Astro — check the network and try again.", "error")
                return redirect(url_for("connectors"))
            TelescopePairingRepo(conn).start(result.pairing_id, result.code, VISUAL_ASTRO_PAIRING_TTL_SECONDS)
        return redirect(url_for("connectors"))

    @app.route("/connectors/visual-astro/poll", methods=["POST"])
    @auth_required
    def visual_astro_pair_poll():
        with db_session(app.config["DATABASE"]) as conn:
            pairing_repo = TelescopePairingRepo(conn)
            pairing = pairing_repo.current()
            if pairing is None:
                return jsonify(status="expired")
            settings = SettingsRepo(conn)
            result = _visual_astro_client(settings).pair_fetch(pairing["pairing_id"])
            if result.status == "claimed" and result.device_token:
                settings.set("visual_astro_device_token", result.device_token)
                settings.set("visual_astro_linked_at", str(time.time()))
                settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
                pairing_repo.clear()
                return jsonify(status="claimed")
            if result.status == "expired":
                pairing_repo.clear()
                return jsonify(status="expired")
        return jsonify(status="pending")

    @app.route("/connectors/visual-astro/disconnect", methods=["POST"])
    @auth_required
    def visual_astro_disconnect():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            token = settings.get("visual_astro_device_token")
            if token:
                # Best-effort: the local link is cleared either way below --
                # a revoke that fails to reach Visual Astro must not leave
                # the owner stuck "connected" here with no way out.
                _visual_astro_client(settings).revoke(token)
            settings.set("visual_astro_device_token", "")
            settings.set("visual_astro_linked_at", "")
            settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
        flash("Visual Astro disconnected.", "ok")
        return redirect(url_for("connectors"))

    def _apply_debug_logging(enabled: bool) -> None:
        logging.getLogger().setLevel(logging.DEBUG if enabled else app.config["BASE_LOG_LEVEL"])

    @app.route("/settings", methods=["GET", "POST"])
    @auth_required
    def settings():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                submitted, errors = validate_settings_form(request.form)
                toggles = {f"hw_sim_{name}": "1" if request.form.get(f"hw_sim_{name}") == "1" else "0" for name in HARDWARE_COMPONENTS}
                toggles["joystick_enabled"] = "1" if request.form.get("joystick_enabled") == "1" else "0"
                toggles["debug_logging"] = "1" if request.form.get("debug_logging") == "1" else "0"
                if errors:
                    # Nothing is saved; the form comes back with what was typed so it can be fixed.
                    for message in errors:
                        flash(message, "error")
                    values = {**repo.all(), **submitted, **toggles}
                    return render_template(
                        "settings.html", settings=values, hardware_components=HARDWARE_COMPONENTS,
                        menu_items=_menu_items(repo),
                    ), 400
                for key, value in {**submitted, **toggles}.items():
                    repo.set(key, value)
                # Applies to this process immediately -- the controller is a
                # separate process that picks up the same setting on its own
                # slow poll (see ControllerUI._poll_debug_logging()).
                _apply_debug_logging(toggles["debug_logging"] == "1")
                flash("Settings saved. Restart the controller for hardware changes to take effect.", "ok")
                return redirect(url_for("settings"))
            values = repo.all()
            items = _menu_items(repo)
        return render_template("settings.html", settings=values, hardware_components=HARDWARE_COMPONENTS, menu_items=items)

    @app.route("/settings/menu-order", methods=["POST"])
    @auth_required
    def settings_menu_order():
        key = request.form.get("key", "")
        move = request.form.get("move", "")
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            order = list(menu_order(repo.get(MENU_ORDER_SETTING, "")))
            if move == "reset":
                order = list(MENU_KEYS)
            elif key in order and move in ("up", "down"):
                index = order.index(key)
                other = index - 1 if move == "up" else index + 1
                if 0 <= other < len(order):
                    order[index], order[other] = order[other], order[index]
            else:
                abort(400)
            repo.set(MENU_ORDER_SETTING, serialize_menu_order(order))
        flash("Menu order saved. Restart the controller (System page) to apply it.", "ok")
        return redirect(url_for("settings") + "#menu-order")

    @app.route("/diagnostics")
    @auth_required
    def diagnostics():
        unit_arg = request.args.get("unit", "all").strip().lower()
        lines_arg = request.args.get("lines", "100").strip()
        try:
            lines = max(10, min(1000, int(lines_arg)))
        except ValueError:
            lines = 100

        unit_mapping = {
            "all": ["japyscope-app", "japyscope-webui", "japyscope-wifi-ap", "japyscope-splash", "japyscope-update"],
            "app": ["japyscope-app"],
            "webui": ["japyscope-webui"],
            "wifi": ["japyscope-wifi-ap"],
            "splash": ["japyscope-splash"],
            "update": ["japyscope-update"],
        }
        active_units = unit_mapping.get(unit_arg, unit_mapping["all"])
        log_text, failure_detail = collect_journal(active_units, lines)

        if not log_text:
            header = f"-- No log entries found for {' + '.join(active_units)} (last {lines} lines) --"
            if failure_detail:
                log_text = f"{header}\nLog retrieval failed: {failure_detail}"
            else:
                log_text = f"{header}\nThe selected services may not have generated journal entries yet."

        version = current_version() or "dev"
        return render_template(
            "diagnostics.html",
            logs=log_text,
            mailto_url=build_mailto(version, log_text),
            issue_url=build_issue_url(version),
            # Newest-first for the structured list -- the raw log above
            # stays oldest-on-top (the usual journalctl reading order);
            # parsing first and reversing the resulting entries (rather
            # than the raw lines) keeps each multi-line entry's own
            # internal line order intact.
            entries=list(reversed(parse_journal_entries(log_text))),
            selected_unit=unit_arg,
            selected_lines=lines,
        )

    @app.route("/diagnostics/logs.txt")
    @auth_required
    def diagnostics_bundle():
        log_text, failure_detail = collect_journal(LOG_BUNDLE_UNITS, 300)
        bundle = build_log_bundle(current_version() or "dev", log_text, failure_detail)
        return Response(
            bundle,
            mimetype="text/plain",
            headers={"Content-Disposition": 'attachment; filename="japyscope-logs.txt"'},
        )

    @app.route("/api/telemetry")
    @auth_required
    def api_telemetry():
        return jsonify(get_system_telemetry())

    @app.route("/system", methods=["GET", "POST"])
    @auth_required
    def system():
        commands = SYSTEM_COMMANDS
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                action = request.form.get("action", "")
                if action == "configure-wifi-secondary":
                    ssid = request.form.get("ssid", "").strip()
                    password = request.form.get("password", "")
                    if not _wifi_credentials_valid(ssid, password):
                        flash(WIFI_CREDENTIALS_MESSAGE, "error")
                    else:
                        try:
                            wifi_configurator(ssid, password, "secondary")
                        except (OSError, subprocess.SubprocessError) as exc:
                            logger.error("WIFI-001 secondary Wi-Fi configuration failed: %s", exc)
                            flash("Wi-Fi configuration failed; check Diagnostics.", "error")
                        else:
                            repo.set("wifi_ssid_secondary", ssid)
                            flash(
                                f"Secondary network saved as {ssid}. It won't connect on its own — "
                                "switch to it from the controller's Dev Tools (code 5001) when you're "
                                "actually in range.",
                                "ok",
                            )
                elif action == "configure-mount-wifi":
                    host = request.form.get("mount_wifi_host", "").strip()
                    try:
                        ipaddress.ip_address(host)
                    except ValueError:
                        flash("Enter a valid IPv4/IPv6 address (e.g. 192.168.4.1 for the mount's own hotspot, or its LAN IP in Station mode).", "error")
                    else:
                        repo.set("mount_wifi_host", host)
                        flash(
                            f"Mount WiFi IP saved as {host}. Select WiFi on the controller's "
                            "Dev Tools (code 9600) to actually connect.",
                            "ok",
                        )
                elif action in commands:
                    if action == "update-now":
                        if _update_busy(conn):
                            flash("An update is already running.", "error")
                            return redirect(url_for("system"))
                        repo.set("update_scope_request", ",".join(UPDATE_SCOPES))
                    try:
                        action_runner(commands[action])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("SYS-991 system action %s failed: %s", action, exc)
                        flash(f"System action failed: {action}. Check Diagnostics.", "error")
                    else:
                        flash(f"System action queued: {action}.", "ok")
                else: abort(400)
                return redirect(url_for("system"))
            primary_ssid = repo.get("wifi_ssid", "")
            secondary_ssid = repo.get("wifi_ssid_secondary", "")
            active_slot = repo.get("wifi_active_slot", "primary")
            mount_wifi_host = repo.get("mount_wifi_host", "")
        return render_template(
            "system.html",
            primary_ssid=primary_ssid,
            secondary_ssid=secondary_ssid,
            active_slot=active_slot,
            mount_wifi_host=mount_wifi_host,
        )

    # ------------------------------------------------------------------
    # JSON API for the native Android app (android/). Same session-cookie
    # auth and database as the pages above; see ANDROID_API_HEADER for why
    # these skip the form csrf_token check instead of requiring one.
    # ------------------------------------------------------------------

    @app.route("/api/v1/session")
    def api_session():
        authenticated = bool(session.get("authenticated"))
        if not authenticated:
            with db_session(app.config["DATABASE"]) as conn:
                request_access_code_wake(conn)
        return jsonify(authenticated=authenticated)

    @app.route("/api/v1/login", methods=["POST"])
    def api_login():
        payload = _json_payload()
        code = str(payload.get("code", "")).strip()
        ok, message, status = consume_access_code(code, request.remote_addr or "unknown")
        if not ok:
            return jsonify(error=message), status
        session.clear()
        session.permanent = True
        session["authenticated"] = True
        return jsonify(ok=True)

    @app.route("/api/v1/logout", methods=["POST"])
    @auth_required
    def api_logout():
        session.clear()
        return jsonify(ok=True)

    @app.route("/api/v1/status", methods=["GET", "POST"])
    @auth_required
    def api_status():
        if request.method == "POST":
            payload = _json_payload()
            session["live_position"] = payload.get("action") == "start"
        with db_session(app.config["DATABASE"]) as conn:
            state = _public_state(StateRepo(conn).all())
        return jsonify(
            state=state,
            indi=indi_process_status(),
            live=session.get("live_position", False),
            telemetry=get_system_telemetry(),
        )

    def _serialize_catalog(conn, row) -> dict:
        repo = CatalogRepo(conn)
        return {**dict(row), "items": [dict(item) for item in repo.list_items(row["id"])]}

    @app.route("/api/v1/catalog", methods=["GET", "POST"])
    @auth_required
    def api_catalog():
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                name = str(payload.get("name", "")).strip()
                if not name or len(name) > 80:
                    return jsonify(error="Catalog name is required and must be at most 80 characters"), 400
                try:
                    catalog_id = repo.create_catalog(name)
                except sqlite3.IntegrityError:
                    return jsonify(error="A catalog with that name already exists."), 409
                return jsonify(_serialize_catalog(conn, repo.get_catalog(catalog_id)))
            catalogs = [_serialize_catalog(conn, row) for row in repo.list_catalogs()]
        return jsonify(catalogs=catalogs)

    @app.route("/api/v1/catalog/<rowid:catalog_id>/rename", methods=["POST"])
    @auth_required
    def api_catalog_rename(catalog_id: int):
        payload = _json_payload()
        name = str(payload.get("name", "")).strip()
        if not name or len(name) > 80:
            return jsonify(error="Catalog name is required and must be at most 80 characters"), 400
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            try:
                repo.rename_catalog(catalog_id, name)
            except sqlite3.IntegrityError:
                return jsonify(error="A catalog with that name already exists."), 409
        return jsonify(ok=True)

    @app.route("/api/v1/catalog/<rowid:catalog_id>/delete", methods=["POST"])
    @auth_required
    def api_catalog_delete(catalog_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            repo.delete_catalog(catalog_id)
        return jsonify(ok=True)

    @app.route("/api/v1/catalog/<rowid:catalog_id>/items", methods=["POST"])
    @auth_required
    def api_item_add(catalog_id: int):
        payload = _json_payload()
        name = str(payload.get("name", "")).strip()
        if not name or len(name) > 120:
            return jsonify(error="Object name is required and must be at most 120 characters"), 400
        coordinate_error = _coordinate_error(str(payload.get("ra", "")).strip(), str(payload.get("dec", "")).strip())
        coordinate_error = coordinate_error or _item_text_error(str(payload.get("type", "")).strip(), str(payload.get("note", "")).strip())
        if coordinate_error:
            return jsonify(error=coordinate_error), 400
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            item_id = repo.add_item(
                catalog_id, name,
                str(payload.get("ra", "")).strip(), str(payload.get("dec", "")).strip(),
                str(payload.get("type", "")).strip(), str(payload.get("note", "")).strip(),
            )
            item = repo.get_item(item_id)
        return jsonify(dict(item))

    @app.route("/api/v1/catalog/items/<rowid:item_id>/edit", methods=["POST"])
    @auth_required
    def api_item_edit(item_id: int):
        payload = _json_payload()
        name = str(payload.get("name", "")).strip()
        if not name or len(name) > 120:
            return jsonify(error="Object name is required and must be at most 120 characters"), 400
        coordinate_error = _coordinate_error(str(payload.get("ra", "")).strip(), str(payload.get("dec", "")).strip())
        coordinate_error = coordinate_error or _item_text_error(str(payload.get("type", "")).strip(), str(payload.get("note", "")).strip())
        if coordinate_error:
            return jsonify(error=coordinate_error), 400
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None:
                return jsonify(error="Object not found"), 404
            repo.update_item(
                item_id, name,
                str(payload.get("ra", "")).strip(), str(payload.get("dec", "")).strip(),
                str(payload.get("type", "")).strip(), str(payload.get("note", "")).strip(),
            )
            item = repo.get_item(item_id)
        return jsonify(dict(item))

    @app.route("/api/v1/catalog/items/<rowid:item_id>/delete", methods=["POST"])
    @auth_required
    def api_item_delete(item_id: int):
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_item(item_id) is None:
                return jsonify(error="Object not found"), 404
            repo.delete_item(item_id)
        return jsonify(ok=True)

    @app.route("/api/v1/catalog/lookup")
    @auth_required
    def api_catalog_lookup():
        name = request.args.get("name", "").strip()
        if not name or len(name) > 120:
            return jsonify(error="Enter an object name to look up"), 400
        payload, status = _catalog_lookup(name)
        return jsonify(payload), status

    @app.route("/api/v1/catalog/<rowid:catalog_id>/import", methods=["POST"])
    @auth_required
    def api_catalog_import(catalog_id: int):
        try:
            items = _parse_catalog_csv(request.files.get("file"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        merge = request.form.get("merge") == "1"
        with db_session(app.config["DATABASE"]) as conn:
            repo = CatalogRepo(conn)
            if repo.get_catalog(catalog_id) is None:
                return jsonify(error="Catalog not found"), 404
            if merge:
                inserted, updated = repo.merge_items(catalog_id, items)
                return jsonify(ok=True, inserted=inserted, updated=updated)
            repo.add_items(catalog_id, items)
        return jsonify(ok=True, imported=len(items))

    @app.route("/alerts/dismiss", methods=["POST"])
    @auth_required
    def dismiss_fatal_alert():
        with db_session(app.config["DATABASE"]) as conn:
            SettingsRepo(conn).set(FATAL_ALERT_ACK_SETTING, request.form.get("id", ""))
        return redirect(url_for("status"))

    @app.route("/api/v1/alerts")
    @auth_required
    def api_alerts():
        with db_session(app.config["DATABASE"]) as conn:
            return jsonify(fatal=_fatal_alert(conn))

    @app.route("/api/v1/alerts/dismiss", methods=["POST"])
    @auth_required
    def api_dismiss_fatal_alert():
        payload = _json_payload()
        with db_session(app.config["DATABASE"]) as conn:
            SettingsRepo(conn).set(FATAL_ALERT_ACK_SETTING, str(payload.get("id", "")))
        return jsonify(ok=True)

    @app.route("/api/v1/connectors")
    @auth_required
    def api_connectors():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            linked = bool(settings.get("visual_astro_device_token"))
            auth_failed = linked and settings.get(VISUAL_ASTRO_AUTH_FAILED_SETTING) == "1"
            pairing = TelescopePairingRepo(conn).current()
            outbox = TelescopeEventOutboxRepo(conn)
            queued = outbox.count()
            queued_events = [
                {"object": row["object_name"], "started_at": row["started_at"], "ended_at": row["ended_at"]}
                for row in outbox.list_batch(25)
            ]
        remaining = max(0, int(pairing["expires_at"] - time.time())) if pairing is not None else 0
        return jsonify(
            visual_astro={
                "linked": linked,
                "auth_failed": auth_failed,
                "queued": queued,
                "queued_events": queued_events,
                "code": pairing["code"] if pairing is not None else None,
                "remaining": remaining,
            },
            device_ip=_local_ip(),
        )

    @app.route("/api/v1/connectors/visual-astro/start", methods=["POST"])
    @auth_required
    def api_visual_astro_pair_start():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            result = _visual_astro_client(settings).pair_init()
            if result is None:
                return jsonify(error="Could not reach Visual Astro — check the network and try again."), 502
            TelescopePairingRepo(conn).start(result.pairing_id, result.code, VISUAL_ASTRO_PAIRING_TTL_SECONDS)
        return jsonify(code=result.code, remaining=VISUAL_ASTRO_PAIRING_TTL_SECONDS)

    @app.route("/api/v1/connectors/visual-astro/poll", methods=["POST"])
    @auth_required
    def api_visual_astro_pair_poll():
        with db_session(app.config["DATABASE"]) as conn:
            pairing_repo = TelescopePairingRepo(conn)
            pairing = pairing_repo.current()
            if pairing is None:
                return jsonify(status="expired")
            settings = SettingsRepo(conn)
            result = _visual_astro_client(settings).pair_fetch(pairing["pairing_id"])
            if result.status == "claimed" and result.device_token:
                settings.set("visual_astro_device_token", result.device_token)
                settings.set("visual_astro_linked_at", str(time.time()))
                settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
                pairing_repo.clear()
                return jsonify(status="claimed")
            if result.status == "expired":
                pairing_repo.clear()
                return jsonify(status="expired")
        return jsonify(status="pending")

    @app.route("/api/v1/connectors/visual-astro/disconnect", methods=["POST"])
    @auth_required
    def api_visual_astro_disconnect():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            token = settings.get("visual_astro_device_token")
            if token:
                _visual_astro_client(settings).revoke(token)
            settings.set("visual_astro_device_token", "")
            settings.set("visual_astro_linked_at", "")
            settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
        return jsonify(ok=True)

    @app.route("/api/v1/settings", methods=["GET", "POST"])
    @auth_required
    def api_settings():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                values_in: dict[str, str] = {}
                for key in SETTINGS_FIELDS:
                    if key in payload:
                        values_in[key] = str(payload[key])
                for key in TOGGLE_FIELDS:
                    if key in payload:
                        values_in[key] = "1" if payload[key] in (True, "1", 1) else "0"
                submitted, errors = validate_settings_form(values_in)
                if errors:
                    return jsonify(errors=errors), 400
                # Only what the client sent is written: a partial update must
                # not switch off the toggles it left out.
                toggles = {key: values_in[key] for key in TOGGLE_FIELDS if key in values_in}
                for key, value in {**submitted, **toggles}.items():
                    repo.set(key, value)
                if "debug_logging" in toggles:
                    _apply_debug_logging(toggles["debug_logging"] == "1")
            return jsonify(settings=_public_settings(repo), hardware_components=list(HARDWARE_COMPONENTS))

    @app.route("/api/v1/system", methods=["GET", "POST"])
    @auth_required
    def api_system():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                action = str(payload.get("action", ""))
                if action == "configure-wifi-secondary":
                    ssid = str(payload.get("ssid", "")).strip()
                    password = str(payload.get("password", ""))
                    if not _wifi_credentials_valid(ssid, password):
                        return jsonify(error=WIFI_CREDENTIALS_MESSAGE), 400
                    try:
                        wifi_configurator(ssid, password, "secondary")
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("WIFI-001 secondary Wi-Fi configuration failed: %s", exc)
                        return jsonify(error="Wi-Fi configuration failed; check Diagnostics."), 502
                    repo.set("wifi_ssid_secondary", ssid)
                    return jsonify(ok=True, message=f"Secondary network saved as {ssid}.")
                if action == "configure-mount-wifi":
                    host = str(payload.get("mount_wifi_host", "")).strip()
                    try:
                        ipaddress.ip_address(host)
                    except ValueError:
                        return jsonify(error="Enter a valid IPv4/IPv6 address."), 400
                    repo.set("mount_wifi_host", host)
                    return jsonify(ok=True, message=f"Mount WiFi IP saved as {host}.")
                if action == "update-now":
                    requested = payload.get("scope", list(UPDATE_SCOPES))
                    if not isinstance(requested, list) or any(s not in UPDATE_SCOPES for s in requested):
                        return jsonify(error="Unknown update scope."), 400
                    if not requested:
                        return jsonify(ok=True, message="Nothing to update on the device.")
                    if _update_busy(conn):
                        return jsonify(error="An update is already running."), 409
                    repo.set("update_scope_request", ",".join(requested))
                if action in SYSTEM_COMMANDS:
                    try:
                        action_runner(SYSTEM_COMMANDS[action])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("SYS-991 system action %s failed: %s", action, exc)
                        return jsonify(error=f"System action failed: {action}. Check Diagnostics."), 502
                    return jsonify(ok=True, message=f"System action queued: {action}.")
                return jsonify(error="Unknown action"), 400
            return jsonify(
                primary_ssid=repo.get("wifi_ssid", ""),
                secondary_ssid=repo.get("wifi_ssid_secondary", ""),
                active_slot=repo.get("wifi_active_slot", "primary"),
                mount_wifi_host=repo.get("mount_wifi_host", ""),
                version=current_version() or "dev",
            )

    @app.route("/api/v1/update/status")
    @auth_required
    def api_update_status():
        with db_session(app.config["DATABASE"]) as conn:
            return jsonify(_update_status(conn))

    @app.route("/api/v1/controls", methods=["GET", "POST"])
    @auth_required
    def api_controls():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                action = str(payload.get("action", ""))
                if action == "set-language":
                    language = str(payload.get("language", ""))
                    if language not in (code for _, code in LANGUAGES):
                        return jsonify(error="Unknown language."), 400
                    repo.set("language", language)
                elif action == "set-theme":
                    theme = str(payload.get("theme", ""))
                    if theme not in (t.key for t in THEMES):
                        return jsonify(error="Unknown theme."), 400
                    repo.set("ui_theme", theme)
                elif action == "set-sudo-password":
                    code = str(payload.get("code", ""))
                    if not (code.isascii() and code.isdigit() and len(code) == 4):
                        return jsonify(error="Enter a 4-digit code."), 400
                    repo.set_password("sudo_password", code)
                    repo.set("sudo_password_is_default", "0")
                    StateRepo(conn).delete("sudo_password_first_boot")
                elif action == "run-custom-script":
                    name = str(payload.get("name", ""))
                    if name not in list_custom_scripts():
                        return jsonify(error="Unknown script."), 400
                    try:
                        action_runner(["/bin/sh", str(custom_scripts_dir() / name)])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("CTRL-001 custom script %s failed: %s", name, exc)
                        return jsonify(error=f"Script failed: {name}. Check Diagnostics."), 502
                elif action == "run-official-script":
                    name = str(payload.get("name", ""))
                    if name not in _safe_list_official_scripts():
                        return jsonify(error="Unknown script, or the official script list is currently unavailable."), 400
                    try:
                        action_runner(["sudo", "/usr/local/sbin/japyscope-run-official-script", "run", name])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("CTRL-002 official script %s failed: %s", name, exc)
                        return jsonify(error=f"Script failed: {name}. Check Diagnostics."), 502
                else:
                    return jsonify(error="Unknown action"), 400
            return jsonify(_controls_state(repo))

    @app.route("/api/v1/diagnostics")
    @auth_required
    def api_diagnostics():
        unit_arg = request.args.get("unit", "all").strip().lower()
        lines_arg = request.args.get("lines", "100").strip()
        try:
            lines = max(10, min(1000, int(lines_arg)))
        except ValueError:
            lines = 100
        unit_mapping = {
            "all": ["japyscope-app", "japyscope-webui", "japyscope-wifi-ap", "japyscope-splash", "japyscope-update"],
            "app": ["japyscope-app"],
            "webui": ["japyscope-webui"],
            "wifi": ["japyscope-wifi-ap"],
            "splash": ["japyscope-splash"],
            "update": ["japyscope-update"],
        }
        active_units = unit_mapping.get(unit_arg, unit_mapping["all"])
        log_text, failure_detail = collect_journal(active_units, lines)
        if not log_text:
            header = f"-- No log entries found for {' + '.join(active_units)} (last {lines} lines) --"
            log_text = f"{header}\nLog retrieval failed: {failure_detail}" if failure_detail else \
                f"{header}\nThe selected services may not have generated journal entries yet."
        version = current_version() or "dev"
        return jsonify(
            entries=list(reversed(parse_journal_entries(log_text))),
            selected_unit=unit_arg,
            selected_lines=lines,
            mailto_url=build_mailto(version, log_text),
            issue_url=build_issue_url(version),
        )

    if os.environ.get("JAPYSCOPE_DEV_MODE") == "1":
        @app.cli.command("gen-code")
        def gen_code_command():
            """Dev/test only (requires JAPYSCOPE_DEV_MODE=1): generate a
            Web UI access code over SSH, without the physical e-ink
            controller. Mirrors exactly what Menu -> Wi-Fi / Web Access
            does on real hardware (firmware/ui/controller.py) — a random
            6-digit code, valid 10 minutes."""
            code = f"{secrets.randbelow(900000) + 100000}"
            with db_session(app.config["DATABASE"]) as conn:
                AccessCodeRepo(conn).issue(code, 600)
            print(f"Web UI access code: {code} (valid 10 minutes)")

    return app


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="JapyScope Remote Web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db")
    parser.add_argument(
        "--log-level",
        default=os.environ.get("JAPYSCOPE_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Overridable via JAPYSCOPE_LOG_LEVEL (e.g. in /etc/japyscope/environment), same as "
        "firmware/main.py -- Settings -> Debug logging raises this at runtime without restarting.",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    create_app(args.db).run(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
