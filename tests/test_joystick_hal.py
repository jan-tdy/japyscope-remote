"""JoystickInput's hardware-independent logic — converting ADS1115 readings
into direction codes, and the register bytes sent to the ADC. The real
JoystickInput class needs RPi.GPIO/smbus2 (only importable on a Pi, lazily
imported inside __init__), same as encoder.py/keypad.py, so it isn't
exercised directly here — see tests/test_make_input.py for that, via a
monkeypatched stand-in."""
from firmware.hal.input.joystick import (
    JOY_X_CHANNEL,
    JOY_Y_CHANNEL,
    _Ads1115,
    _direction_from_axes,
)
from firmware.hal.input.keys import ENC_DOWN, ENC_UP, JOY_LEFT, JOY_RIGHT


def test_centered_stick_reports_no_direction():
    assert _direction_from_axes(0, 0) is None
    assert _direction_from_axes(500, -500) is None  # inside the dead zone


def test_axis_deflection_maps_to_direction():
    assert _direction_from_axes(20000, 0) == JOY_RIGHT
    assert _direction_from_axes(-20000, 0) == JOY_LEFT
    assert _direction_from_axes(0, 20000) == ENC_DOWN
    assert _direction_from_axes(0, -20000) == ENC_UP


def test_diagonal_deflection_is_not_supported():
    # Both axes past the dead zone at once = diagonal push — ignored rather
    # than guessed at, since the mount only jogs one cardinal direction at
    # a time (see docs/CODES.md).
    assert _direction_from_axes(20000, 20000) is None
    assert _direction_from_axes(-20000, 20000) is None
    assert _direction_from_axes(20000, -7000) is None


class FakeBus:
    def __init__(self, conversion=(0x80, 0x00)):
        self.writes = []
        self._conversion = conversion

    def write_i2c_block_data(self, address, register, data):
        self.writes.append((address, register, data))

    def read_i2c_block_data(self, address, register, length):
        assert length == 2
        return list(self._conversion)


def test_read_channel_selects_the_requested_mux_and_returns_conversion():
    bus = FakeBus(conversion=(0x12, 0x34))
    adc = _Ads1115(bus)

    value = adc.read_channel(JOY_X_CHANNEL)

    assert value == 0x1234
    [(address, register, data)] = bus.writes
    assert address == 0x48
    assert register == 0x01
    config = (data[0] << 8) | data[1]
    assert config & 0x7000 == 0x4000  # AIN0 vs GND (channel 0)


def test_read_channel_uses_a_different_mux_per_channel():
    bus = FakeBus()
    adc = _Ads1115(bus)
    adc.read_channel(JOY_X_CHANNEL)
    adc.read_channel(JOY_Y_CHANNEL)
    config_x = (bus.writes[0][2][0] << 8) | bus.writes[0][2][1]
    config_y = (bus.writes[1][2][0] << 8) | bus.writes[1][2][1]
    assert config_x & 0x7000 != config_y & 0x7000


def test_read_channel_is_signed_so_full_left_cannot_wrap_to_right():
    # -2 in two's complement is 0xFFFE: read unsigned it was 65534 (far "right").
    adc = _Ads1115(FakeBus(conversion=(0xFF, 0xFE)))
    assert adc.read_channel(JOY_X_CHANNEL) == -2


class _Gpio:
    def __init__(self):
        self.cleaned = None

    def cleanup(self, pins=None):
        self.cleaned = pins


class _ClosableBus(FakeBus):
    def close(self):
        pass


def _joystick_with_adc(adc):
    from firmware.hal.input.joystick import JoystickInput

    joystick = JoystickInput.__new__(JoystickInput)
    joystick._adc = adc
    return joystick


class _FixedAdc:
    def __init__(self, x, y):
        self.values = {JOY_X_CHANNEL: x, JOY_Y_CHANNEL: y}

    def read_channel(self, channel):
        return self.values[channel]


def test_real_wiring_rest_and_extremes_map_to_directions():
    # Idealised ADS1115 (+-4.096 V single-ended) with a KY-023 on 3V3 (issue #231):
    # rests near 13200, ends at 0 and ~26400.
    from firmware.hal.input import joystick as module

    center = module._DEFAULT_CENTER
    assert _direction_from_axes(13200 - center, 13200 - center) is None
    assert _direction_from_axes(26400 - center, 13200 - center) == JOY_RIGHT
    assert _direction_from_axes(0 - center, 13200 - center) == JOY_LEFT
    assert _direction_from_axes(13200 - center, 0 - center) == ENC_UP
    assert _direction_from_axes(13200 - center, 26400 - center) == ENC_DOWN


def test_calibration_uses_the_measured_rest_position():
    joystick = _joystick_with_adc(_FixedAdc(12800, 13900))
    assert joystick._calibrate_center() == (12800, 13900)


def test_calibration_falls_back_when_stick_is_held_or_adc_fails():
    from firmware.hal.input import joystick as module

    held = _joystick_with_adc(_FixedAdc(26400, 0))
    assert held._calibrate_center() == (module._DEFAULT_CENTER, module._DEFAULT_CENTER)

    class _Broken:
        def read_channel(self, channel):
            raise OSError("i2c")

    broken = _joystick_with_adc(_Broken())
    assert broken._calibrate_center() == (module._DEFAULT_CENTER, module._DEFAULT_CENTER)


def test_close_only_cleans_up_its_own_pin():
    import threading

    from firmware.hal.input.joystick import JOY_SW_PIN, JoystickInput

    joystick = JoystickInput.__new__(JoystickInput)
    joystick._stop = threading.Event()
    joystick._thread = threading.Thread(target=lambda: None)
    joystick._thread.start()
    joystick._gpio = _Gpio()
    joystick._bus = _ClosableBus()
    joystick.close()
    assert joystick._gpio.cleaned == [JOY_SW_PIN]
