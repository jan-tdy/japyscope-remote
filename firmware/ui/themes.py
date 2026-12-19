"""Interface themes for the hand controller's monochrome e-ink display.

The panel is black/white only, so every theme is too — they differ only in
how the *selected* row of a list/menu screen is marked. An `invert` theme
asks the display to swap that one row to black background / white text
(honored today by `SimulatorDisplay`'s reverse video; the real e-paper
rasterizer will honor `invert_row` once it exists — see
`firmware/hal/display/epaper.py`). Non-invert themes mark the row with text
alone (an arrow prefix, or brackets around it) so they work even before that
rasterizer is implemented.

Users can add up to `MAX_CUSTOM_THEMES` themes of their own (Android Controls
tab / `/api/v1/controls`); they are stored as JSON in the `custom_themes`
setting and listed after the built-in ones.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Optional

DEFAULT_THEME = "arrow"
CUSTOM_THEMES_SETTING = "custom_themes"
CUSTOM_KEY_PREFIX = "custom-"
MAX_CUSTOM_THEMES = 5
MAX_LABEL_LEN = 20
MAX_MARKER_LEN = 3
MAX_WRAP_LEN = 2
# Printable ASCII plus the few non-ASCII marks the bundled Roboto draws.
EXTRA_GLYPHS = "•»«›‹·"


@dataclass(frozen=True)
class UITheme:
    key: str
    label: str
    marker: str  # prefix for the selected row, when not inverting
    unmarked: str  # prefix for non-selected rows (kept the same width as `marker`)
    invert: bool = False  # ask the display to render the row in reverse video
    wrap: Optional[tuple[str, str]] = None  # (before, after) wrapped around the selected row's text


THEMES: tuple[UITheme, ...] = (
    UITheme(key="arrow", label="Arrow (> marker)", marker="> ", unmarked="  "),
    UITheme(key="invert", label="Invert (black bar)", marker="", unmarked="", invert=True),
    UITheme(key="brackets", label="Brackets ([ ])", marker="", unmarked="  ", wrap=("[", "]")),
    UITheme(key="chevron", label="Chevron (» marker)", marker="» ", unmarked="  "),
    UITheme(key="bullet", label="Bullet (• marker)", marker="• ", unmarked="  "),
    UITheme(key="dash", label="Dash (- marker)", marker="- ", unmarked="  "),
    UITheme(key="angle", label="Angle (« »)", marker="", unmarked="  ", wrap=("«", "»")),
    UITheme(key="parens", label="Parentheses (( ))", marker="", unmarked="  ", wrap=("(", ")")),
    UITheme(key="braces", label="Braces ({ })", marker="", unmarked="  ", wrap=("{", "}")),
    UITheme(key="star", label="Star (* marker)", marker="* ", unmarked="  "),
    UITheme(key="hash", label="Hash (# marker)", marker="# ", unmarked="  "),
    UITheme(key="pipe", label="Pipe (| marker)", marker="| ", unmarked="  "),
    UITheme(key="invert-arrow", label="Invert + arrow", marker="> ", unmarked="  ", invert=True),
    UITheme(key="invert-brackets", label="Invert + brackets", marker="", unmarked="  ", invert=True, wrap=("[", "]")),
)


def _glyphs_ok(text: str) -> bool:
    return all((" " <= ch <= "~") or ch in EXTRA_GLYPHS for ch in text)


def custom_name_and_key(payload: dict) -> tuple[str, str]:
    """The display name and stable key (`custom-<slug>`) of a user-defined
    theme or layout; ValueError when the name is missing or unusable."""
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Name is required.")
    name = name.strip()
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if len(name) > MAX_LABEL_LEN or not slug or not name.isascii():
        raise ValueError(f"Name must be up to {MAX_LABEL_LEN} ASCII characters with a letter or digit.")
    return name, CUSTOM_KEY_PREFIX + slug


def custom_theme_from_payload(payload: dict) -> UITheme:
    """Validate a user-submitted theme definition; ValueError says what is wrong.

    Fields: `name` (label, also derives the key), `marker` (prefix for the
    selected row), `wrap` (optional `[before, after]`), `invert` (bool).
    """
    name, key = custom_name_and_key(payload)
    marker = payload.get("marker", "")
    if not isinstance(marker, str) or len(marker) > MAX_MARKER_LEN or not _glyphs_ok(marker):
        raise ValueError(f"Marker must be up to {MAX_MARKER_LEN} printable characters.")
    invert = payload.get("invert", False)
    if not isinstance(invert, bool):
        raise ValueError("Invert must be true or false.")
    wrap_raw = payload.get("wrap")
    wrap: Optional[tuple[str, str]] = None
    if wrap_raw:
        if (not isinstance(wrap_raw, (list, tuple)) or len(wrap_raw) != 2
                or not all(isinstance(part, str) and len(part) <= MAX_WRAP_LEN and _glyphs_ok(part) for part in wrap_raw)):
            raise ValueError(f"Wrap must be two strings of up to {MAX_WRAP_LEN} printable characters.")
        wrap = (wrap_raw[0], wrap_raw[1])
    if not marker and not wrap and not invert:
        raise ValueError("Give the theme a marker, a wrap or invert.")
    return UITheme(
        key=key,
        label=name,
        marker=marker,
        unmarked=" " * len(marker) if marker else ("  " if wrap else ""),
        invert=invert,
        wrap=wrap,
    )


def custom_theme_to_dict(theme: UITheme) -> dict:
    return {
        "name": theme.label,
        "marker": theme.marker,
        "wrap": list(theme.wrap) if theme.wrap else None,
        "invert": theme.invert,
    }


def load_custom_themes(raw: str) -> tuple[UITheme, ...]:
    """The stored `custom_themes` setting; entries that no longer validate are dropped."""
    try:
        entries = json.loads(raw) if raw else []
    except ValueError:
        return ()
    themes: dict[str, UITheme] = {}
    for entry in entries if isinstance(entries, list) else []:
        try:
            theme = custom_theme_from_payload(entry)
        except (ValueError, AttributeError):
            continue
        themes.setdefault(theme.key, theme)
    return tuple(themes.values())[:MAX_CUSTOM_THEMES]


def dump_custom_themes(themes: tuple[UITheme, ...]) -> str:
    return json.dumps([custom_theme_to_dict(theme) for theme in themes], ensure_ascii=False)


def all_themes(custom_raw: str = "") -> tuple[UITheme, ...]:
    return THEMES + load_custom_themes(custom_raw)


def get_theme(key: str, custom_raw: str = "") -> UITheme:
    for theme in all_themes(custom_raw):
        if theme.key == key:
            return theme
    return THEMES[0]
