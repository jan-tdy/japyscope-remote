"""Real hardware input backend: an external KY-023-style dual-axis analog
joystick module (VRx/VRy + SW push button). See docs/WIRING.md — it's an
external module on its own cable, not enclosure-mounted, and genuinely
optional (see shared.db's joystick_enabled): firmware/main.py only builds
this backend at all when the accessory is actually connected, unlike the
keypad/encoder which are always present.

The Pi Zero W has no native analog input, so VRx/VRy are read through an
ADS1115 I2C ADC instead of straight GPIO (SW is a plain digital GPIO input,
same idea as the encoder's push button in encoder.py).

The joystick's Y-axis and push button reuse ENC_UP/ENC_DOWN/ENC_PUSH
directly — see keys.py — making it a drop-in alternative to the KY-040
rotary encoder for menu navigation. Only the X-axis is unique to it
(JOY_LEFT/JOY_RIGHT), used for manual N/S/E/W jogging (see
firmware/ui/controller.py's ALIGN_JOG/TRACK handling).

HRRRRR STUB DETECTED!!!
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Optional

from .base import InputHAL, key_up
from .keys import ENC_DOWN, ENC_PUSH, ENC_UP, JOY_LEFT, JOY_RIGHT
from .scanloop import run_scan_loop

JOY_SW_PIN = 27
JOY_I2C_BUS = 1
JOY_I2C_ADDRESS = 0x48  # ADS1115 default (ADDR pin tied to GND)
JOY_X_CHANNEL = 0  # ADS1115 single-ended input wired to VRx (left/right)
JOY_Y_CHANNEL = 1  # ADS1115 single-ended input wired to VRy (up/down)

_SCAN_INTERVAL_S = 0.02
_DEBOUNCE_S = 0.05
_REPEAT_INTERVAL_S = 0.25
# Single-ended ADS1115 readings are 0..32767 (the 16-bit register is two's
# complement and the sign bit only goes negative from noise near 0 V). At
# +-4.096 V full scale a KY-023 pot on 3V3 spans 0..~26400 and rests near
# half of that, not at 32768.
_DEFAULT_CENTER = 13200
_CENTER_MIN, _CENTER_MAX = 8000, 18400  # plausible rest range; outside = stick held at startup
_CALIBRATION_SAMPLES = 8
_DEAD_ZONE = 4000  # +/- around the centre treated as "centered" (~30% of the ~13200 half-range)

# ADS1115 config register bit fields (see datasheet Table 8) — cross-check
# against the real chip before trusting these once hardware exists.
_ADS1115_CONFIG_REG = 0x01
_ADS1115_CONVERSION_REG = 0x00
_ADS1115_MUX_SINGLE_ENDED = {0: 0x4000, 1: 0x5000, 2: 0x6000, 3: 0x7000}
_ADS1115_OS_SINGLE_START = 0x8000
_ADS1115_PGA_4_096V = 0x0200
_ADS1115_MODE_SINGLE_SHOT = 0x0100
_ADS1115_DR_128SPS = 0x0080
_ADS1115_COMP_DISABLE = 0x0003


class _Ads1115:
    """Minimal single-ended reader for the ADS1115 I2C ADC — just enough to
    poll two channels for this module, no gain/rate configuration beyond
    v0's fixed needs. `bus` is any object exposing smbus2's
    write_i2c_block_data/read_i2c_block_data (injected so this is testable
    without real hardware)."""

    def __init__(self, bus, address: int = JOY_I2C_ADDRESS):
        self._bus = bus
        self._address = address

    def read_channel(self, channel: int) -> int:
        config = (
            _ADS1115_OS_SINGLE_START
            | _ADS1115_MUX_SINGLE_ENDED[channel]
            | _ADS1115_PGA_4_096V
            | _ADS1115_MODE_SINGLE_SHOT
            | _ADS1115_DR_128SPS
            | _ADS1115_COMP_DISABLE
        )
        self._bus.write_i2c_block_data(self._address, _ADS1115_CONFIG_REG, [config >> 8, config & 0xFF])
        time.sleep(0.001)  # give the single-shot conversion (~7.8ms at 128SPS) a head start
        high, low = self._bus.read_i2c_block_data(self._address, _ADS1115_CONVERSION_REG, 2)
        value = (high << 8) | low
        return value - 0x10000 if value & 0x8000 else value  # signed int16


def _direction_from_axes(dx: int, dy: int) -> Optional[str]:
    """Reduce a continuous (dx, dy) deflection from center to a single
    cardinal direction code, or None while centered or pushed diagonally.
    Diagonal slewing is deliberately not supported — the mount only jogs
    N/S/E/W one at a time (see docs/CODES.md), so a push clearly off both
    axes at once is treated as no input rather than guessed at, rather than
    silently snapping to whichever axis is larger.

    Axis polarity (which physical direction increases the ADC reading)
    depends on how VRx/VRy end up wired — flip the comparisons below if
    up/down or left/right come out backwards once hardware exists, same as
    the encoder's CLK/DT swap note in encoder.py.
    """
    x_active = abs(dx) >= _DEAD_ZONE
    y_active = abs(dy) >= _DEAD_ZONE
    if x_active and y_active:
        return None
    if x_active:
        return JOY_RIGHT if dx > 0 else JOY_LEFT
    if y_active:
        return ENC_DOWN if dy > 0 else ENC_UP
    return None


class JoystickInput(InputHAL):
    def __init__(self):
        import RPi.GPIO as GPIO  # noqa: N814
        import smbus2  # noqa: PLC0415

        self._gpio = GPIO
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(JOY_SW_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)

        self._bus = smbus2.SMBus(JOY_I2C_BUS)
        self._adc = _Ads1115(self._bus)
        self._center_x, self._center_y = self._calibrate_center()

        self._queue: "queue.Queue[str]" = queue.Queue()
        self._stop = threading.Event()
        self._active_direction: Optional[str] = None
        self._direction_candidate: Optional[str] = None
        self._direction_candidate_at = time.monotonic()
        self._last_repeat_at = 0.0
        self._button_raw = GPIO.input(JOY_SW_PIN)
        self._button_changed_at = time.monotonic()
        self._button_pressed = False
        self._thread = threading.Thread(target=self._scan_loop, daemon=True)
        self._thread.start()

    def _calibrate_center(self) -> tuple[int, int]:
        """Average a few readings at startup as the rest position of each
        axis (the stick is assumed untouched while the firmware boots). A
        failed read or an implausible average, e.g. the stick held to one
        side, falls back to the nominal centre."""
        centers = []
        for channel in (JOY_X_CHANNEL, JOY_Y_CHANNEL):
            try:
                samples = [self._adc.read_channel(channel) for _ in range(_CALIBRATION_SAMPLES)]
            except OSError:
                centers.append(_DEFAULT_CENTER)
                continue
            average = sum(samples) // len(samples)
            centers.append(average if _CENTER_MIN <= average <= _CENTER_MAX else _DEFAULT_CENTER)
        return centers[0], centers[1]

    def _scan_axes(self) -> None:
        x = self._adc.read_channel(JOY_X_CHANNEL)
        y = self._adc.read_channel(JOY_Y_CHANNEL)
        direction = _direction_from_axes(x - self._center_x, y - self._center_y)
        now = time.monotonic()
        if direction != self._direction_candidate:
            self._direction_candidate = direction
            self._direction_candidate_at = now
            return
        if now - self._direction_candidate_at < _DEBOUNCE_S:
            return
        if direction != self._active_direction:
            if self._active_direction is not None:
                self._queue.put(key_up(self._active_direction))
            self._active_direction = direction
            if direction is not None:
                self._queue.put(direction)
                self._last_repeat_at = now
        elif direction is not None and now - self._last_repeat_at >= _REPEAT_INTERVAL_S:
            self._queue.put(direction)
            self._last_repeat_at = now

    def _scan_button(self) -> None:
        now = time.monotonic()
        level = self._gpio.input(JOY_SW_PIN)
        if level != self._button_raw:
            self._button_raw = level
            self._button_changed_at = now
            return
        if now - self._button_changed_at < _DEBOUNCE_S:
            return
        if level == self._gpio.LOW and not self._button_pressed:
            self._button_pressed = True
            self._queue.put(ENC_PUSH)
        elif level == self._gpio.HIGH and self._button_pressed:
            self._button_pressed = False
            self._queue.put(key_up(ENC_PUSH))

    def _scan_once(self) -> None:
        self._scan_axes()
        self._scan_button()

    def _release_direction(self) -> None:
        """Called when a read fails: the stick position is unknown, so a held
        direction must not stay pressed until reads work again."""
        if self._active_direction is not None:
            self._queue.put(key_up(self._active_direction))
        self._active_direction = None
        self._direction_candidate = None

    def _scan_loop(self) -> None:
        run_scan_loop(self._stop, self._scan_once, _SCAN_INTERVAL_S, "joystick", self._release_direction)

    def poll(self, timeout: float = 0.1) -> Optional[str]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._gpio.cleanup([JOY_SW_PIN])
        self._bus.close()
