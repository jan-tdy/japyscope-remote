import os
import stat
import subprocess
from pathlib import Path

import pytest

INSTALL = Path(__file__).resolve().parents[1] / "install"


def _run(tmp_path, script_name, args, *, failing_up, existing=(), stdin=""):
    """Run a Wi-Fi helper against a fake nmcli; return (returncode, nmcli calls)."""
    script = (INSTALL / script_name).read_text()
    backend = tmp_path / "network-backend"
    backend.write_text("JAPYSCOPE_NETWORK_BACKEND=networkmanager\n")
    patched = tmp_path / script_name
    patched.write_text(
        script.replace("$EUID -ne 0", "0 -ne 0").replace("/etc/japyscope/network-backend", str(backend))
    )
    log = tmp_path / "nmcli.log"
    nmcli = tmp_path / "bin" / "nmcli"
    nmcli.parent.mkdir()
    listing = "".join(f"  echo '{name}'\n" for name in existing)
    nmcli.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> {log}\n'
        'if [[ $1 == -t ]]; then\n' + listing + "  exit 0\nfi\n"
        f'if [[ "$*" == "connection up id {failing_up} ifname wlan0" ]]; then exit 4; fi\n'
        "exit 0\n"
    )
    nmcli.chmod(nmcli.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{nmcli.parent}:{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(patched), *args], env=env, input=stdin, capture_output=True, text=True
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return result.returncode, calls


def test_primary_join_failure_brings_the_setup_ap_back(tmp_path):
    # Wrong password / out of range must not leave the device with no network at all.
    rc, calls = _run(
        tmp_path, "wifi-config.sh", ["HomeNet"], failing_up="JapyScope client", stdin="wrong-password"
    )
    assert rc != 0
    assert calls[-1] == "connection up id JapyScope Setup"


def test_primary_join_failure_leaves_the_broken_profile_off_autoconnect(tmp_path):
    rc, calls = _run(
        tmp_path, "wifi-config.sh", ["HomeNet"], failing_up="JapyScope client", stdin="wrong-password"
    )
    assert rc != 0
    # autoconnect "yes" is only applied after the join succeeded.
    assert not any("autoconnect yes" in call for call in calls)


def test_primary_join_success_still_enables_autoconnect(tmp_path):
    rc, calls = _run(tmp_path, "wifi-config.sh", ["HomeNet"], failing_up="nothing", stdin="good-password")
    assert rc == 0
    up = calls.index("connection up id JapyScope client ifname wlan0")
    assert "connection modify JapyScope client connection.autoconnect yes" in calls[up:]
    assert "connection modify JapyScope client 2 connection.autoconnect no" in calls[up:]
    assert "connection up id JapyScope Setup" not in calls


def test_secondary_switch_failure_does_not_disable_the_working_network(tmp_path):
    rc, calls = _run(
        tmp_path,
        "wifi-switch.sh",
        ["secondary"],
        failing_up="JapyScope client 2",
        existing=["JapyScope client", "JapyScope client 2"],
    )
    assert rc != 0
    assert not any("autoconnect no" in call for call in calls)
    assert not any("autoconnect yes" in call for call in calls)


def test_secondary_switch_success_flips_autoconnect_after_the_join(tmp_path):
    rc, calls = _run(
        tmp_path,
        "wifi-switch.sh",
        ["secondary"],
        failing_up="nothing",
        existing=["JapyScope client", "JapyScope client 2"],
    )
    assert rc == 0
    up = calls.index("connection up id JapyScope client 2 ifname wlan0")
    assert "connection modify JapyScope client 2 connection.autoconnect yes" in calls[up:]
    assert "connection modify JapyScope client connection.autoconnect no" in calls[up:]
