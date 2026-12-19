"""Button layouts for the hand controller's keypad.

A layout swaps the roles of keypad digit keys before the UI sees them, so
e.g. a layout that swaps 5 and 9 turns the physical 9 key into "OK" and the
5 key into "back". Screens that read digits literally (T9 search, Dev Tools
code, sudo password) are never remapped. On-screen key hints follow the
layout (see `ControllerUI._localize_key_hints`).

Besides the built-in layouts, users can store up to `MAX_CUSTOM_LAYOUTS` of
their own as JSON in the `custom_layouts` setting (`/api/v1/controls`).
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from firmware.hal.input.keys import DIGITS

from .themes import custom_name_and_key

DEFAULT_LAYOUT = "default"
CUSTOM_LAYOUTS_SETTING = "custom_layouts"
LAYOUT_SETTING = "button_layout"
MAX_CUSTOM_LAYOUTS = 5
# Screens where digit keys are typed characters, never commands.
LITERAL_DIGIT_SCREENS = frozenset({"TYPE", "DEVTOOLS", "SUDO_SET"})


@dataclass(frozen=True)
class ButtonLayout:
    key: str
    label: str
    # (pressed key, key the UI sees) for every key that changes
    swaps: tuple[tuple[str, str], ...] = ()

    def mapping(self) -> dict[str, str]:
        return dict(self.swaps)

    def inverse(self) -> dict[str, str]:
        return {logical: pressed for pressed, logical in self.swaps}


def _pairs(*pairs: tuple[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(item for a, b in pairs for item in ((a, b), (b, a)))


LAYOUTS: tuple[ButtonLayout, ...] = (
    ButtonLayout(key=DEFAULT_LAYOUT, label="Default"),
    ButtonLayout(key="swap-ok-back", label="Swap OK (5) / Back (9)", swaps=_pairs(("5", "9"))),
    ButtonLayout(key="swap-scroll", label="Swap scroll (1 / 7)", swaps=_pairs(("1", "7"))),
    ButtonLayout(key="inverted-jog", label="Inverted jog (2/8, 4/6)", swaps=_pairs(("2", "8"), ("4", "6"))),
    ButtonLayout(key="mirrored", label="Mirrored columns", swaps=_pairs(("1", "3"), ("4", "6"), ("7", "9"))),
)


def custom_layout_from_payload(payload: dict) -> ButtonLayout:
    """Validate a user-submitted layout; ValueError says what is wrong.

    Fields: `name` and `map`, an object from pressed key to the key the UI
    should see. The keys that appear must be a permutation of themselves,
    so no function is lost or doubled.
    """
    name, key = custom_name_and_key(payload)
    raw = payload.get("map")
    if not isinstance(raw, dict) or not raw:
        raise ValueError("Map must be an object of digit keys.")
    if not all(isinstance(k, str) and isinstance(v, str) and k in DIGITS and v in DIGITS for k, v in raw.items()):
        raise ValueError("Map may only use the digit keys 0-9.")
    changed = {k: v for k, v in raw.items() if k != v}
    if not changed:
        raise ValueError("Map must change at least one key.")
    if set(changed) != set(changed.values()):
        raise ValueError("Every key in the map must also be the target of another one.")
    return ButtonLayout(key=key, label=name, swaps=tuple(sorted(changed.items())))


def load_custom_layouts(raw: str) -> tuple[ButtonLayout, ...]:
    """The stored `custom_layouts` setting; entries that no longer validate are dropped."""
    try:
        entries = json.loads(raw) if raw else []
    except ValueError:
        return ()
    layouts: dict[str, ButtonLayout] = {}
    for entry in entries if isinstance(entries, list) else []:
        try:
            layout = custom_layout_from_payload(entry)
        except (ValueError, AttributeError):
            continue
        layouts.setdefault(layout.key, layout)
    return tuple(layouts.values())[:MAX_CUSTOM_LAYOUTS]


def custom_layout_to_dict(layout: ButtonLayout) -> dict:
    return {"name": layout.label, "map": layout.mapping()}


def dump_custom_layouts(layouts: tuple[ButtonLayout, ...]) -> str:
    return json.dumps([custom_layout_to_dict(layout) for layout in layouts])


def all_layouts(custom_raw: str = "") -> tuple[ButtonLayout, ...]:
    return LAYOUTS + load_custom_layouts(custom_raw)


def get_layout(key: str, custom_raw: str = "") -> ButtonLayout:
    for layout in all_layouts(custom_raw):
        if layout.key == key:
            return layout
    return LAYOUTS[0]
