#!/usr/bin/env python3
"""Generate print-and-cut SVG key legends for the SparkFun COM-14662 keypad.

Output is 1:1 in millimetres. Text is converted to outlines, so the files
print identically without any font installed. Only svg/g/rect/path elements are used, for importers that reject anything else. Each sheet has a `print` layer
(artwork, with bleed) and a `cut` layer (magenta hairline at the key size).

    python3 make_stickers.py [--key-w 8 --key-h 6 --pitch-x 13 --pitch-y 11]

Also writes a native StencilCraft project per theme (stencilcraft_export.py).
Requires fontTools, shapely and DejaVu Sans Bold (override with --font).
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path

import stencilcraft_export
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

DEFAULT_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# key id -> (T9 letters, function label, label icon). FN2/BKSP draw their own centre glyph.
KEYS = [
    ("1", "abc", "MENU", "menu_up"), ("2", "def", "JOG", "jog_up"), ("3", "ghi", "REFRESH", "refresh"),
    ("4", "jkl", "JOG", "jog_left"), ("5", "mno", "OK", None), ("6", "pqrs", "JOG", "jog_right"),
    ("7", "tuv", "MENU/SPD", "menu_down"), ("8", "wxyz", "JOG", "jog_down"), ("9", "wxyz", "BACK", "back"),
    ("FN2", "", "CANCEL", None), ("0", "space", "SPACE", None), ("BKSP", "", "DELETE", None),
]

THEMES = {
    "dark": {"bg": "#1a2247", "fg": "#dfe4f2", "accent": "#ff7a6b"},
    "light": {"bg": "#f4f4f2", "fg": "#1a2247", "accent": "#c23b3b"},
}


class Text:
    def __init__(self, font_path: str):
        self.font = TTFont(font_path)
        self.gs = self.font.getGlyphSet()
        self.cmap = self.font.getBestCmap()
        self.upm = self.font["head"].unitsPerEm

    def width(self, s: str, size: float, tracking: float = 0.0) -> float:
        adv = sum(self.font["hmtx"][self.cmap[ord(c)]][0] for c in s)
        return adv * size / self.upm + tracking * max(len(s) - 1, 0)

    def path(self, s: str, x: float, y: float, size: float, anchor: str = "start",
             tracking: float = 0.0) -> str:
        """Outline path for `s` with its baseline at y; x is the start/middle/end."""
        w = self.width(s, size, tracking)
        if anchor == "middle":
            x -= w / 2
        elif anchor == "end":
            x -= w
        scale = size / self.upm
        out = []
        for c in s:
            name = self.cmap[ord(c)]
            pen = SVGPathPen(self.gs, ntos=lambda v: f"{v:.3f}".rstrip("0").rstrip("."))
            self.gs[name].draw(TransformPen(pen, (scale, 0, 0, -scale, x, y)))
            out.append(pen.getCommands())
            x += self.font["hmtx"][name][0] * scale + tracking
        return " ".join(p for p in out if p)


def tri(cx: float, cy: float, r: float, direction: str) -> str:
    pts = {
        "up": [(cx, cy - r), (cx + r, cy + r * 0.8), (cx - r, cy + r * 0.8)],
        "down": [(cx, cy + r), (cx + r, cy - r * 0.8), (cx - r, cy - r * 0.8)],
        "left": [(cx - r, cy), (cx + r * 0.8, cy - r), (cx + r * 0.8, cy + r)],
        "right": [(cx + r, cy), (cx - r * 0.8, cy - r), (cx - r * 0.8, cy + r)],
    }[direction]
    return "M" + " L".join(f"{x:.3f} {y:.3f}" for x, y in pts) + " Z"


def refresh_icon(cx: float, cy: float, r: float) -> tuple[str, str]:
    """Clockwise open circular arc (stroke) with an arrowhead (fill) at its end."""
    a0, a1 = math.radians(-40), math.radians(250)
    p0 = (cx + r * math.cos(a0), cy + r * math.sin(a0))
    p1 = (cx + r * math.cos(a1), cy + r * math.sin(a1))
    arc = f"M{p0[0]:.3f} {p0[1]:.3f} A{r} {r} 0 1 1 {p1[0]:.3f} {p1[1]:.3f}"
    tx, ty = -math.sin(a1), math.cos(a1)
    nx, ny = math.cos(a1), math.sin(a1)
    h = r * 0.9
    tip = (p1[0] + tx * h, p1[1] + ty * h)
    b1 = (p1[0] + nx * h * 0.8, p1[1] + ny * h * 0.8)
    b2 = (p1[0] - nx * h * 0.8, p1[1] - ny * h * 0.8)
    head = "M" + " L".join(f"{x:.3f} {y:.3f}" for x, y in (tip, b1, b2)) + " Z"
    return arc, head


REF_W, REF_H = 8.0, 6.0  # artwork is drawn for this key size and scaled to the configured one


def key_art(t: Text, kid: str, letters: str, label: str, icon: str | None, theme: dict,
            prims: list | None = None) -> str:
    """Artwork for one key on a REF_W x REF_H canvas, origin at its top-left corner."""
    w, h = REF_W, REF_H
    fg, accent = theme["fg"], theme["accent"]
    parts: list[str] = []

    def fill(d: str, colour: str) -> None:
        parts.append(f'<path d="{d}" fill="{colour}"/>')
        if prims is not None:
            prims.append(("fill", d, colour))

    def stroke(d: str, colour: str, width: float) -> None:
        if prims is not None:
            prims.append(("stroke", d, colour, width))
        parts.append(f'<path d="{d}" fill="none" stroke="{colour}" stroke-width="{width}" '
                     f'stroke-linecap="round" stroke-linejoin="round"/>')

    pad = 0.9
    iy = 1.4
    ix = w - pad - 0.45
    icon_w = 1.1 if icon else 0.0
    # Function label (top row, accent colour), shrunk to fit beside the icon.
    avail = w - 2 * pad - icon_w
    size = min(1.15, avail / t.width(label, 1.0, 0.05 / 1.0) if label else 1.15)
    fill(t.path(label, pad, iy + 0.365 * size, size, "start", 0.05), accent)

    if icon in ("jog_up", "jog_down", "jog_left", "jog_right"):
        fill(tri(ix, iy, 0.5, icon.split("_")[1]), accent)
    elif icon in ("menu_up", "menu_down"):
        stroke(tri(ix, iy, 0.45, icon.split("_")[1]), accent, 0.13)
    elif icon == "refresh":
        arc, head = refresh_icon(ix, iy, 0.38)
        stroke(arc, accent, 0.13)
        fill(head, accent)
    elif icon == "back":
        stroke(f"M{ix + 0.5:.3f} {iy - 0.4:.3f} V{iy + 0.15:.3f} H{ix - 0.2:.3f}", accent, 0.13)
        fill(tri(ix - 0.45, iy + 0.15, 0.32, "left"), accent)

    cx, cy = w / 2, 3.75
    if kid == "FN2":
        fill(t.path("FN2", cx, cy + 0.9, 2.4, "middle", 0.05), fg)
    elif kid == "BKSP":
        x0, x1, y0, y1 = cx - 1.9, cx + 1.9, cy - 1.0, cy + 1.0
        stroke(f"M{x0 + 1.0:.3f} {y0:.3f} H{x1:.3f} V{y1:.3f} H{x0 + 1.0:.3f} L{x0:.3f} {cy:.3f} Z", fg, 0.2)
        c = (x0 + 1.0 + x1) / 2 + 0.1
        stroke(f"M{c - 0.45:.3f} {cy - 0.45:.3f} L{c + 0.45:.3f} {cy + 0.45:.3f} "
               f"M{c + 0.45:.3f} {cy - 0.45:.3f} L{c - 0.45:.3f} {cy + 0.45:.3f}", fg, 0.18)
    else:
        fill(t.path(kid, pad, 5.0, 3.0), fg)
        if letters == "space":
            stroke(f"M{w - pad - 1.7:.3f} 4.1 V4.7 H{w - pad:.3f} V4.1", fg, 0.16)
        elif letters:
            fill(t.path(letters, w - pad, 5.0, 1.2, "end", 0.1), fg)
    return "\n".join(parts)


def sheet(t: Text, theme: dict, a: argparse.Namespace) -> str:
    w, h, px, py, bleed, r = a.key_w, a.key_h, a.pitch_x, a.pitch_y, a.bleed, a.radius
    set_w, set_h = 2 * px + w, 3 * py + h
    gap = 8.0
    cols, rows = a.sets_x, a.sets_y
    page_w = 2 * a.margin + cols * set_w + (cols - 1) * gap
    page_h = 2 * a.margin + rows * set_h + (rows - 1) * gap + 8
    art, cut = [], []
    k = min(w / REF_W, h / REF_H)
    fit = f"translate({(w - REF_W * k) / 2:g} {(h - REF_H * k) / 2:g}) scale({k:g})"
    bg = (f'<rect x="{-bleed}" y="{-bleed}" width="{w + 2 * bleed}" height="{h + 2 * bleed}" '
          f'fill="{theme["bg"]}"/>')
    frags = [f'{bg}\n<g transform="{fit}">\n{key_art(t, kid, letters, label, icon, theme)}\n</g>'
             for kid, letters, label, icon in KEYS]
    n = 0
    for sy in range(rows):
        for sx in range(cols):
            ox = a.margin + sx * (set_w + gap)
            oy = a.margin + sy * (set_h + gap)
            for i, (kid, _, _, _) in enumerate(KEYS):
                x, y = ox + (i % 3) * px, oy + (i // 3) * py
                art.append(f'<g id="key-{kid}-{n}" transform="translate({x:g} {y:g})">\n{frags[i]}\n</g>')
                cut.append(f'<rect x="{x:g}" y="{y:g}" width="{w}" height="{h}" rx="{r}"/>')
            n += 1
    ruler_y = page_h - 4
    ruler = (f'<path d="M{a.margin} {ruler_y} H{a.margin + 10} M{a.margin} {ruler_y - 1} V{ruler_y + 1} '
             f'M{a.margin + 10} {ruler_y - 1} V{ruler_y + 1}" stroke="#000" stroke-width="0.15" fill="none"/>'
             f'<path d="{t.path("10 mm", a.margin + 12, ruler_y + 0.9, 2.4)}" fill="#000"/>')
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{page_w:g}mm" height="{page_h:g}mm" '
           f'viewBox="0 0 {page_w:g} {page_h:g}">\n'
           f'<g id="print">\n' + "\n".join(art) + f'\n{ruler}\n</g>\n'
           f'<g id="cut" fill="none" stroke="#ff00ff" stroke-width="0.1">\n' + "\n".join(cut) + '\n</g>\n</svg>\n')
    return svg


def project(t: Text, theme: dict, a: argparse.Namespace) -> str:
    """Native StencilCraft project: as many key sets as fit inside the Print & Cut marks of one page."""
    w, h, px, py = a.key_w, a.key_h, a.pitch_x, a.pitch_y
    set_w, set_h, gap = 2 * px + w, 3 * py + h, 8.0
    usable_w, usable_h = a.page_w - 2 * a.mark_safe, a.page_h - 2 * a.mark_safe
    cols, rows = int((usable_w + gap) // (set_w + gap)), int((usable_h + gap) // (set_h + gap))
    if cols < 1 or rows < 1:
        raise SystemExit("page too small for one key set inside the registration marks")
    x0 = (a.page_w - (cols * set_w + (cols - 1) * gap)) / 2
    y0 = (a.page_h - (rows * set_h + (rows - 1) * gap)) / 2
    k = min(w / REF_W, h / REF_H)
    fit = ((w - REF_W * k) / 2, (h - REF_H * k) / 2)
    key_prims: list[list] = [[] for _ in KEYS]
    for i, (kid, letters, label, icon) in enumerate(KEYS):
        key_art(t, kid, letters, label, icon, theme, key_prims[i])
    placed = []
    for sy in range(rows):
        for sx in range(cols):
            for i in range(len(KEYS)):
                placed.append({"x": x0 + sx * (set_w + gap) + (i % 3) * px,
                               "y": y0 + sy * (set_h + gap) + (i // 3) * py,
                               "k": k, "ox": fit[0], "oy": fit[1], "prims": key_prims[i]})
    return stencilcraft_export.build(placed, a.page_w, a.page_h, w, h, a.radius, theme["bg"], a.bleed)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--key-w", type=float, default=8.0, help="key cap width, mm")
    p.add_argument("--key-h", type=float, default=6.0, help="key cap height, mm")
    p.add_argument("--pitch-x", type=float, default=13.0, help="column pitch, mm")
    p.add_argument("--pitch-y", type=float, default=11.0, help="row pitch, mm")
    p.add_argument("--radius", type=float, default=0.8, help="sticker corner radius, mm")
    p.add_argument("--bleed", type=float, default=0.25, help="artwork bleed past the cut line, mm")
    p.add_argument("--margin", type=float, default=10.0)
    p.add_argument("--sets-x", type=int, default=3, help="key sets per row on the sheet")
    p.add_argument("--sets-y", type=int, default=4, help="key set rows on the sheet")
    p.add_argument("--page-w", type=float, default=210.0, help="StencilCraft project page width, mm")
    p.add_argument("--page-h", type=float, default=297.0, help="StencilCraft project page height, mm")
    p.add_argument("--mark-safe", type=float, default=20.0,
                   help="keep-out band at the page edge for Print & Cut registration marks, mm")
    p.add_argument("--font", default=DEFAULT_FONT)
    p.add_argument("--out", type=Path, default=Path(__file__).parent)
    a = p.parse_args()
    t = Text(a.font)
    for name, theme in THEMES.items():
        a.theme_name = name
        (a.out / f"keypad-stickers-{name}.svg").write_text(sheet(t, theme, a), encoding="utf-8")
        (a.out / f"keypad-stickers-{name}.stencilcraft").write_text(project(t, theme, a), encoding="utf-8")


if __name__ == "__main__":
    main()
