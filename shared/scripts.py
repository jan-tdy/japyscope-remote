"""Listing the maintenance scripts an authenticated owner may run --
shared between the hand controller's Dev Tools menu (Dev Tools codes
9955/9956 in firmware/ui/controller.py) and the Web UI's JSON API
(webui/routes/system.py's /api/v1/controls), so both enumerate the exact same
scripts the exact same way instead of drifting apart.

Running a script stays with each caller: the controller fires scripts
directly (subprocess.Popen, tied into its own UI feedback), while the Web
UI's JSON API runs them through its injectable action_runner (see
SYSTEM_COMMANDS in webui/sysinfo.py) for consistency with its other system
actions and easier testing.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def custom_scripts_dir() -> Path:
    return Path(os.environ.get("JAPYSCOPE_CUSTOM_SCRIPTS_DIR", str(Path.home() / "custom")))


def list_custom_scripts() -> list[str]:
    try:
        return sorted(p.name for p in custom_scripts_dir().glob("*.sh") if p.is_file())
    except OSError:
        return []


def list_official_scripts() -> list[str]:
    """Fetched from github.com/japyscope/scripts and only ever run after
    their checksum is verified against that repo's own SHA256SUMS
    (install/official-script-runner.sh does both the listing and the
    verification -- this just asks it what's there). Raises OSError or
    subprocess.SubprocessError on failure; callers decide the fallback."""
    result = subprocess.run(
        ["sudo", "/usr/local/sbin/japyscope-run-official-script", "list"],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return sorted(line.strip() for line in result.stdout.splitlines() if line.strip())
