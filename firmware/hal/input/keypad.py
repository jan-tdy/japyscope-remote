"""Real hardware input backend: the 3x4 matrix keypad only (stock SparkFun COM-14662), on
Raspberry Pi Zero W GPIO.

Each key's raw level must stay unchanged for `_DEBOUNCE_S` before it's
trusted, and a key only emits once per press (on the stable not-pressed ->
pressed edge), not again on every scan while held — see encoder.py's
docstring for why a single-sample check (the previous approach here) reads
a brief noise glitch as a genuine press, which gets worse the longer a key
is physically held (each 20ms scan re-armed by the old time-based-only
debounce could fire again).

Note: RPi.GPIO's setmode()/cleanup() are process-global. If both this class
and encoder.py's EncoderInput are constructed together (both real), each
calls GPIO.setmode(GPIO.BCM) — harmless, same mode both times. close()
passes its own pins to GPIO.cleanup(): a bare cleanup() would also reset
the e-paper DC/RST/CS lines owned by the display driver.
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Optional

from .base import InputHAL, key_up
from .keys import BKSP, FN2
from .scanloop import run_scan_loop

# 3x4 matrix: rows/cols in BCM numbering — confirm against docs/WIRING.md.
ROW_PINS = [5, 6, 13, 19]
COL_PINS = [26, 20, 21]
# Physical legend (see docs/CODES.md / mockup Key Map): row-major, 3 cols x 4 rows.
KEY_LAYOUT = [
    ["1", "2", "3"],
    ["4", "5", "6"],
    ["7", "8", "9"],
    [FN2, "0", BKSP],
]

_SCAN_INTERVAL_S = 0.02
_DEBOUNCE_S = 0.05


def _is_ambiguous(readings: list[list[bool]]) -> bool:
    """Diode-less matrix: two rows sharing 2+ pressed columns may include a ghost key."""
    for i, a in enumerate(readings):
        for b in readings[i + 1:]:
            if sum(1 for x, y in zip(a, b) if x and y) >= 2:
                return True
    return False


class KeypadInput(InputHAL):
    def __init__(self):
        import RPi.GPIO as GPIO  # noqa: N814

        self._gpio = GPIO
        GPIO.setmode(GPIO.BCM)
        self._setup_pins()

        self._queue: "queue.Queue[tuple[float, str]]" = queue.Queue()
        self._stop = threading.Event()
        # Per-key raw level + when it last changed, so a reading only counts
        # once it has held steady for _DEBOUNCE_S (see module docstring).
        now = time.monotonic()
        self._raw_pressed: dict[str, bool] = {key: False for row in KEY_LAYOUT for key in row}
        self._changed_at: dict[str, float] = {key: now for row in KEY_LAYOUT for key in row}
        self._active: dict[str, bool] = {key: False for row in KEY_LAYOUT for key in row}
        self._thread = threading.Thread(target=self._scan_loop, daemon=True)
        self._thread.start()

    def _setup_pins(self) -> None:
        GPIO = self._gpio
        # Rows idle as high-Z inputs: driving idle rows HIGH would short them to the
        # scanned LOW row through any two pressed keys in one column (no diodes).
        for pin in ROW_PINS:
            GPIO.setup(pin, GPIO.IN)
        for pin in COL_PINS:
            GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

    def _update_key(self, key: str, pressed: bool, now: float) -> None:
        if pressed != self._raw_pressed[key]:
            self._raw_pressed[key] = pressed
            self._changed_at[key] = now
            return
        if now - self._changed_at[key] < _DEBOUNCE_S:
            return
        if pressed and not self._active[key]:
            self._active[key] = True
            self._queue.put((time.time(), key))
        elif not pressed:
            if self._active[key]:
                self._queue.put((time.time(), key_up(key)))
            self._active[key] = False

    def _scan_matrix(self) -> None:
        GPIO = self._gpio
        now = time.monotonic()
        readings = []
        for row_pin in ROW_PINS:
            GPIO.setup(row_pin, GPIO.OUT, initial=GPIO.LOW)
            try:
                readings.append([GPIO.input(col_pin) == GPIO.LOW for col_pin in COL_PINS])
            finally:
                GPIO.setup(row_pin, GPIO.IN)
        ambiguous = _is_ambiguous(readings)
        for row_idx, row in enumerate(readings):
            for col_idx, pressed in enumerate(row):
                # Ghosting only adds false presses, so releases stay trustworthy.
                if pressed and ambiguous:
                    continue
                self._update_key(KEY_LAYOUT[row_idx][col_idx], pressed, now)

    def _scan_loop(self) -> None:
        run_scan_loop(self._stop, self._scan_matrix, _SCAN_INTERVAL_S, "keypad", self._release_all)

    def _release_all(self) -> None:
        """A failed scan means the real key state is unknown: a held jog key must not stay down."""
        for key, down in self._active.items():
            if down:
                self._queue.put((time.time(), key_up(key)))
                self._active[key] = False
                self._raw_pressed[key] = False

    def poll(self, timeout: float = 0.1) -> Optional[str]:
        try:
            self.last_event_at, key = self._queue.get(timeout=timeout)
            return key
        except queue.Empty:
            return None

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        # Only our own pins: a bare cleanup() also resets the e-paper DC/RST/CS lines.
        self._gpio.cleanup(ROW_PINS + COL_PINS)
