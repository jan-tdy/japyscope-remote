import json
import os

import pytest

from firmware.hal.input.base import key_up
from firmware.hal.input.keys import ENC_DOWN, ENC_PUSH
from firmware.ui.layouts import (
    LAYOUTS, MAX_CUSTOM_LAYOUTS, custom_layout_from_payload, dump_custom_layouts, load_custom_layouts,
)
from firmware.ui.themes import (
    MAX_CUSTOM_THEMES, THEMES, all_themes, custom_theme_from_payload, dump_custom_themes, get_theme,
    load_custom_themes,
)
from shared.db import SettingsRepo, db_session
from tests.test_ui import make_ui
from tests.test_webui import API_HEADERS, _controls_client


def test_builtin_theme_keys_are_unique_and_unmarked_width_matches():
    assert len({theme.key for theme in THEMES}) == len(THEMES) >= 10
    for theme in THEMES:
        assert len(theme.unmarked) >= len(theme.marker)


def test_custom_theme_validation():
    theme = custom_theme_from_payload({"name": "My Star", "marker": "* "})
    assert (theme.key, theme.label, theme.marker, theme.unmarked) == ("custom-my-star", "My Star", "* ", "  ")
    wrapped = custom_theme_from_payload({"name": "Wrap", "wrap": ["<", ">"], "invert": True})
    assert wrapped.wrap == ("<", ">") and wrapped.invert and wrapped.marker == ""


@pytest.mark.parametrize("payload", [
    {},
    {"name": ""},
    {"name": "x" * 21, "marker": ">"},
    {"name": "Ž", "marker": ">"},
    {"name": "!!!", "marker": ">"},
    {"name": "A"},  # no marker, wrap or invert
    {"name": "A", "marker": ">>>>"},
    {"name": "A", "marker": "→"},  # glyph the bundled font cannot draw
    {"name": "A", "marker": "\n"},
    {"name": "A", "marker": 5},
    {"name": "A", "invert": "yes"},
    {"name": "A", "wrap": ["["]},
    {"name": "A", "wrap": ["[[[", "]"]},
    {"name": "A", "wrap": "[]"},
])
def test_custom_theme_rejects_bad_payload(payload):
    with pytest.raises(ValueError):
        custom_theme_from_payload(payload)


def test_load_custom_themes_drops_garbage_and_caps():
    good = [{"name": f"T{i}", "marker": "*"} for i in range(MAX_CUSTOM_THEMES + 2)]
    raw = json.dumps([*good[:2], {"name": ""}, "junk", good[0], *good[2:]])
    keys = [theme.key for theme in load_custom_themes(raw)]
    assert keys == [f"custom-t{i}" for i in range(MAX_CUSTOM_THEMES)]
    assert load_custom_themes("not json") == () and load_custom_themes('{"a": 1}') == ()


def test_get_theme_finds_custom_and_falls_back():
    raw = dump_custom_themes((custom_theme_from_payload({"name": "Mine", "marker": "# "}),))
    assert get_theme("custom-mine", raw).marker == "# "
    assert get_theme("custom-mine", "").key == THEMES[0].key
    assert all_themes(raw)[-1].key == "custom-mine"


def test_ui_lists_and_applies_custom_theme():
    ui, conn, path = make_ui()
    try:
        repo = SettingsRepo(conn)
        repo.set("custom_themes", dump_custom_themes((custom_theme_from_payload({"name": "Mine", "marker": "# "}),)))
        ui._set("THEME", len(THEMES))
        assert ui.display.lines[-1] == "> Mine"  # still drawn with the active (arrow) theme
        ui.handle(ENC_PUSH)
        assert repo.get("ui_theme") == "custom-mine"
        ui._set("MENU", 0)
        assert ui.display.lines[1] == f"# {ui._t('menu.time_sync')}"
    finally: conn.close(); os.unlink(path)


def test_builtin_layout_keys_are_unique_permutations():
    assert len({layout.key for layout in LAYOUTS}) == len(LAYOUTS)
    for layout in LAYOUTS:
        mapping = layout.mapping()
        assert set(mapping) == set(mapping.values())


@pytest.mark.parametrize("payload", [
    {"name": "A"},
    {"name": "A", "map": {}},
    {"name": "A", "map": []},
    {"name": "A", "map": {"5": "5"}},  # changes nothing
    {"name": "A", "map": {"5": "9"}},  # 9 is not itself remapped: key 5 would be lost
    {"name": "A", "map": {"5": "9", "9": "9"}},
    {"name": "A", "map": {"5": "x", "x": "5"}},
    {"name": "A", "map": {"5": 9, "9": 5}},
    {"name": "", "map": {"5": "9", "9": "5"}},
])
def test_custom_layout_rejects_bad_payload(payload):
    with pytest.raises(ValueError):
        custom_layout_from_payload(payload)


def test_custom_layout_accepts_cycle_and_drops_identity_entries():
    layout = custom_layout_from_payload({"name": "Cycle", "map": {"1": "2", "2": "3", "3": "1", "4": "4"}})
    assert layout.key == "custom-cycle"
    assert layout.mapping() == {"1": "2", "2": "3", "3": "1"}
    assert layout.inverse() == {"2": "1", "3": "2", "1": "3"}


def test_load_custom_layouts_drops_garbage_and_caps():
    swap = lambda i: {"name": f"L{i}", "map": {"5": "9", "9": "5"}}
    raw = json.dumps([swap(0), {"name": "bad", "map": {"5": "9"}}, "junk", *[swap(i) for i in range(1, MAX_CUSTOM_LAYOUTS + 2)]])
    assert [layout.key for layout in load_custom_layouts(raw)] == [f"custom-l{i}" for i in range(MAX_CUSTOM_LAYOUTS)]
    assert load_custom_layouts("not json") == ()
    assert dump_custom_layouts(()) == "[]"


def _use_layout(conn, key, custom=None):
    repo = SettingsRepo(conn)
    if custom is not None:
        repo.set("custom_layouts", dump_custom_layouts((custom,)))
    repo.set("button_layout", key)


def test_swap_ok_back_layout_swaps_roles_of_5_and_9():
    ui, conn, path = make_ui()
    try:
        _use_layout(conn, "swap-ok-back")
        ui._set("MENU", 0)
        ui.handle("5")  # now "back"
        assert ui.state.screen == "IDLE"
        ui._set("MENU", 0)
        ui.handle("9")  # now "OK"
        assert ui.state.screen == "TIME_SYNC"
    finally: conn.close(); os.unlink(path)


def test_default_layout_keeps_keys():
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        ui.handle("5")
        assert ui.state.screen == "TIME_SYNC"
    finally: conn.close(); os.unlink(path)


def test_layout_does_not_remap_literal_digit_screens():
    texts = []
    for layout in ("default", "swap-ok-back"):
        ui, conn, path = make_ui()
        try:
            _use_layout(conn, layout)
            ui._set("TYPE")
            ui.handle("5")
            texts.append(ui.state.text)
        finally: conn.close(); os.unlink(path)
    assert texts[0] == texts[1] != ""


def test_inverted_jog_layout_jogs_and_releases_the_swapped_direction():
    ui, conn, path = make_ui()
    try:
        _use_layout(conn, "inverted-jog")
        ui.state.screen = "IDLE"
        ui.handle("6")
        assert ui.indi.jogs == [("W", 1)]
        ui.handle(key_up("6"))
        assert ui.indi.jog_stops == ["W"]
    finally: conn.close(); os.unlink(path)


def test_key_hints_follow_the_layout():
    ui, conn, path = make_ui()
    try:
        ui._set("ERROR")
        assert "push/9=back" in ui.display.lines
        _use_layout(conn, "swap-ok-back")
        ui._set("ERROR")
        assert "push/5=back" in ui.display.lines
        _use_layout(conn, "inverted-jog")
        ui.state.screen = "ALIGN_JOG"
        ui.render()
        assert any("8/2/6/4/stick=jog" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_layout_menu_selects_and_persists_layout():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = len(ui.menu) - 1; ui.handle(ENC_PUSH)
        assert ui.state.screen == "LAYOUT" and ui.state.index == 0
        ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)
        assert ui.state.screen == "MENU"
        assert SettingsRepo(conn).get("button_layout") == LAYOUTS[1].key
    finally: conn.close(); os.unlink(path)


def test_api_controls_custom_theme_lifecycle(tmp_path):
    client, db_path = _controls_client(tmp_path, [])

    def post(**payload):
        return client.post("/api/v1/controls", json=payload, headers=API_HEADERS)

    response = post(action="save-custom-theme", name="Mine", marker="# ")
    assert response.status_code == 200
    data = response.get_json()
    assert data["custom_themes"] == [
        {"key": "custom-mine", "name": "Mine", "marker": "# ", "wrap": None, "invert": False}
    ]
    assert any(item["key"] == "custom-mine" for item in data["themes"])

    assert post(action="set-theme", theme="custom-mine").get_json()["theme"] == "custom-mine"
    assert post(action="save-custom-theme", name="Mine", marker="* ").get_json()["custom_themes"][0]["marker"] == "* "
    assert post(action="save-custom-theme", name="Mine").status_code == 400

    for i in range(MAX_CUSTOM_THEMES - 1):
        assert post(action="save-custom-theme", name=f"T{i}", marker="*").status_code == 200
    assert post(action="save-custom-theme", name="One more", marker="*").status_code == 400

    assert post(action="delete-custom-theme", theme="arrow").status_code == 400
    data = post(action="delete-custom-theme", theme="custom-mine").get_json()
    assert data["theme"] == "arrow" and len(data["custom_themes"]) == MAX_CUSTOM_THEMES - 1


def test_api_controls_custom_layout_lifecycle(tmp_path):
    client, db_path = _controls_client(tmp_path, [])

    def post(**payload):
        return client.post("/api/v1/controls", json=payload, headers=API_HEADERS)

    data = client.get("/api/v1/controls", headers=API_HEADERS).get_json()
    assert data["layout"] == "default" and any(item["key"] == "mirrored" for item in data["layouts"])

    assert post(action="set-layout", layout="swap-ok-back").get_json()["layout"] == "swap-ok-back"
    assert post(action="set-layout", layout="nope").status_code == 400

    response = post(action="save-custom-layout", name="Mine", map={"5": "9", "9": "5"})
    assert response.status_code == 200
    assert response.get_json()["custom_layouts"][0]["map"] == {"5": "9", "9": "5"}
    assert post(action="save-custom-layout", name="Bad", map={"5": "9"}).status_code == 400

    assert post(action="set-layout", layout="custom-mine").get_json()["layout"] == "custom-mine"
    for i in range(MAX_CUSTOM_LAYOUTS - 1):
        assert post(action="save-custom-layout", name=f"L{i}", map={"1": "7", "7": "1"}).status_code == 200
    assert post(action="save-custom-layout", name="One more", map={"1": "7", "7": "1"}).status_code == 400

    assert post(action="delete-custom-layout", layout="mirrored").status_code == 400
    data = post(action="delete-custom-layout", layout="custom-mine").get_json()
    assert data["layout"] == "default" and len(data["custom_layouts"]) == MAX_CUSTOM_LAYOUTS - 1
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("button_layout") == "default"
