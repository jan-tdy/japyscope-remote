"""Browser-based simulator backend for --simulate: displays lines/bitmaps via a web socket / shared state or queue, and receives virtual key events from a web UI frontend.
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Optional

from firmware.hal.base import DisplayHAL
from firmware.hal.input import InputHAL
from firmware.hal.input.keys import key_up

logger = logging.getLogger(__name__)

# Global shared buffer for the web simulator front panel
_browser_simulator_state = {
    "lines": [],
    "invert_row": None,
    "scroll": None,
    "profile_name": "Simulator",
    "width": 128,
    "height": 64,
    "key_queue": queue.Queue(),
    "last_bitmap": None,
}

class BrowserSimulatorDisplay(DisplayHAL):
    def draw_lines(
        self,
        lines: list[str],
        invert_row: Optional[int] = None,
        partial: bool = False,
        scroll: Optional[tuple[int, int, int, int]] = None,
    ) -> None:
        _browser_simulator_state["lines"] = lines[: self.visible_rows]
        _browser_simulator_state["invert_row"] = invert_row
        _browser_simulator_state["scroll"] = scroll
        _browser_simulator_state["profile_name"] = self.profile.name
        _browser_simulator_state["width"] = self.profile.width
        _browser_simulator_state["height"] = self.profile.height

    def draw_bitmap(self, bitmap: bytes, partial: bool = False) -> None:
        _browser_simulator_state["last_bitmap"] = bitmap


class BrowserSimulatorInput(InputHAL):
    def __init__(self):
        self._queue = _browser_simulator_state["key_queue"]

    def poll(self, timeout: float = 0.1) -> Optional[str]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        pass
