import subprocess
from pathlib import Path

import pytest

INSTALL = Path(__file__).resolve().parents[1] / "install"


def _rewrite_block(script_name):
    script = (INSTALL / script_name).read_text()
    start = script.index("config_tmp=$(mktemp /etc/wpa_supplicant/")
    end = script.index("trap - EXIT", start)
    return script[start:end]


@pytest.mark.parametrize("script_name", ["wifi-config.sh", "wifi-switch.sh"])
@pytest.mark.parametrize("existing, expected", [
    ("country=SK\nctrl_interface=x\nnetwork={\n ssid=\"old\"\n}\n", 1),
    ("ctrl_interface=x\n", 0),
])
def test_rewriting_wpa_supplicant_conf_keeps_the_regulatory_country(tmp_path, script_name, existing, expected):
    # Without country= the radio can stay blocked or lose channels after the rewrite.
    etc = tmp_path / "wpa_supplicant"
    etc.mkdir()
    (etc / "wpa_supplicant.conf").write_text(existing)
    fragment = etc / "japyscope-primary.conf"
    fragment.write_text('network={\n ssid="new"\n}\n')
    block = _rewrite_block(script_name).replace("/etc/wpa_supplicant", str(etc))
    script = f'set -euo pipefail\nchown() {{ :; }}\nfragment={fragment}\n{block}'
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    written = (etc / "wpa_supplicant.conf").read_text()
    assert written.count("country=SK") == expected
    assert 'ssid="new"' in written and 'ssid="old"' not in written
