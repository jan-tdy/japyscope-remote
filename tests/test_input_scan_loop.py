"""A transient GPIO/I2C error must not kill the input scan threads. The real
backend classes need RPi.GPIO/smbus2, so they are built with __new__ and only
the attributes the loop touches."""
import logging
import queue
import threading

import pytest

from firmware.hal.input import scanloop
from firmware.hal.input.base import key_up
from firmware.hal.input.encoder import EncoderInput
from firmware.hal.input.joystick import JoystickInput
from firmware.hal.input.keys import ENC_PUSH, JOY_LEFT
from firmware.hal.input.keypad import KeypadInput
from firmware.hal.input.scanloop import run_scan_loop


@pytest.fixture(autouse=True)
def fast_loop(monkeypatch):
    monkeypatch.setattr(scanloop.time, "sleep", lambda _s: None)
    monkeypatch.setattr(scanloop, "ERROR_BACKOFF_S", 0.0)


def _failing_then_ok(stop, errors, then_calls):
    calls = {"n": 0}

    def scan():
        calls["n"] += 1
        if calls["n"] <= errors:
            raise OSError(121, "Remote I/O error")
        if calls["n"] >= errors + then_calls:
            stop.set()

    return scan, calls


def test_scan_loop_survives_errors_and_keeps_scanning(caplog):
    stop = threading.Event()
    scan, calls = _failing_then_ok(stop, errors=3, then_calls=2)
    with caplog.at_level(logging.INFO, logger=scanloop.logger.name):
        run_scan_loop(stop, scan, 0.0, "joystick")
    assert calls["n"] == 5
    messages = [r.getMessage() for r in caplog.records]
    assert sum("scan failed" in m for m in messages) == 1  # once per outage, not per retry
    assert sum("recovered" in m for m in messages) == 1


def test_scan_loop_also_survives_runtime_errors():
    stop = threading.Event()
    calls = []

    def scan():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("GPIO not set up")
        stop.set()

    run_scan_loop(stop, scan, 0.0, "keypad")
    assert len(calls) == 2


def test_scan_loop_does_not_swallow_other_errors():
    def scan():
        raise ValueError("a bug, not a hardware glitch")

    with pytest.raises(ValueError):
        run_scan_loop(threading.Event(), scan, 0.0, "keypad")


def test_joystick_releases_a_held_direction_when_a_read_fails():
    joystick = object.__new__(JoystickInput)
    joystick._stop = threading.Event()
    joystick._queue = queue.Queue()
    joystick._active_direction = JOY_LEFT
    joystick._direction_candidate = JOY_LEFT
    calls = {"n": 0}

    def scan_once():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(121, "Remote I/O error")
        joystick._stop.set()

    joystick._scan_once = scan_once
    joystick._scan_loop()

    assert joystick._queue.get_nowait() == key_up(JOY_LEFT)
    assert joystick._queue.empty()
    assert joystick._active_direction is None and joystick._direction_candidate is None
    assert calls["n"] == 2


@pytest.mark.parametrize("backend, scan_attr", [(EncoderInput, "_scan_once"), (KeypadInput, "_scan_matrix")])
def test_encoder_and_keypad_scan_threads_survive_a_read_error(backend, scan_attr):
    instance = object.__new__(backend)
    instance._stop = threading.Event()
    instance._queue = queue.Queue()
    instance._active, instance._raw_pressed, instance._sw_pressed = {}, {}, False
    calls = {"n": 0}

    def scan():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(121, "Remote I/O error")
        instance._stop.set()

    setattr(instance, scan_attr, scan)
    instance._scan_loop()
    assert calls["n"] == 2


def test_keypad_releases_held_keys_when_a_scan_fails():
    # #388: a held jog key must not stay down while the matrix cannot be read.
    keypad = object.__new__(KeypadInput)
    keypad._stop = threading.Event()
    keypad._queue = queue.Queue()
    keypad._active = {"2": True, "5": False}
    keypad._raw_pressed = {"2": True, "5": False}
    calls = {"n": 0}

    def scan():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(121, "Remote I/O error")
        keypad._stop.set()

    keypad._scan_matrix = scan
    keypad._scan_loop()
    assert keypad._queue.get_nowait()[1] == key_up("2")
    assert keypad._queue.empty()
    assert keypad._active == {"2": False, "5": False}


def test_encoder_releases_the_push_button_when_a_scan_fails():
    encoder = object.__new__(EncoderInput)
    encoder._stop = threading.Event()
    encoder._queue = queue.Queue()
    encoder._sw_pressed = True
    calls = {"n": 0}

    def scan():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(121, "Remote I/O error")
        encoder._stop.set()

    encoder._scan_once = scan
    encoder._scan_loop()
    assert encoder._queue.get_nowait() == key_up(ENC_PUSH)
    assert encoder._sw_pressed is False
