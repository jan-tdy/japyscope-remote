import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "install" / "wifi-switch.sh"

pytestmark = pytest.mark.skipif(
    os.geteuid() != 0 or shutil.which("bash") is None, reason="wifi-switch.sh requires root and bash",
)


def run_switch(tmp_path, slot, profiles):
    """Runs wifi-switch.sh against a fake nmcli; returns the nmcli calls made."""
    backend = tmp_path / "network-backend"
    backend.write_text("JAPYSCOPE_NETWORK_BACKEND=networkmanager\n")
    script = tmp_path / "wifi-switch.sh"
    script.write_text(SCRIPT.read_text().replace("/etc/japyscope/network-backend", str(backend)))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "nmcli.log"
    nmcli = bin_dir / "nmcli"
    listing = "\\n".join(profiles)
    nmcli.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        f'if [[ "$*" == "-t -f NAME connection show" ]]; then printf "{listing}\\n"; fi\n'
    )
    nmcli.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    subprocess.run(["bash", str(script), slot], check=True, env=env, timeout=10)
    return log.read_text().splitlines() if log.exists() else []


def test_switching_back_to_primary_restores_the_setup_profile(tmp_path):
    calls = run_switch(tmp_path, "primary", ["JapyScope client", "JapyScope client 2"])
    assert "connection modify JapyScope client 2 connection.autoconnect no" in calls
    assert "connection modify JapyScope client connection.autoconnect yes" in calls
    assert "connection up id JapyScope client ifname wlan0" in calls


def test_primary_without_a_setup_profile_only_drops_secondary(tmp_path):
    calls = run_switch(tmp_path, "primary", ["preconfigured", "JapyScope client 2"])
    assert "connection down id JapyScope client 2" in calls
    assert not any("connection.autoconnect yes" in call for call in calls)


def test_switching_to_secondary_disables_the_setup_profile(tmp_path):
    calls = run_switch(tmp_path, "secondary", ["JapyScope client", "JapyScope client 2"])
    assert "connection modify JapyScope client 2 connection.autoconnect yes" in calls
    assert "connection modify JapyScope client connection.autoconnect no" in calls
    assert "connection up id JapyScope client 2 ifname wlan0" in calls
