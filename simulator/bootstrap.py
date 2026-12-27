"""Runs inside Pyodide (see worker.js): the real controller UI and Web UI
against a simulated mount, sharing one SQLite database like on the device."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sys
from typing import Optional

DB_PATH = "/tmp/japyscope-sim.db"
# Web UI requests carry the site prefix the page is served under; Flask then
# builds every link and redirect with it.
HOST = "http://simulator.invalid"


def _pbkdf2_hmac(hash_name, password, salt, iterations, dklen=None):
    prf = hmac.new(password, digestmod=hash_name)
    size = prf.digest_size
    out = bytearray()
    for block in range(1, -(-(dklen or size) // size) + 1):
        inner = prf.copy()
        inner.update(salt + block.to_bytes(4, "big"))
        digest = inner.digest()
        acc = int.from_bytes(digest, "big")
        for _ in range(iterations - 1):
            inner = prf.copy()
            inner.update(digest)
            digest = inner.digest()
            acc ^= int.from_bytes(digest, "big")
        out += acc.to_bytes(size, "big")
    return bytes(out[: dklen or size])


def _patch_runtime() -> None:
    import shared.db as db

    if not hasattr(hashlib, "pbkdf2_hmac"):
        # Pyodide has no OpenSSL; the pure-Python fallback is slow, so keep the iteration count low.
        hashlib.pbkdf2_hmac = _pbkdf2_hmac
        db.PASSWORD_ITERATIONS = 2_000


class Simulator:
    def __init__(self, prefix: str):
        sys.path.insert(0, "/app")
        sys.path.insert(0, "/vendor")
        _patch_runtime()
        logging.basicConfig(level=logging.WARNING)
        logging.getLogger("webui.journal").setLevel(logging.CRITICAL)  # there is no journald in a browser
        from pyodide.ffi import to_js

        self._to_js = to_js
        from firmware.hal.display.browser import BrowserDisplay
        from firmware.hal.input.browser import BrowserInput
        from firmware.main import SimulatedIndiClient
        from firmware.ui import ControllerUI
        from shared.db import connect, init_db
        from webui.app import create_app

        self.conn = connect(DB_PATH)
        init_db(self.conn)
        self.display = BrowserDisplay()
        self.input = BrowserInput()
        self.ui = ControllerUI(self.display, self.input, SimulatedIndiClient(), self.conn, simulated=True)
        self.ui.start()
        self._seen_seq = -1
        self.client = create_app(DB_PATH).test_client()
        self.base_url = HOST + prefix

    def key(self, key: str, action: str) -> None:
        self.input.press(key, action)

    def step(self) -> Optional[tuple]:
        """One controller loop pass. Returns (seq, width, height, bitmap, lines, invert_row) when the frame changed."""
        if not self.ui.running:
            return None
        key = self.input.poll(0)
        if key:
            self.ui._event_at = getattr(self.input, "last_event_at", None)
            try:
                self.ui.handle(key)
            finally:
                self.ui._event_at = None
        self.ui.tick()
        seq, bitmap, lines, invert_row = self.display.snapshot_with_text()
        if seq == self._seen_seq:
            return None
        self._seen_seq = seq
        profile = self.display.profile
        return self._to_js((seq, profile.width, profile.height, bitmap, lines, invert_row))

    @property
    def running(self) -> bool:
        return self.ui.running

    def http(self, method: str, path: str, content_type: str, body: bytes, headers_json: str = "{}"):
        data = bytes(body.to_py()) if hasattr(body, "to_py") else body
        response = self.client.open(
            path, method=method, base_url=self.base_url, data=data or None,
            content_type=content_type or None, headers=json.loads(headers_json), follow_redirects=False,
        )
        return self._to_js((response.status_code, [(k, v) for k, v in response.headers], response.get_data()))
