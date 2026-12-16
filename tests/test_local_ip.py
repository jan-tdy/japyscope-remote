import socket
import subprocess

import pytest

from firmware.ui.controller import ControllerUI
from shared import netinfo
from webui import sysinfo as webui_sysinfo


class _NoRouteSocket:
    def __init__(self, *args, **kwargs):
        pass

    def connect(self, address):
        raise OSError(101, "Network is unreachable")

    def close(self):
        pass


def _completed(stdout):
    return subprocess.CompletedProcess(["hostname", "-I"], 0, stdout=stdout, stderr="")


def test_default_route_address_is_preferred(monkeypatch):
    class Routed(_NoRouteSocket):
        def connect(self, address):
            pass

        def getsockname(self):
            return ("10.0.0.7", 1234)

    monkeypatch.setattr(netinfo.socket, "socket", Routed)
    monkeypatch.setattr(netinfo.subprocess, "run", lambda *a, **k: pytest.fail("no fallback needed"))
    assert netinfo.local_ip() == "10.0.0.7"


def test_hotspot_without_default_route_uses_the_wlan_address(monkeypatch):
    # In setup-AP mode wlan0 only has 192.168.4.1/24 and there is no default route.
    monkeypatch.setattr(netinfo.socket, "socket", _NoRouteSocket)
    monkeypatch.setattr(netinfo.subprocess, "run", lambda *a, **k: _completed("192.168.4.1 fe80::1\n"))
    assert netinfo.local_ip() == "192.168.4.1"


@pytest.mark.parametrize("stdout", ["", "fe80::1 2001:db8::1\n", "127.0.0.1\n", "169.254.3.4\n"])
def test_unusable_fallback_addresses_still_report_unknown(monkeypatch, stdout):
    monkeypatch.setattr(netinfo.socket, "socket", _NoRouteSocket)
    monkeypatch.setattr(netinfo.subprocess, "run", lambda *a, **k: _completed(stdout))
    assert netinfo.local_ip() == "unknown"


def test_missing_hostname_binary_reports_unknown(monkeypatch):
    def boom(*args, **kwargs):
        raise FileNotFoundError("hostname")

    monkeypatch.setattr(netinfo.socket, "socket", _NoRouteSocket)
    monkeypatch.setattr(netinfo.subprocess, "run", boom)
    assert netinfo.local_ip() == "unknown"


def test_ui_and_webui_share_the_helper(monkeypatch):
    monkeypatch.setattr(netinfo, "local_ip", lambda: "192.168.4.1")
    assert ControllerUI._local_ip() == "192.168.4.1"
    assert webui_sysinfo._local_ip() == "192.168.4.1"
