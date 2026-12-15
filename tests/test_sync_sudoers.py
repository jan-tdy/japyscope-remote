import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "install" / "sync-system-files.sh"


def _sudoers_block():
    script = SCRIPT.read_text()
    start = script.index("sudoers_tmp=$(mktemp /etc/sudoers.d/")
    end = script.index("trap - EXIT", start) + len("trap - EXIT")
    return script[start:end]


def _run(tmp_path, visudo_ok):
    sudoers_d = tmp_path / "sudoers.d"
    sudoers_d.mkdir()
    live = sudoers_d / "japyscope"
    live.write_text("previous valid grant\n")
    block = _sudoers_block().replace("/etc/sudoers.d", str(sudoers_d))
    script = f"set -euo pipefail\nvisudo() {{ {'true' if visudo_ok else 'false'}; }}\n{block}\n"
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    return result, live, sudoers_d


def test_a_valid_sudoers_grant_replaces_the_live_file_atomically(tmp_path):
    result, live, sudoers_d = _run(tmp_path, visudo_ok=True)
    assert result.returncode == 0, result.stderr
    assert "japyscope ALL=(root) NOPASSWD:" in live.read_text()
    assert oct(live.stat().st_mode & 0o777) == "0o440"
    assert [p.name for p in sudoers_d.iterdir()] == ["japyscope"]


def test_an_invalid_sudoers_grant_never_replaces_the_live_file(tmp_path):
    # A broken file in /etc/sudoers.d breaks sudo for every user on the device.
    result, live, sudoers_d = _run(tmp_path, visudo_ok=False)
    assert result.returncode != 0
    assert live.read_text() == "previous valid grant\n"
    assert [p.name for p in sudoers_d.iterdir()] == ["japyscope"]
