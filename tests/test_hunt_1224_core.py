"""Astro / INDI client / panel fixes from the 2026-12-24 bug hunt (#392, #396-#399)."""
import math

import pytest

from firmware.indi import client as client_module
from firmware.indi.client import _format_dec
from shared import astro
from tests.test_indi_client import fake_indi, make_client

NAN = float("nan")
EPOCH = 1_700_000_000.0


# ---- #396 -----------------------------------------------------------------
@pytest.mark.parametrize("call", [
    lambda: astro.azimuth_degrees(NAN, 10, 40, 10, EPOCH),
    lambda: astro.azimuth_degrees(10, 10, 40, 10, math.inf),
    lambda: astro.hours_until_rise(10, NAN, 40, 10, EPOCH),
    lambda: astro.hours_until_rise(10, 10, math.inf, 10, EPOCH),
    lambda: astro.angular_separation_degrees(NAN, 0, 1, 1),
    lambda: astro.angular_separation_degrees(0, 0, 1, math.inf),
])
def test_astro_functions_reject_non_finite_input(call):
    with pytest.raises(ValueError):
        call()


@pytest.mark.parametrize("epoch", [1e18, -1e18, 1e300])
def test_out_of_range_epochs_are_a_value_error_not_an_oserror(epoch):
    for call in (
        lambda: astro.altitude_degrees(10, 10, 40, 10, epoch),
        lambda: astro.azimuth_degrees(10, 10, 40, 10, epoch),
        lambda: astro.precess_j2000_to_date(10, 10, epoch),
        lambda: astro.hours_until_rise(10, 10, 40, 10, epoch),
    ):
        with pytest.raises(ValueError):
            call()


def test_astro_results_are_unchanged_for_normal_input():
    assert astro.angular_separation_degrees(0, 0, 90, 0) == pytest.approx(90.0)
    assert 0.0 <= astro.azimuth_degrees(10, 10, 40, 10, EPOCH) < 360.0


# ---- #398 -----------------------------------------------------------------
@pytest.mark.parametrize("degrees,expected", [
    (-0.00001, "+00°00′00.0″"),
    (0.0, "+00°00′00.0″"),
    (-0.0, "+00°00′00.0″"),
    (-0.5, "-00°30′00.0″"),
    (-0.00003, "-00°00′00.1″"),
    (41.269, "+41°16′08.4″"),
])
def test_format_dec_signs_after_rounding(degrees, expected):
    assert _format_dec(degrees) == expected


# ---- #397 -----------------------------------------------------------------
class _Settings:
    def __init__(self, **values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


def _status_with_site(monkeypatch, **site):
    responses = {
        "Skywatcher Alt-Az.EQUATORIAL_EOD_COORD.RA": "6.0",
        "Skywatcher Alt-Az.EQUATORIAL_EOD_COORD.DEC": "20.0",
        "Skywatcher Alt-Az.CONNECTION.CONNECT": "On",
        "Skywatcher Alt-Az.EQUATORIAL_EOD_COORD._STATE": "Ok",
        "Skywatcher Alt-Az.TELESCOPE_PARK.PARK": "Off",
        "Skywatcher Alt-Az.TELESCOPE_PARK._STATE": "Idle",
    }
    monkeypatch.setattr(client_module.subprocess, "run", fake_indi(responses))
    return make_client(settings=_Settings(**site)).get_status()


@pytest.mark.parametrize("site", [
    {},
    {"latitude": "0.0", "longitude": "0.0"},
    {"latitude": "123", "longitude": "500"},
    {"latitude": "nan", "longitude": "10"},
])
def test_alt_az_stay_at_the_placeholder_without_a_real_site(monkeypatch, site):
    status = _status_with_site(monkeypatch, **site)
    assert (status.alt, status.az) == (0.0, 0.0)


def test_alt_az_are_computed_for_a_real_site(monkeypatch):
    status = _status_with_site(monkeypatch, latitude="48.15", longitude="17.11")
    assert (status.alt, status.az) != (0.0, 0.0)


# ---- #399 / #392 panel server -----------------------------------------------
def test_panel_handler_has_a_request_timeout_and_a_stalled_post_is_dropped():
    import socket

    from firmware.hal.display.browser import BrowserDisplay
    from firmware.hal.input.browser import BrowserInput
    from firmware.hal import panel_server
    from firmware.hal.panel_server import PanelServer

    assert panel_server._Handler.timeout and panel_server._Handler.timeout <= 10
    server = PanelServer(BrowserDisplay(), BrowserInput(), "127.0.0.1", 0)
    server.start()
    old = panel_server._Handler.timeout
    panel_server._Handler.timeout = 0.3
    try:
        with socket.create_connection(("127.0.0.1", server.port), timeout=3) as conn:
            conn.sendall(b"POST /key HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                         b"Content-Length: 50\r\n\r\nx")
            conn.settimeout(3)
            assert conn.recv(100) == b""  # the server gave up and closed instead of hanging
    finally:
        panel_server._Handler.timeout = old
        server.stop()


def test_non_loopback_panel_rejects_a_foreign_hostname_but_accepts_an_ip():
    import json
    import urllib.error
    import urllib.request

    from firmware.hal.display.browser import BrowserDisplay
    from firmware.hal.input.browser import BrowserInput
    from firmware.hal.panel_server import PanelServer

    server = PanelServer(BrowserDisplay(), BrowserInput(), "0.0.0.0", 0)
    server.start()
    try:
        def get(host):
            request = urllib.request.Request(f"http://127.0.0.1:{server.port}/screen", headers={"Host": host})
            try:
                with urllib.request.urlopen(request, timeout=3) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code
        assert get("attacker.example:80") == 403
        assert get(f"192.168.4.7:{server.port}") == 200
    finally:
        server.stop()


def test_loopback_detection_covers_the_whole_127_range_and_ipv6():
    from firmware.hal.panel_server import _hostname, _is_loopback_name

    assert _hostname("[::1]:8765") == "::1"
    assert all(_is_loopback_name(name) for name in ("127.0.0.1", "127.0.1.1", "::1", "localhost"))
    assert not _is_loopback_name("192.168.4.1")


def test_simulation_mode_does_not_run_host_commands(monkeypatch):
    import subprocess

    from tests.test_ui import make_ui

    ui, conn, path = make_ui()
    try:
        calls = []
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a))
        ui.simulated = True
        ui._devtools_ssh()
        ui._devtools_wifi_switch("primary")
        ui._start_bluetooth_scan()
        ui._devtools_bluetooth_pair("AA:BB:CC:DD:EE:FF", "mount")
        ui._run_custom_script("x.sh")
        ui._run_official_script("x")
        assert calls == []
        assert ui.state.dev_message == ["Disabled in", "simulation mode"]
        ui.simulated = False
        ui._devtools_ssh()
        assert calls  # the real mode still runs it
    finally:
        conn.close()
        import os
        os.unlink(path)
