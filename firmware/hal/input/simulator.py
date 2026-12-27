"""Keyboard-driven input backend for --simulate, mirroring the HTML mockup's
own keyboard shortcuts exactly: 1-9/0 = digits, Enter = encoder push,
Up/Down = encoder rotate, Backspace = BKSP, F = FN2. Left/Right = the
external joystick's X-axis (JOY_LEFT/JOY_RIGHT) — there's no mockup
equivalent for this one since the joystick postdates it, but it fits the
same arrow-key cluster as Up/Down naturally.

Uses a background thread reading raw (cbreak) stdin so keys are consumed the
instant they're pressed, no Enter-to-submit line buffering — same feel as a
real keypad.
"""
from __future__ import annotations

import io
import logging
import os
import queue
import select
import sys
import termios
import threading
import time
import tty
from typing import Optional

from .base import InputHAL, key_up
from .keys import BKSP, DIGITS, ENC_DOWN, ENC_PUSH, ENC_UP, FN2, JOY_LEFT, JOY_RIGHT

logger = logging.getLogger(__name__)

_ESCAPE_UP = "\x1b[A"
_ESCAPE_DOWN = "\x1b[B"
_ESCAPE_RIGHT = "\x1b[C"
_ESCAPE_LEFT = "\x1b[D"
_POLL_TIMEOUT_S = 0.2
_ESCAPE_FOLLOWUP_TIMEOUT_S = 0.01
_SIMULATED_RELEASE_S = 0.65
_JOG_KEYS = {"2", "4", "6", "8", ENC_UP, ENC_DOWN, JOY_LEFT, JOY_RIGHT}


class SimulatorInput(InputHAL):
    def __init__(self):
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._old_settings = None
        self._held_jog_key: Optional[str] = None
        self._last_jog_event = 0.0
        try:
            self._fd = sys.stdin.fileno()
        except (OSError, ValueError, io.UnsupportedOperation):
            # No real stdin fd at all (e.g. under pytest's capture, or a
            # service with stdin fully detached) — never produces events,
            # same as the "not a real TTY" case just below.
            self._fd = None
        else:
            try:
                self._old_settings = termios.tcgetattr(self._fd)
                tty.setcbreak(self._fd)
            except (termios.error, ValueError):
                self._old_settings = None  # not a real TTY (e.g. piped input in tests)
        if self._fd is None or self._old_settings is None:
            # hw_sim_keypad/hw_sim_encoder (Settings page) pick this backend,
            # but a systemd-managed japyscope-app.service has no interactive
            # terminal (stdin is /dev/null) — this silently never produces a
            # single event, with no other symptom than "nothing happens" and
            # nothing in the logs. Log it loudly instead of staying quiet.
            logger.warning(
                "SIM-001 no interactive terminal on stdin — keyboard-simulated "
                "input (hw_sim_keypad/hw_sim_encoder) will never receive a "
                "keypress here. Run 'python3 -m firmware.main --simulate' "
                "directly in a foreground terminal, not via systemd/journalctl, "
                "to use keyboard-simulated input; see docs/TROUBLESHOOTING.md."
            )
        self._thread.start()

    def _read_loop(self) -> None:
        if self._fd is None:
            return
        # Poll with a timeout instead of a blocking read() so close() can
        # signal _stop and have this thread actually notice and exit,
        # rather than sitting blocked until one more key is pressed.
        while not self._stop.is_set():
            ready, _, _ = select.select([self._fd], [], [], _POLL_TIMEOUT_S)
            if not ready:
                continue
            # Read the raw fd, not sys.stdin: select() on the fd can't see
            # what the buffered text wrapper already pulled in, which used to
            # drop arrow keys and strand every key typed in the same burst.
            try:
                data = os.read(self._fd, 64)
            except OSError:
                return
            if not data:
                return
            text = data.decode("utf-8", errors="ignore")
            i = 0
            while i < len(text):
                ch = text[i]
                i += 1
                if ch == "\x1b":
                    rest = text[i:i + 2]
                    i += len(rest)
                    if len(rest) < 2:
                        # Only wait for the rest of an arrow-key sequence if
                        # it's actually arriving as a burst -- a lone Escape
                        # press must not block for bytes that never come.
                        more_ready, _, _ = select.select([self._fd], [], [], _ESCAPE_FOLLOWUP_TIMEOUT_S)
                        if more_ready:
                            try:
                                rest += os.read(self._fd, 2 - len(rest)).decode("utf-8", errors="ignore")
                            except OSError:
                                return
                    ch += rest
                key = self._translate(ch)
                if key is not None:
                    self._queue.put(key)

    @staticmethod
    def _translate(ch: str) -> Optional[str]:
        if ch in DIGITS:
            return ch
        if ch in ("\r", "\n"):
            return ENC_PUSH
        if ch in ("\x7f", "\x08"):
            return BKSP
        if ch in ("f", "F"):
            return FN2
        if ch == _ESCAPE_UP:
            return ENC_UP
        if ch == _ESCAPE_DOWN:
            return ENC_DOWN
        if ch == _ESCAPE_LEFT:
            return JOY_LEFT
        if ch == _ESCAPE_RIGHT:
            return JOY_RIGHT
        return None

    def poll(self, timeout: float = 0.1) -> Optional[str]:
        try:
            key = self._queue.get(timeout=min(timeout, _SIMULATED_RELEASE_S))
        except queue.Empty:
            key = None
        now = time.monotonic()
        if self._held_jog_key is not None and now - self._last_jog_event >= _SIMULATED_RELEASE_S:
            released = self._held_jog_key
            self._held_jog_key = None
            if key is not None:
                self._queue.put(key)
            return key_up(released)
        if key in _JOG_KEYS:
            if self._held_jog_key is not None and key != self._held_jog_key:
                previous = key_up(self._held_jog_key)
                self._held_jog_key = key
                self._last_jog_event = now
                self._queue.put(key)
                return previous
            self._held_jog_key = key
            self._last_jog_event = now
        return key

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=_POLL_TIMEOUT_S * 2)
        if self._old_settings is not None:
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_settings)
