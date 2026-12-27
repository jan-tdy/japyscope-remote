import queue

from firmware.hal.input.base import key_up
from firmware.hal.input.encoder import EncoderInput
from firmware.hal.input.joystick import JoystickInput
from firmware.hal.input.keypad import KeypadInput
from firmware.hal.input.keys import ENC_PUSH, JOY_RIGHT
from firmware.hal.input.simulator import SimulatorInput


def test_keypad_emits_key_up_after_existing_stable_release_debounce():
    keypad = KeypadInput.__new__(KeypadInput)
    keypad._queue = queue.Queue()
    keypad._raw_pressed = {"2": False}
    keypad._changed_at = {"2": 0.0}
    keypad._active = {"2": False}

    keypad._update_key("2", True, 0.01)
    keypad._update_key("2", True, 0.07)
    assert keypad._queue.get_nowait()[1] == "2"
    keypad._update_key("2", False, 0.08)
    keypad._update_key("2", False, 0.14)
    assert keypad._queue.get_nowait()[1] == key_up("2")


class FakeGPIO:
    LOW = 0
    HIGH = 1

    def __init__(self):
        self.level = self.HIGH

    def input(self, pin):
        return self.level


def test_encoder_button_emits_key_up_after_existing_debounce(monkeypatch):
    import firmware.hal.input.encoder as module

    encoder = EncoderInput.__new__(EncoderInput)
    encoder._gpio = FakeGPIO()
    encoder._queue = queue.Queue()
    encoder._sw_raw = encoder._gpio.HIGH
    encoder._sw_changed_at = 0.0
    encoder._sw_pressed = False
    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    encoder._gpio.level = encoder._gpio.LOW
    encoder._scan_switch()
    now[0] = module._DEBOUNCE_S + 0.01
    encoder._scan_switch()
    assert encoder._queue.get_nowait() == ENC_PUSH
    encoder._gpio.level = encoder._gpio.HIGH
    encoder._scan_switch()
    now[0] += module._DEBOUNCE_S + 0.01
    encoder._scan_switch()
    assert encoder._queue.get_nowait() == key_up(ENC_PUSH)


class FakeADC:
    def __init__(self):
        self.x = 13200
        self.y = 13200

    def read_channel(self, channel):
        return self.x if channel == 0 else self.y


def test_joystick_axis_emits_press_and_release_after_stability_debounce(monkeypatch):
    import firmware.hal.input.joystick as module

    joystick = JoystickInput.__new__(JoystickInput)
    joystick._adc = FakeADC()
    joystick._center_x = joystick._center_y = 13200
    joystick._queue = queue.Queue()
    joystick._active_direction = None
    joystick._direction_candidate = None
    joystick._direction_candidate_at = 0.0
    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    joystick._adc.x += module._DEAD_ZONE + 1
    joystick._scan_axes()
    now[0] = module._DEBOUNCE_S + 0.01
    joystick._scan_axes()
    assert joystick._queue.get_nowait() == JOY_RIGHT

    joystick._adc.x = 13200
    now[0] += 0.01
    joystick._scan_axes()
    now[0] += module._DEBOUNCE_S + 0.01
    joystick._scan_axes()
    assert joystick._queue.get_nowait() == key_up(JOY_RIGHT)


def test_simulator_infers_release_after_terminal_repeat_stops(monkeypatch):
    import firmware.hal.input.simulator as module

    simulator = SimulatorInput.__new__(SimulatorInput)
    simulator._queue = queue.Queue()
    simulator._held_jog_key = "2"
    simulator._last_jog_event = 0.0
    monkeypatch.setattr(module.time, "monotonic", lambda: module._SIMULATED_RELEASE_S)

    assert simulator.poll(timeout=0) == key_up("2")


class MatrixGPIO:
    """Electrical model of the diode-less 3x4 matrix, recording output-vs-output shorts."""
    LOW = 0
    HIGH = 1
    IN = "in"
    OUT = "out"
    PUD_UP = "pud_up"

    def __init__(self, row_pins, col_pins, pressed):
        self.row_pins, self.col_pins = row_pins, col_pins
        self.pressed = pressed  # {(row_pin, col_pin)}
        self.mode = {}
        self.level = {}
        self.shorts = []

    def setup(self, pin, mode, initial=None, pull_up_down=None):
        self.mode[pin] = mode
        if mode == self.OUT and initial is not None:
            self.level[pin] = initial

    def output(self, pin, value):
        self.level[pin] = value

    def input(self, col_pin):
        driven = [
            self.level[row] for row in self.row_pins
            if (row, col_pin) in self.pressed and self.mode[row] == self.OUT
        ]
        if self.LOW in driven and self.HIGH in driven:
            self.shorts.append(col_pin)
        return self.LOW if self.LOW in driven else self.HIGH  # column pulled up


def test_keypad_scan_never_drives_two_rows_against_each_other(monkeypatch):
    import firmware.hal.input.keypad as module

    # "2" and "5" share the middle column: both held must not short two outputs.
    col = module.COL_PINS[1]
    gpio = MatrixGPIO(module.ROW_PINS, module.COL_PINS, {(module.ROW_PINS[0], col), (module.ROW_PINS[1], col)})
    keypad = KeypadInput.__new__(KeypadInput)
    keypad._gpio = gpio
    keypad._setup_pins()
    keypad._queue = queue.Queue()
    keys = [key for row in module.KEY_LAYOUT for key in row]
    keypad._raw_pressed = {key: False for key in keys}
    keypad._changed_at = {key: 0.0 for key in keys}
    keypad._active = {key: False for key in keys}
    now = [1.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    keypad._scan_matrix()
    now[0] += module._DEBOUNCE_S + 0.01
    keypad._scan_matrix()

    assert gpio.shorts == []
    assert {keypad._queue.get_nowait()[1], keypad._queue.get_nowait()[1]} == {"2", "5"}
    assert keypad._queue.empty()
    assert all(gpio.mode[pin] == gpio.IN for pin in module.ROW_PINS), "rows must idle as inputs"


class GhostingGPIO(MatrixGPIO):
    """Connectivity model: a column reads LOW if a path reaches the driven-LOW row."""

    def input(self, col_pin):
        driven = {r for r in self.row_pins if self.mode[r] == self.OUT and self.level[r] == self.LOW}
        reached, frontier = {("c", col_pin)}, [("c", col_pin)]
        while frontier:
            kind, pin = frontier.pop()
            for r, c in self.pressed:
                other = ("r", r) if kind == "c" and c == pin else ("c", c) if kind == "r" and r == pin else None
                if other and other not in reached:
                    reached.add(other)
                    frontier.append(other)
        return self.LOW if any(("r", r) in reached for r in driven) else self.HIGH


def test_keypad_scan_ignores_ambiguous_rectangle_of_pressed_keys(monkeypatch):
    import firmware.hal.input.keypad as module

    rows, cols = module.ROW_PINS, module.COL_PINS
    # "1", "2", "4" held: scanning row of "5" ghosts it via the other three corners.
    gpio = GhostingGPIO(rows, cols, {(rows[0], cols[0]), (rows[0], cols[1]), (rows[1], cols[0])})
    keypad = KeypadInput.__new__(KeypadInput)
    keypad._gpio = gpio
    keypad._setup_pins()
    keypad._queue = queue.Queue()
    keys = [key for row in module.KEY_LAYOUT for key in row]
    keypad._raw_pressed = {key: False for key in keys}
    keypad._changed_at = {key: 0.0 for key in keys}
    keypad._active = {key: False for key in keys}
    now = [1.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    keypad._scan_matrix()
    now[0] += module._DEBOUNCE_S + 0.01
    keypad._scan_matrix()

    assert keypad._queue.empty()
    assert not keypad._raw_pressed["5"]


def test_keypad_scan_still_reads_two_keys_in_one_column(monkeypatch):
    import firmware.hal.input.keypad as module

    rows, cols = module.ROW_PINS, module.COL_PINS
    gpio = GhostingGPIO(rows, cols, {(rows[0], cols[1]), (rows[1], cols[1])})
    keypad = KeypadInput.__new__(KeypadInput)
    keypad._gpio = gpio
    keypad._setup_pins()
    keypad._queue = queue.Queue()
    keys = [key for row in module.KEY_LAYOUT for key in row]
    keypad._raw_pressed = {key: False for key in keys}
    keypad._changed_at = {key: 0.0 for key in keys}
    keypad._active = {key: False for key in keys}
    now = [1.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    keypad._scan_matrix()
    now[0] += module._DEBOUNCE_S + 0.01
    keypad._scan_matrix()

    assert {keypad._queue.get_nowait()[1], keypad._queue.get_nowait()[1]} == {"2", "5"}


def test_keypad_scan_still_emits_release_during_ambiguous_scan(monkeypatch):
    import firmware.hal.input.keypad as module

    rows, cols = module.ROW_PINS, module.COL_PINS
    # "6" was held and is now released while "1", "2", "4" form an ambiguous rectangle.
    gpio = GhostingGPIO(rows, cols, {(rows[0], cols[0]), (rows[0], cols[1]), (rows[1], cols[0])})
    keypad = KeypadInput.__new__(KeypadInput)
    keypad._gpio = gpio
    keypad._setup_pins()
    keypad._queue = queue.Queue()
    keys = [key for row in module.KEY_LAYOUT for key in row]
    keypad._raw_pressed = {key: key == "6" for key in keys}
    keypad._changed_at = {key: 0.0 for key in keys}
    keypad._active = {key: key == "6" for key in keys}
    now = [1.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    keypad._scan_matrix()
    now[0] += module._DEBOUNCE_S + 0.01
    keypad._scan_matrix()

    assert keypad._queue.get_nowait()[1] == key_up("6")
    assert keypad._queue.empty()


def test_keypad_poll_reports_when_the_press_happened_not_when_it_was_dequeued():
    keypad = KeypadInput.__new__(KeypadInput)
    keypad._queue = queue.Queue()
    keypad._queue.put((100.0, "2"))
    assert keypad.poll(0) == "2"
    assert keypad.last_event_at == 100.0


def test_keypad_and_encoder_close_clean_up_only_their_own_pins():
    import threading

    from firmware.hal.input import encoder, keypad

    class Gpio:
        cleaned = "unset"

        def cleanup(self, pins=None):
            self.cleaned = pins

    for cls, pins in (
        (keypad.KeypadInput, keypad.ROW_PINS + keypad.COL_PINS),
        (encoder.EncoderInput, [encoder.ENC_CLK_PIN, encoder.ENC_DT_PIN, encoder.ENC_SW_PIN]),
    ):
        inp = cls.__new__(cls)
        inp._stop = threading.Event()
        inp._thread = threading.Thread(target=lambda: None)
        inp._thread.start()
        inp._gpio = Gpio()
        inp.close()
        assert inp._gpio.cleaned == pins
