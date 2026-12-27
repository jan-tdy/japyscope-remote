"""Input backend for ``--simulate --panel-port``: key events posted by the
browser front panel (firmware/hal/panel_server.py), delivered like the real
keypad does -- the key on press, ``key_up(key)`` on release.
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Callable, Optional

from .base import InputHAL, key_up
from .keys import ALL_KEYS

# A page that vanishes mid-press never sends the release; without this a held
# jog key would keep the mount moving.
HOLD_LIMIT_S = 30.0


class BrowserInput(InputHAL):
    def __init__(self, hold_limit_s: float = HOLD_LIMIT_S, clock: Callable[[], float] = time.monotonic):
        self._queue: "queue.Queue[tuple[float, str]]" = queue.Queue()
        self._held: dict[str, float] = {}
        self._lock = threading.Lock()
        self._hold_limit_s = hold_limit_s
        self._clock = clock

    def press(self, key: str, action: str) -> None:
        """`action` is "down" or "up". Repeated "down" for a held key is ignored."""
        if key not in ALL_KEYS:
            raise ValueError(f"unknown key {key!r}")
        if action not in ("down", "up"):
            raise ValueError(f"unknown action {action!r}")
        with self._lock:
            if action == "down":
                if key in self._held:
                    self._held[key] = self._clock()
                    return
                self._held[key] = self._clock()
                self._queue.put((time.time(), key))
            elif self._held.pop(key, None) is not None:
                self._queue.put((time.time(), key_up(key)))

    def _release_stale(self) -> None:
        now = self._clock()
        with self._lock:
            stale = [key for key, since in self._held.items() if now - since > self._hold_limit_s]
            for key in stale:
                del self._held[key]
                self._queue.put((time.time(), key_up(key)))

    def poll(self, timeout: float = 0.1) -> Optional[str]:
        self._release_stale()
        try:
            at, event = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        self.last_event_at = at
        return event
