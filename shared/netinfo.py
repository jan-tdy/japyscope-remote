"""Small network helpers shared by the controller UI and the Web UI."""
from __future__ import annotations

import ipaddress
import socket
import subprocess


def _hostname_ipv4() -> str | None:
    """First usable IPv4 address of this host (works without a default route)."""
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for token in out.split():
        try:
            address = ipaddress.ip_address(token)
        except ValueError:
            continue
        if address.version == 4 and not address.is_loopback and not address.is_link_local:
            return str(address)
    return None


def local_ip() -> str:
    # UDP "connect" never sends a packet -- just asks the routing table
    # which local address would be used, which is all we need here.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        # No default route, e.g. in setup-hotspot mode where wlan0 only has
        # 192.168.4.1/24: fall back to whatever address the host does have.
        return _hostname_ipv4() or "unknown"
    finally:
        sock.close()
