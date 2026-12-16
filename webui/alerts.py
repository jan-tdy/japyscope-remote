"""The controller's fatal-crash alert shown on every page."""
from __future__ import annotations

from typing import Optional

from shared.db import SettingsRepo, StateRepo
from shared.version import current_version
from webui.journal import build_crash_issue_url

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
