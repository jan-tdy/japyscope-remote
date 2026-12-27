"""Journal parsing, log bundles and the support e-mail/issue links."""
from __future__ import annotations

import logging
import re
import subprocess
import platform
import socket
import urllib.parse

from webui.sysinfo import get_system_telemetry

logger = logging.getLogger(__name__)


DEVELOPER_EMAIL = "j44soft@gmail.com"


ISSUES_NEW_URL = "https://github.com/jan-tdy/japyscope-remote/issues/new"


MAILTO_MAX_LENGTH = 1800


LOG_BUNDLE_UNITS = ["japyscope-app", "japyscope-webui", "japyscope-wifi-ap", "japyscope-splash", "japyscope-update"]


_SECRET_RE = re.compile(
    r"""(?ix)(
        (?<![a-z])(?:password|passwd|passphrase|psk|secret\w*|token|access[_ -]?code)["']?\s*[=:]\s*   # key=value, "key": "value"
      | --(?:password|passwd|passphrase|psk|secret\w*|token)(?:=|\s+)                                  # CLI flags
      | (?<![a-z])access[_ -]?code\s+                                                                  # "access code 123456"
      | \bbearer\s+
    )("[^"]*"|'[^']*'|[^\s,}]+)"""
)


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
                # Only an explicit "[level]" / "level:" prefix is a marker to strip;
                # a bare leading word ("Error handling failed") is message text.
                if level_match.start() == 0 and (level_match.group("bracket") or level_match.group("plain")):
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
