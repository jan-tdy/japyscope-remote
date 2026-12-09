import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "install" / "wifi-switch.sh"


def _run_primary(tmp_path, existing):
    script = SCRIPT.read_text()
    backend = tmp_path / "network-backend"
    backend.write_text("JAPYSCOPE_NETWORK_BACKEND=networkmanager\n")
    # Run unprivileged against a temp backend file and a fake nmcli.
    assert "$EUID -ne 0" in script and "/etc/japyscope/network-backend" in script
    patched = tmp_path / "wifi-switch.sh"
    patched.write_text(script.replace("$EUID -ne 0", "0 -ne 0").replace("/etc/japyscope/network-backend", str(backend)))
    log = tmp_path / "nmcli.log"
    nmcli = tmp_path / "bin" / "nmcli"
    nmcli.parent.mkdir()
    nmcli.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> {log}\n'
        'if [[ $1 == -t ]]; then\n'
        + "".join(f"  echo '{name}'\n" for name in existing)
        + "fi\n"
    )
    nmcli.chmod(nmcli.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{nmcli.parent}:{os.environ['PATH']}"}
    result = subprocess.run(["bash", str(patched), "primary"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return log.read_text().splitlines()


def test_primary_reenables_japyscope_client_when_present(tmp_path):
    calls = _run_primary(tmp_path, ["JapyScope client", "JapyScope client 2"])
    assert "connection modify JapyScope client connection.autoconnect yes" in calls
    assert "connection up id JapyScope client ifname wlan0" in calls


def test_primary_leaves_other_setups_alone_when_client_absent(tmp_path):
    calls = _run_primary(tmp_path, ["HomeNet"])
    assert not any("autoconnect yes" in call or "connection up" in call for call in calls)
