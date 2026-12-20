"""Display backend for ``--simulate --panel-port``: renders each frame with the
same rasterizer the e-paper driver uses and keeps the latest one for the
browser front panel (firmware/hal/panel_server.py) to fetch.
"""
from __future__ import annotations

import threading
from typing import Optional

from .profiles import DisplayProfile
from .rasterizer import render, stride_for
from .simulator import SimulatorDisplay


class BrowserDisplay(SimulatorDisplay):
    """Subclasses SimulatorDisplay only for its line redaction (Password/Lat/Lon)."""

    def __init__(self, profile: Optional[DisplayProfile] = None):
        super().__init__(profile)
        self._lock = threading.Lock()
        self._seq = 0
        self._lines: list[str] = []
        self._invert_row: Optional[int] = None
        self._bitmap = b"\xff" * (stride_for(self.profile.width) * self.profile.height)

    def draw_lines(
        self,
        lines: list[str],
        invert_row: Optional[int] = None,
        partial: bool = False,
        scroll: Optional[tuple[int, int, int, int]] = None,
    ) -> None:
        shown = [self._sanitize_line(line) for line in lines[: self.visible_rows]]
        self._publish(render(self.profile, shown, invert_row, scroll), shown, invert_row)

    def draw_bitmap(self, bitmap: bytes, partial: bool = False) -> None:
        expected = stride_for(self.profile.width) * self.profile.height
        if len(bitmap) != expected:
            raise ValueError(f"bitmap is {len(bitmap)} bytes, {self.profile.name} needs {expected}")
        self._publish(bytes(bitmap), [], None)

    def _publish(self, bitmap: bytes, lines: list[str], invert_row: Optional[int]) -> None:
        with self._lock:
            self._bitmap = bitmap
            self._lines = lines
            self._invert_row = invert_row
            self._seq += 1

    def snapshot(self) -> tuple[int, bytes]:
        """The latest frame's sequence number and 1bpp bitmap (rasterizer.py layout)."""
        with self._lock:
            return self._seq, self._bitmap

    def snapshot_with_text(self) -> tuple[int, bytes, list[str], Optional[int]]:
        """Like snapshot(), plus the text lines (empty for a bitmap frame) and the inverted row."""
        with self._lock:
            return self._seq, self._bitmap, list(self._lines), self._invert_row
