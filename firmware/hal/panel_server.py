"""HTTP server for the browser front panel used with ``--simulate --panel-port``:
serves the page (firmware/hal/panel/), the current frame, and accepts key events.

No authentication: it is a development tool that drives the whole controller,
so it binds to loopback by default and refuses cross-origin requests.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from firmware.hal.display.browser import BrowserDisplay
from firmware.hal.input.browser import BrowserInput

logger = logging.getLogger(__name__)

PANEL_DIR = Path(__file__).parent / "panel"
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/panel.css": ("panel.css", "text/css; charset=utf-8"),
    "/panel.js": ("panel.js", "text/javascript; charset=utf-8"),
}
_MAX_BODY = 1024
_REQUEST_TIMEOUT_S = 5.0  # a client that stops sending must not hold a handler thread forever


def _hostname(netloc: str) -> str:
    """The host part of a Host/Origin netloc, without port or IPv6 brackets."""
    try:
        return (urlparse("//" + netloc).hostname or "").lower()
    except ValueError:
        return ""


def _is_loopback_name(name: str) -> bool:
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _is_ip_literal(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


class _Handler(BaseHTTPRequestHandler):
    server: "PanelServer"
    timeout = _REQUEST_TIMEOUT_S

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        logger.debug("panel: " + format, *args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _origin_allowed(self) -> bool:
        host = self.headers.get("Host", "")
        name = _hostname(host)
        if self.server.loopback_only:
            if not _is_loopback_name(name):
                return False
        elif not (_is_ip_literal(name) or _is_loopback_name(name) or name == socket.gethostname().lower()):
            return False  # a DNS-rebinding page reaches the panel under its own hostname
        origin = self.headers.get("Origin")
        return origin is None or urlparse(origin).netloc == host

    def do_GET(self) -> None:
        if not self._origin_allowed():
            self._send_json(403, {"error": "forbidden"})
            return
        url = urlparse(self.path)
        if url.path in _STATIC:
            name, content_type = _STATIC[url.path]
            self._send(200, (PANEL_DIR / name).read_bytes(), content_type)
        elif url.path == "/screen":
            self._send_screen(parse_qs(url.query).get("since", [""])[0])
        else:
            self._send_json(404, {"error": "not found"})

    def _send_screen(self, since: str) -> None:
        seq, bitmap, lines, invert_row = self.server.display.snapshot_with_text()
        if since == str(seq):
            self._send_json(200, {"seq": seq, "unchanged": True})
            return
        profile = self.server.display.profile
        self._send_json(200, {
            "seq": seq,
            "width": profile.width,
            "height": profile.height,
            "profile": profile.name,
            "lines": lines,
            "invert_row": invert_row,
            "bitmap": base64.b64encode(bitmap).decode("ascii"),
        })

    def do_POST(self) -> None:
        if not self._origin_allowed():
            self._send_json(403, {"error": "forbidden"})
            return
        if urlparse(self.path).path != "/key":
            self._send_json(404, {"error": "not found"})
            return
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            self._send_json(415, {"error": "expected application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._send_json(411, {"error": "Content-Length required"})
            return
        if not 0 < length <= _MAX_BODY:
            self._send_json(413, {"error": "bad body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
            key, action = payload["key"], payload["action"]
            if not isinstance(key, str) or not isinstance(action, str):
                raise TypeError
            self.server.input.press(key, action)
        except (ValueError, KeyError, TypeError):
            self._send_json(400, {"error": "expected {\"key\": <key>, \"action\": \"down\"|\"up\"}"})
            return
        self._send_json(200, {"ok": True})


class PanelServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, display: BrowserDisplay, input_hal: BrowserInput, host: str = "127.0.0.1", port: int = 8765):
        self.display = display
        self.input = input_hal
        self.loopback_only = _is_loopback_name(host)
        if ":" in host:  # an IPv6 literal such as ::1
            self.address_family = socket.AF_INET6
        self._thread: Optional[threading.Thread] = None
        super().__init__((host, port), _Handler)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def start(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, daemon=True, name="panel-server")
        self._thread.start()

    def stop(self) -> None:
        if self._thread is not None:
            self.shutdown()
            self._thread.join(timeout=5.0)
        self.server_close()
