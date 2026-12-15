"""Write the keypad legends as a native StencilCraft project (`.stencilcraft`, format version 2).

Strokes are converted to filled outlines because StencilCraft prints fills only.
"""
from __future__ import annotations

import json
import math
import re
from typing import Iterable

from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

_TOKEN = re.compile(r"[MLHVQCAZ]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_ARC_STEP = math.radians(6)
_ROUND = 8  # buffer segments per quarter circle

Point = tuple[float, float]


def _arc_points(p0: Point, rx: float, large: int, sweep: int, p1: Point) -> list[Point]:
    """Circular arc (rx == ry, no rotation) from p0 to p1 as a polyline, endpoints included."""
    (x0, y0), (x1, y1) = p0, p1
    dx, dy = (x0 - x1) / 2, (y0 - y1) / 2
    d2 = dx * dx + dy * dy
    r2 = rx * rx
    if d2 == 0:
        return [p1]
    root = math.sqrt(max(r2 / d2 - 1, 0.0))
    if bool(large) == bool(sweep):
        root = -root
    cx = root * dy + (x0 + x1) / 2
    cy = -root * dx + (y0 + y1) / 2
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    delta = a1 - a0
    if sweep and delta < 0:
        delta += 2 * math.pi
    elif not sweep and delta > 0:
        delta -= 2 * math.pi
    n = max(int(abs(delta) / _ARC_STEP), 2)
    return [(cx + rx * math.cos(a0 + delta * i / n), cy + rx * math.sin(a0 + delta * i / n)) for i in range(1, n + 1)]


def parse(d: str) -> list[tuple[list[tuple], bool]]:
    """SVG path data (absolute M L H V Q C A Z) -> contours of ('M'|'L'|'C', points...) and a closed flag.

    Quadratics become cubics and arcs become polylines.
    """
    tokens = _TOKEN.findall(d)
    contours: list[tuple[list[tuple], bool]] = []
    segs: list[tuple] = []
    closed = False
    cur: Point = (0.0, 0.0)
    start: Point = (0.0, 0.0)
    i = 0
    cmd = ""

    def num() -> float:
        nonlocal i
        i += 1
        return float(tokens[i - 1])

    def flush() -> None:
        nonlocal segs, closed
        if segs:
            contours.append((segs, closed))
        segs, closed = [], False

    while i < len(tokens):
        if tokens[i] in "MLHVQCAZ":
            cmd = tokens[i]
            i += 1
            if cmd == "Z":
                closed = True
                cur = start
                continue
        if cmd == "M":
            flush()
            cur = start = (num(), num())
            segs.append(("M", cur))
            cmd = "L"
        elif cmd == "L":
            cur = (num(), num())
            segs.append(("L", cur))
        elif cmd == "H":
            cur = (num(), cur[1])
            segs.append(("L", cur))
        elif cmd == "V":
            cur = (cur[0], num())
            segs.append(("L", cur))
        elif cmd == "Q":
            q, p = (num(), num()), (num(), num())
            c1 = (cur[0] + 2 / 3 * (q[0] - cur[0]), cur[1] + 2 / 3 * (q[1] - cur[1]))
            c2 = (p[0] + 2 / 3 * (q[0] - p[0]), p[1] + 2 / 3 * (q[1] - p[1]))
            segs.append(("C", c1, c2, p))
            cur = p
        elif cmd == "C":
            c1, c2, p = (num(), num()), (num(), num()), (num(), num())
            segs.append(("C", c1, c2, p))
            cur = p
        elif cmd == "A":
            rx, _ry, _rot, large, sweep = num(), num(), num(), int(num()), int(num())
            p = (num(), num())
            for q in _arc_points(cur, rx, large, sweep, p):
                segs.append(("L", q))
            cur = p
        else:
            raise ValueError(f"unsupported path command {cmd!r}")
    flush()
    return contours


def _flatten(segs: list[tuple]) -> list[Point]:
    pts: list[Point] = []
    for s in segs:
        if s[0] in ("M", "L"):
            pts.append(s[1])
        else:
            p0, (c1, c2, p) = pts[-1], s[1:]
            for k in range(1, 9):
                t = k / 8
                u = 1 - t
                pts.append((u**3 * p0[0] + 3 * u * u * t * c1[0] + 3 * u * t * t * c2[0] + t**3 * p[0],
                            u**3 * p0[1] + 3 * u * u * t * c1[1] + 3 * u * t * t * c2[1] + t**3 * p[1]))
    return pts


def _pt(p: Point) -> dict:
    return {"x": round(p[0], 3), "y": round(p[1], 3)}


def _elements(contours: Iterable[tuple[list[tuple], bool]], tx) -> list:
    out: list = []
    for segs, closed in contours:
        for s in segs:
            if s[0] == "M":
                out.append({"MoveTo": _pt(tx(s[1]))})
            elif s[0] == "L":
                out.append({"LineTo": _pt(tx(s[1]))})
            else:
                out.append({"CurveTo": [_pt(tx(p)) for p in s[1:]]})
        if closed:
            out.append("ClosePath")
    return out


def _polygon_elements(geom, tx) -> list:
    polys = list(geom.geoms) if isinstance(geom, MultiPolygon) else [geom]
    out: list = []
    for poly in polys:
        poly = orient(poly, 1.0)
        for ring in [poly.exterior, *poly.interiors]:
            pts = list(ring.coords)[:-1]
            out.append({"MoveTo": _pt(tx(pts[0]))})
            out += [{"LineTo": _pt(tx(p))} for p in pts[1:]]
            out.append("ClosePath")
    return out


def stroke_elements(d: str, width: float, tx) -> list:
    """Filled outline of a round-capped, round-joined stroke."""
    parts = []
    for segs, closed in parse(d):
        pts = _flatten(segs)
        if closed and len(pts) > 2:
            parts.append(Polygon(pts).exterior.buffer(width / 2, _ROUND))
        elif len(pts) > 1:
            parts.append(LineString(pts).buffer(width / 2, _ROUND))
    return _polygon_elements(unary_union(parts), tx)


def rounded_rect(w: float, h: float, r: float, tx) -> list:
    k = 0.5522847498 * r
    pts = [
        ("M", (r, 0)), ("L", (w - r, 0)), ("C", (w - r + k, 0), (w, r - k), (w, r)),
        ("L", (w, h - r)), ("C", (w, h - r + k), (w - r + k, h), (w - r, h)),
        ("L", (r, h)), ("C", (r - k, h), (0, h - r + k), (0, h - r)),
        ("L", (0, r)), ("C", (0, r - k), (r - k, 0), (r, 0)),
    ]
    return _elements([(pts, True)], tx)


def build(keys: list[dict], page_w: float, page_h: float, key_w: float, key_h: float, radius: float,
          bg: str, bleed: float) -> str:
    """`keys`: dicts with x, y (mm on the page), k, ox, oy (artwork fit) and prims.

    Artwork shapes (background, outlined text and icons) sit in a Print-then-cut operation so they
    show on the canvas and in the Print & Cut page; one unpainted contour per key sits in a Cut
    operation, so only the contours are cut. The printed background extends `bleed` mm past the
    contour.
    """
    shapes: list[dict] = []
    art_ids: list[int] = []
    cut_ids: list[int] = []

    def add(path: list, production: dict | None) -> int:
        shape = {"id": len(shapes) + 1, "path": path}
        if production:
            shape["production"] = production
        shapes.append(shape)
        return shape["id"]

    for key in keys:
        def key_tx(p: Point, key=key) -> Point:
            return (p[0] + key["x"], p[1] + key["y"])

        def art_tx(p: Point, key=key) -> Point:
            return (key["x"] + key["ox"] + p[0] * key["k"], key["y"] + key["oy"] + p[1] * key["k"])

        outline = rounded_rect(key_w, key_h, radius, key_tx)
        backdrop = rounded_rect(key_w + 2 * bleed, key_h + 2 * bleed, radius + bleed,
                                lambda p, key=key: (p[0] + key["x"] - bleed, p[1] + key["y"] - bleed))
        art_ids.append(add(backdrop, {"fill_color": bg, "material": "Sticker vinyl"}))
        for prim in key["prims"]:
            if prim[0] == "fill":
                _, d, colour = prim
                path = _elements(parse(d), art_tx)
            else:
                _, d, colour, width = prim
                path = stroke_elements(d, width * key["k"], art_tx)
            art_ids.append(add(path, {"fill_color": colour, "material": "Sticker vinyl"}))
        cut_ids.append(add(outline, {"material": "Sticker vinyl"}))
    settings = {"power": 0.0, "speed_mm_per_min": 0.0, "passes": 1, "focus_mm": 0.0, "kerf_mm": 0.0,
                "tabs": [], "tip": None, "deboss": False, "punch_diameter_mm": None}
    doc = {
        "stencilcraft": {"name": "stencilcraft", "version": 2},
        "board": {"width_mm": round(page_w, 3), "height_mm": round(page_h, 3)},
        "board-setup": {"media": "printable sticker paper", "registration_marks": True},
        "kerf": {"width_mm": 0.0, "apply_to_exports": False},
        "layers": [
            {"name": "Artwork", "visible": True, "members": art_ids},
            {"name": "Cut contour", "visible": True, "members": cut_ids},
        ],
        "operations": [
            {"id": 1, "name": "Print", "kind": "print-then-cut", "visible": True, "members": art_ids,
             "settings": settings},
            {"id": 2, "name": "Cut contour", "kind": "cut", "visible": True, "members": cut_ids,
             "settings": settings},
        ],
        "next-shape-id": len(shapes) + 1,
        "images": [],
        "shapes": shapes,
    }
    return json.dumps(doc, separators=(",", ":")) + "\n"
