from pathlib import Path

import pytest

SYSTEMD = Path(__file__).resolve().parents[1] / "install" / "systemd"


def _read_write_paths(unit):
    paths = []
    for line in (SYSTEMD / unit).read_text().splitlines():
        if line.startswith("ReadWritePaths="):
            paths.extend(line.split("=", 1)[1].split())
    return [p.lstrip("-") for p in paths]


@pytest.mark.parametrize("unit", ["japyscope-app.service", "japyscope-webui.service"])
def test_sandboxed_units_let_sudo_helpers_write_their_config(unit):
    # ProtectSystem=strict is inherited by sudo'd children: without these the
    # Bluetooth pairing (/etc/japyscope/bluetooth-mount) and the Bullseye
    # wpa_supplicant Wi-Fi helpers fail with "Read-only file system".
    paths = _read_write_paths(unit)
    assert "/var/lib/japyscope" in paths
    assert "/etc/japyscope" in paths
    assert "/etc/wpa_supplicant" in paths


@pytest.mark.parametrize("unit", ["japyscope-app.service", "japyscope-webui.service"])
def test_optional_paths_do_not_stop_the_unit_when_missing(unit):
    # /etc/wpa_supplicant does not exist on NetworkManager-only installs; a
    # plain ReadWritePaths= entry for it would fail the unit with 226/NAMESPACE.
    text = (SYSTEMD / unit).read_text()
    assert "ReadWritePaths=/var/lib/japyscope -/etc/japyscope -/etc/wpa_supplicant" in text
