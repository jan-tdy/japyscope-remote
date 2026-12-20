import base64
import json
import urllib.error
import urllib.request

import pytest

from firmware import main as main_module
from firmware.hal.display.browser import BrowserDisplay
from firmware.hal.display.profiles import PROFILE_2_13
from firmware.hal.display.rasterizer import render, stride_for
from firmware.hal.input.base import key_up
from firmware.hal.input.browser import BrowserInput
from firmware.hal.input.keys import ALL_KEYS
from firmware.hal.panel_server import PanelServer


def test_draw_lines_publishes_the_same_frame_the_epaper_renders():
    display = BrowserDisplay(PROFILE_2_13)
    seq_before, _ = display.snapshot()
    display.draw_lines(["Home", "Menu"], invert_row=1, scroll=(0, 2, 0, 9))
    seq, bitmap = display.snapshot()
    assert seq == seq_before + 1
    assert bitmap == render(PROFILE_2_13, ["Home", "Menu"], 1, (0, 2, 0, 9))


def test_frame_text_is_available_for_scripts_and_agents():
    display = BrowserDisplay(PROFILE_2_13)
    display.draw_lines(["Home", "Menu"], invert_row=1)
    assert display.snapshot_with_text()[2:] == (["Home", "Menu"], 1)
    display.draw_bitmap(bytes(stride_for(PROFILE_2_13.width) * PROFILE_2_13.height))
    assert display.snapshot_with_text()[2:] == ([], None)


def test_sensitive_lines_are_redacted_and_rows_clipped():
    display = BrowserDisplay(PROFILE_2_13)
    display.draw_lines(["Password: hunter2", "Lat 49.1", "Lon 20.2", "a", "b", "c", "d", "e"])
    _, bitmap = display.snapshot()
    assert bitmap == render(PROFILE_2_13, ["Password: [REDACTED]", "Lat [REDACTED]", "Lon [REDACTED]", "a", "b", "c"])


def test_draw_bitmap_checks_size():
    display = BrowserDisplay(PROFILE_2_13)
    frame = bytes(stride_for(PROFILE_2_13.width) * PROFILE_2_13.height)
    display.draw_bitmap(frame)
    assert display.snapshot()[1] == frame
    with pytest.raises(ValueError):
        display.draw_bitmap(b"\x00")


def test_initial_frame_is_blank_white():
    seq, bitmap = BrowserDisplay(PROFILE_2_13).snapshot()
    assert seq == 0 and set(bitmap) == {0xFF}


def test_input_delivers_press_and_release_like_the_keypad():
    hal = BrowserInput()
    hal.press("2", "down")
    assert hal.poll(0.01) == "2"
    assert hal.last_event_at is not None
    hal.press("2", "up")
    assert hal.poll(0.01) == key_up("2")
    assert hal.poll(0.01) is None


def test_input_ignores_repeated_down_and_stray_up():
    hal = BrowserInput()
    hal.press("ENC_UP", "down")
    hal.press("ENC_UP", "down")
    hal.press("5", "up")
    assert hal.poll(0.01) == "ENC_UP"
    assert hal.poll(0.01) is None


@pytest.mark.parametrize("key, action", [("ENTER", "down"), ("", "down"), ("1", "tap"), ("1", None)])
def test_input_rejects_unknown_keys_and_actions(key, action):
    with pytest.raises(ValueError):
        BrowserInput().press(key, action)


def test_every_known_key_is_accepted():
    hal = BrowserInput()
    for key in ALL_KEYS:
        hal.press(key, "down")
        assert hal.poll(0.01) == key


def test_held_key_is_released_after_hold_limit():
    now = [100.0]
    hal = BrowserInput(hold_limit_s=30.0, clock=lambda: now[0])
    hal.press("4", "down")
    assert hal.poll(0.01) == "4"
    now[0] += 29
    assert hal.poll(0.01) is None
    now[0] += 2
    assert hal.poll(0.01) == key_up("4")
    assert hal.poll(0.01) is None


@pytest.fixture
def panel():
    display, input_hal = BrowserDisplay(PROFILE_2_13), BrowserInput()
    server = PanelServer(display, input_hal, "127.0.0.1", 0)
    server.start()
    try:
        yield server
    finally:
        server.stop()


def request(server, path, data=None, headers=None, method=None):
    headers = {"Content-Type": "application/json", **(headers or {})} if data is not None else (headers or {})
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.port}{path}", data=data, headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers


def test_serves_the_page_and_its_assets(panel):
    for path, marker in (("/", b"<canvas"), ("/panel.js", b"/screen"), ("/panel.css", b"#screen")):
        status, body, headers = request(panel, path)
        assert status == 200 and marker in body
        assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert request(panel, "/missing")[0] == 404
    assert request(panel, "/../panel_server.py")[0] == 404


def test_screen_returns_frame_then_unchanged_marker(panel):
    panel.display.draw_lines(["Home"])
    status, body, _ = request(panel, "/screen")
    frame = json.loads(body)
    assert status == 200
    assert (frame["width"], frame["height"], frame["profile"]) == (250, 122, "2.13in")
    assert base64.b64decode(frame["bitmap"]) == render(PROFILE_2_13, ["Home"])
    assert frame["lines"] == ["Home"] and frame["invert_row"] is None
    again = json.loads(request(panel, f"/screen?since={frame['seq']}")[1])
    assert again == {"seq": frame["seq"], "unchanged": True}
    panel.display.draw_lines(["Menu"])
    assert "bitmap" in json.loads(request(panel, f"/screen?since={frame['seq']}")[1])


def test_key_post_reaches_the_input(panel):
    status, _, _ = request(panel, "/key", json.dumps({"key": "ENC_PUSH", "action": "down"}).encode())
    assert status == 200
    assert panel.input.poll(0.5) == "ENC_PUSH"
    request(panel, "/key", json.dumps({"key": "ENC_PUSH", "action": "up"}).encode())
    assert panel.input.poll(0.5) == key_up("ENC_PUSH")


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b"{}", b'{"key": 5, "action": "down"}', b'{"key": "nope", "action": "down"}',
    b'{"key": "1", "action": "hold"}',
])
def test_key_post_rejects_bad_payloads(panel, body):
    assert request(panel, "/key", body)[0] == 400
    assert panel.input.poll(0.01) is None


def test_key_post_rejects_non_json_content_type_and_big_bodies(panel):
    body = json.dumps({"key": "1", "action": "down"}).encode()
    assert request(panel, "/key", body, {"Content-Type": "text/plain"})[0] == 415
    assert request(panel, "/key", b"x" * 2000)[0] == 413
    assert request(panel, "/other", body)[0] == 404
    assert panel.input.poll(0.01) is None


def test_cross_origin_and_foreign_host_requests_are_refused(panel):
    body = json.dumps({"key": "1", "action": "down"}).encode()
    assert request(panel, "/key", body, {"Origin": "http://evil.example"})[0] == 403
    assert request(panel, "/key", body, {"Host": "evil.example"})[0] == 403
    assert request(panel, "/screen", headers={"Host": "evil.example"})[0] == 403
    assert panel.input.poll(0.01) is None
    same_origin = {"Origin": f"http://127.0.0.1:{panel.port}"}
    assert request(panel, "/key", body, same_origin)[0] == 200


def test_stop_releases_the_port():
    server = PanelServer(BrowserDisplay(PROFILE_2_13), BrowserInput(), "127.0.0.1", 0)
    server.start()
    port = server.port
    server.stop()
    reuse = PanelServer(BrowserDisplay(PROFILE_2_13), BrowserInput(), "127.0.0.1", port)
    reuse.server_close()


def test_panel_port_requires_simulate(capsys):
    with pytest.raises(SystemExit) as exc:
        main_module.main(["--panel-port", "8765"])
    assert exc.value.code == 2
    assert "--panel-port requires --simulate" in capsys.readouterr().err


def test_panel_port_range_is_checked(capsys):
    with pytest.raises(SystemExit):
        main_module.main(["--simulate", "--panel-port", "70000"])
    assert "0-65535" in capsys.readouterr().err


def test_port_in_use_exits_with_a_message(panel):
    with pytest.raises(SystemExit) as exc:
        main_module.start_browser_panel("127.0.0.1", panel.port)
    assert "Cannot start the browser front panel" in str(exc.value)


def test_main_runs_the_controller_against_the_panel(tmp_path, monkeypatch):
    seen = {}

    class StopAfterFirstFrame:
        def __init__(self, display, input_hal, *args, **kwargs):
            seen["display"], seen["input"] = display, input_hal
            self.running = True

        def run(self):
            seen["display"].draw_lines(["Hello"])
            seen["frame"] = seen["display"].snapshot()

        def stop_motion(self):
            pass

    monkeypatch.setattr(main_module, "ControllerUI", StopAfterFirstFrame)
    monkeypatch.setattr(main_module, "run_telescope_flush_loop", lambda *a: None)
    assert main_module.main(["--simulate", "--panel-port", "0", "--db", str(tmp_path / "t.db")]) == 0
    assert isinstance(seen["display"], BrowserDisplay) and isinstance(seen["input"], BrowserInput)
    assert seen["frame"][1] == render(PROFILE_2_13, ["Hello"])
