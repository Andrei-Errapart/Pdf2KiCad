#!/usr/bin/env python3
# Copyright (C) 2026 Andrei Errapart
# SPDX-License-Identifier: GPL-2.0-or-later
"""
pdf_dump — Dump vector lines, curves, rectangles, and text from a PDF as JSON.

Uses PyMuPDF (fitz) to extract drawing primitives and text spans from each
page, converting coordinates from PDF points to millimeters.

Output: a JSON object with a "pages" array, each containing "lines",
"curves", "rectangles", and "texts" arrays. With "--decode", pages also
contain a "decoded" object with component bodies, pins, wires, and global
labels inferred from OrCAD off-page connectors.

Usage:
    scripts/pdf_dump <input.pdf> [--page N] [--raw] [--decode]
"""

from __future__ import annotations

import argparse
import cmath
import itertools
import json
import math
import re
import sys
from dataclasses import dataclass

try:
    import fitz  # PyMuPDF
except ImportError:
    print("PyMuPDF not found. Install with: pip install PyMuPDF",
          file=sys.stderr)
    sys.exit(1)


PT_TO_MM = 25.4 / 72.0
# OrCAD schematic PDF drawing colors documented in doc/ORCAD_PDF_FORMAT.md.
BODY_COLOR = "#cc8005"
PIN_COLOR = "#aa8744"
WIRE_COLOR = "#4200ff"
PIN_NUMBER_COLOR = "#000000"
PIN_NAME_COLOR = "#0000cc"
GLOBAL_LABEL_TEXT_COLOR = "#ff0000"
GLOBAL_LABEL_PAGE_REFERENCE_RE = re.compile(
    r"<[0-9]+(?:\s*,\s*[0-9]+)*>"
)
NO_CONNECT_COLOR = "#803f00"

# Altium Designer PDFs (llPDFLib) draw wires, pins, and bodies with the
# default Altium scheme below.  normalize_altium_page() maps those primitives
# onto the OrCAD colors above so one decode pipeline serves both flavors; the
# original color is preserved in "source_color" for graphics emission.
ALTIUM_WIRE_COLOR = "#000080"
ALTIUM_GRAPHIC_COLOR = "#0000ff"
ALTIUM_BODY_FILL = "#ffffb0"
ALTIUM_ACCENT_COLOR = "#800000"  # body outlines, power glyphs, net labels
# Blue-gray by default; navy where the scheme gives junctions the wire color.
# Where it gives them the accent color, that color alone does not tell them.
ALTIUM_JUNCTION_FILLS = ("#4b4b94", "#4c4c94", ALTIUM_WIRE_COLOR)
ALTIUM_NOERC_COLOR = "#ff0000"
ALTIUM_TEXT_COLOR = "#000080"  # designators, values, comments
# Not-fitted variant parts print dimmed: gray symbols/texts, pink power
# glyphs.  Text spans carry the exact color; stroked paths lose one LSB to
# float truncation.
ALTIUM_DNP_COLOR = "#bfbfbf"
ALTIUM_DNP_DRAW_COLORS = ("#bebebe", "#bfbfbf")
ALTIUM_DIMMED_ACCENT_COLOR = "#d0a2a2"
# PDF/A re-encoders (3-Heights) pass colors through a color-space transform
# that moves each 8-bit channel by up to two LSB (#000080 -> #000081,
# #d0a2a2 -> #d1a4a4).  Colors this close to the palette are snapped back.
ALTIUM_PALETTE = (
    ALTIUM_WIRE_COLOR,
    ALTIUM_GRAPHIC_COLOR,
    ALTIUM_BODY_FILL,
    ALTIUM_ACCENT_COLOR,
    *ALTIUM_JUNCTION_FILLS,
    ALTIUM_NOERC_COLOR,
    *ALTIUM_DNP_DRAW_COLORS,
    ALTIUM_DIMMED_ACCENT_COLOR,
)
ALTIUM_PALETTE_TOL = 3
GEOM_TOL = 0.18
EDGE_TOL = 0.30
MIN_SYMBOL_W = 2.0
MIN_SYMBOL_H = 2.0
PIN_NUMBER_MAX_LEN = 4
PIN_NAME_TOL = 0.45
CHEVRON_MIN_ARM = 0.25
CHEVRON_MAX_ARM = 3.0
CHEVRON_POINT_TOL = 0.12
REF_RE = re.compile(
    r"^(?:U|CN|PCIE|JSW|J|P|R|C|LD|L|D|Q|Y|FB|NF|FL|GP|TP|SW|DSW|SD|SCR|SNAP"
    r"|SP|S|X|F|VR|V|H|MECH|MP|PM|KK|T)\d+[A-Z]?$"
)
# Altium libraries use designator prefixes Capture designs do not: relays
# (K1A..K1D), board-to-board connectors (JM1), jumpers (JP1), batteries and
# buzzers (B1), mounting holes (MH1), lamps (LP1), resistor networks and
# variable parts (RN1, RV1, RT1), crystals (XT1), Zener diodes (ZD1).
ALTIUM_REF_RE = re.compile(
    r"^(?:U|CN|PCIE|JSW|JM|JP|J|P|RN|RV|RT|R|C|LD|LP|LS|L|D|Q|Y|FB|NF|FL|GP"
    r"|TP|SW|DSW|SD|SCR|SNAP|SP|S|XT|X|F|VR|V|H|MECH|MH|MP|PM|KK|K|T|BT|B"
    r"|ZD)\d+[A-Z]?$"
)

# USB1 names a connector, but USB2 and USB3 are also interfaces: such a text
# is a designator at a symbol body only, and otherwise a note or a value.
ALTIUM_BODY_REF_RE = re.compile(r"^USB\d+[A-Z]?$")
# A designator with any prefix, where Altium marks the text as one.
ALTIUM_MARKED_REF_RE = re.compile(r"^[A-Za-z]+\d+[A-Z]?$")


def reference_re(flavor: str | None = None) -> "re.Pattern[str]":
    """The designator pattern of the authoring tool."""
    return ALTIUM_REF_RE if flavor == "altium" else REF_RE
# Annotation tokens that look like references but never are.
REFERENCE_STOP_WORDS = {"X5R", "X6S", "X7R", "X8R", "C0G", "NP0", "Y5V", "Z5U"}


def is_reference_text(
    text: dict, flavor: str | None = None, at_body: bool = False
) -> bool:
    """Whether a text span can name a component reference.

    ``at_body`` is for a text standing at a symbol body it may name.
    """
    value = text.get("text", "").strip()
    if (
        not (
            reference_re(flavor).match(value)
            or (
                at_body
                and flavor == "altium"
                and (
                    text.get("designator")
                    or ALTIUM_BODY_REF_RE.match(value)
                )
            )
        )
        or value.upper() in REFERENCE_STOP_WORDS
    ):
        return False
    if text.get("color") != "#000000" or text.get("pin_label"):
        return False
    if flavor == "altium" and not text.get("font", "").startswith("Times"):
        # Altium designators are Times New Roman; Courier hits are pin
        # names (BGA balls like H65) and Arial hits are annotations.
        return False
    return True


def pt2mm(pt: float) -> float:
    return round(pt * PT_TO_MM, 3)


def _pt_xy(p):
    """Get (x, y) from a fitz.Point or tuple."""
    return (p.x if hasattr(p, 'x') else p[0],
            p.y if hasattr(p, 'y') else p[1])


def _rect_xywh(rect):
    """Get (x0, y0, x1, y1) from a fitz.Rect or tuple."""
    if hasattr(rect, 'x0'):
        return rect.x0, rect.y0, rect.x1, rect.y1
    return rect[0], rect[1], rect[2], rect[3]


def _color_hex(color) -> str | None:
    """Convert an RGB float tuple to a #rrggbb hex string."""
    if color is None:
        return None
    r, g, b = color
    return f"#{int(r*255):02x}{int(g*255):02x}{int(b*255):02x}"


def _color_int_hex(color_int) -> str:
    """Convert a PyMuPDF integer color (0xRRGGBB) to #rrggbb."""
    return f"#{color_int:06x}"


def _bezier_points(p0, p1, p2, p3, n=16):
    """Interpolate a cubic Bezier curve into n+1 points (in PDF points)."""
    points = []
    for i in range(n + 1):
        t = i / n
        s = 1 - t
        x = s*s*s*p0[0] + 3*s*s*t*p1[0] + 3*s*t*t*p2[0] + t*t*t*p3[0]
        y = s*s*s*p0[1] + 3*s*s*t*p1[1] + 3*s*t*t*p2[1] + t*t*t*p3[1]
        points.append((x, y))
    return points


def _span_angle(s: dict) -> float:
    """Compute text angle in degrees from a span's writing direction."""
    dx, dy = s.get('dir', (1.0, 0.0))
    deg = round(math.degrees(math.atan2(-dy, dx)), 1)
    if deg < 0:
        deg += 360
    if deg == 0:
        deg = 0.0
    return deg


def _round_coord(v: float) -> float:
    return round(v, 3)


def _line_length(line: dict) -> float:
    return math.hypot(line["x2"] - line["x1"], line["y2"] - line["y1"])


def _line_points(line: dict):
    return ((line["x1"], line["y1"]), (line["x2"], line["y2"]))


def _point_dict(point) -> dict:
    return {"x": _round_coord(point[0]), "y": _round_coord(point[1])}


def _dist_point_to_rect_edge(x: float, y: float, bbox: dict) -> float:
    inside_x = bbox["x0"] - EDGE_TOL <= x <= bbox["x1"] + EDGE_TOL
    inside_y = bbox["y0"] - EDGE_TOL <= y <= bbox["y1"] + EDGE_TOL
    dists = []
    if inside_x:
        dists.extend([abs(y - bbox["y0"]), abs(y - bbox["y1"])])
    if inside_y:
        dists.extend([abs(x - bbox["x0"]), abs(x - bbox["x1"])])
    return min(dists) if dists else float("inf")


def _point_in_rect_margin(x: float, y: float, bbox: dict, margin: float) -> bool:
    return (
        bbox["x0"] - margin <= x <= bbox["x1"] + margin
        and bbox["y0"] - margin <= y <= bbox["y1"] + margin
    )


def _curve_bbox(curve: dict) -> dict:
    points = curve["points"]
    return {
        "x0": min(point[0] for point in points),
        "y0": min(point[1] for point in points),
        "x1": max(point[0] for point in points),
        "y1": max(point[1] for point in points),
    }


def _bbox_distance(first: dict, second: dict) -> float:
    dx = max(
        first["x0"] - second["x1"],
        second["x0"] - first["x1"],
        0.0,
    )
    dy = max(
        first["y0"] - second["y1"],
        second["y0"] - first["y1"],
        0.0,
    )
    return math.hypot(dx, dy)


def _point_to_bbox_distance(point, bbox: dict) -> float:
    dx = max(bbox["x0"] - point[0], point[0] - bbox["x1"], 0.0)
    dy = max(bbox["y0"] - point[1], point[1] - bbox["y1"], 0.0)
    return math.hypot(dx, dy)


def _bboxes_touch(first: dict, second: dict, tolerance: float) -> bool:
    return _bbox_distance(first, second) <= tolerance


def _inverted_pin_bubbles(bbox: dict, curves: list[dict]) -> list[dict]:
    """Return small white pin-colored curve groups touching a symbol body."""
    remaining = [
        (index, curve, _curve_bbox(curve))
        for index, curve in enumerate(curves)
        if (
            curve.get("color") == PIN_COLOR
            and curve.get("fill") == "#ffffff"
            and curve.get("points")
        )
    ]
    groups = []
    while remaining:
        index, curve, curve_bbox = remaining.pop()
        indexes = [index]
        group_bbox = curve_bbox
        changed = True
        while changed:
            changed = False
            for candidate in list(remaining):
                next_index, _next_curve, next_bbox = candidate
                if not _bboxes_touch(group_bbox, next_bbox, GEOM_TOL):
                    continue
                indexes.append(next_index)
                group_bbox = {
                    "x0": min(group_bbox["x0"], next_bbox["x0"]),
                    "y0": min(group_bbox["y0"], next_bbox["y0"]),
                    "x1": max(group_bbox["x1"], next_bbox["x1"]),
                    "y1": max(group_bbox["y1"], next_bbox["y1"]),
                }
                remaining.remove(candidate)
                changed = True
        width = group_bbox["x1"] - group_bbox["x0"]
        height = group_bbox["y1"] - group_bbox["y0"]
        if (
            len(indexes) >= 2
            and 0.25 <= width <= 1.5
            and 0.25 <= height <= 1.5
            and max(width, height) <= min(width, height) * 1.6
            and _bbox_distance(group_bbox, bbox) <= EDGE_TOL
        ):
            groups.append({
                "bbox": group_bbox,
                "curve_indexes": sorted(indexes),
            })
    return groups


def _body_edge_from_hot(hot, bbox: dict):
    candidates = []
    if hot[0] < bbox["x0"]:
        candidates.append((bbox["x0"] - hot[0], (bbox["x0"], hot[1])))
    if hot[0] > bbox["x1"]:
        candidates.append((hot[0] - bbox["x1"], (bbox["x1"], hot[1])))
    if hot[1] < bbox["y0"]:
        candidates.append((bbox["y0"] - hot[1], (hot[0], bbox["y0"])))
    if hot[1] > bbox["y1"]:
        candidates.append((hot[1] - bbox["y1"], (hot[0], bbox["y1"])))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def _merged_coverage(segments, start: float, end: float) -> float:
    """Return how much of [start, end] is covered by collinear segments."""
    if end < start:
        start, end = end, start
    clipped = []
    for s0, s1 in segments:
        a, b = sorted((s0, s1))
        a = max(a, start)
        b = min(b, end)
        if b + GEOM_TOL >= a:
            clipped.append((a, b))
    if not clipped:
        return 0.0
    clipped.sort()
    total = 0.0
    cur0, cur1 = clipped[0]
    for a, b in clipped[1:]:
        if a <= cur1 + GEOM_TOL:
            cur1 = max(cur1, b)
        else:
            total += cur1 - cur0
            cur0, cur1 = a, b
    total += cur1 - cur0
    return max(0.0, total)


def _has_edge(segments, start: float, end: float) -> bool:
    span = abs(end - start)
    if span < GEOM_TOL:
        return False
    return _merged_coverage(segments, start, end) >= span * 0.85


def _hv_segments(lines: list[dict], color: str) -> tuple[list[dict], list[dict]]:
    horizontals = []
    verticals = []
    for line in lines:
        if line.get("color") != color or _line_length(line) < GEOM_TOL:
            continue
        x1, y1 = line["x1"], line["y1"]
        x2, y2 = line["x2"], line["y2"]
        if abs(y1 - y2) <= GEOM_TOL and abs(x1 - x2) > GEOM_TOL:
            x0, x3 = sorted((x1, x2))
            horizontals.append({"y": _round_coord((y1 + y2) / 2),
                                "x0": x0, "x1": x3, "line": line})
        elif abs(x1 - x2) <= GEOM_TOL and abs(y1 - y2) > GEOM_TOL:
            y0, y3 = sorted((y1, y2))
            verticals.append({"x": _round_coord((x1 + x2) / 2),
                              "y0": y0, "y1": y3, "line": line})
    return horizontals, verticals


def _segments_at(values: list[dict], key: str, coord: float, akey: str, bkey: str):
    return [
        (seg[akey], seg[bkey])
        for seg in values
        if abs(seg[key] - coord) <= GEOM_TOL
    ]


def _rect_has_body_edges(bbox: dict, horizontals: list[dict], verticals: list[dict]) -> bool:
    top = _segments_at(horizontals, "y", bbox["y0"], "x0", "x1")
    bottom = _segments_at(horizontals, "y", bbox["y1"], "x0", "x1")
    left = _segments_at(verticals, "x", bbox["x0"], "y0", "y1")
    right = _segments_at(verticals, "x", bbox["x1"], "y0", "y1")
    return (
        _has_edge(top, bbox["x0"], bbox["x1"])
        and _has_edge(bottom, bbox["x0"], bbox["x1"])
        and _has_edge(left, bbox["y0"], bbox["y1"])
        and _has_edge(right, bbox["y0"], bbox["y1"])
    )


def _find_body_rectangles(lines: list[dict], rectangles: list[dict]) -> list[dict]:
    horizontals, verticals = _hv_segments(lines, BODY_COLOR)
    candidates = []

    for rect in rectangles:
        if rect.get("color") == BODY_COLOR:
            w = abs(rect["x1"] - rect["x0"])
            h = abs(rect["y1"] - rect["y0"])
            if w >= MIN_SYMBOL_W and h >= MIN_SYMBOL_H:
                candidates.append({
                    "x0": min(rect["x0"], rect["x1"]),
                    "y0": min(rect["y0"], rect["y1"]),
                    "x1": max(rect["x0"], rect["x1"]),
                    "y1": max(rect["y0"], rect["y1"]),
                })

    for bbox in _body_component_rectangles(lines):
        if _rect_has_body_edges(bbox, horizontals, verticals):
            candidates.append(bbox)

    return _dedupe_rectangles(candidates)


def _body_component_rectangles(lines: list[dict]) -> list[dict]:
    body_lines = [
        line for line in lines
        if line.get("color") == BODY_COLOR and _line_length(line) >= GEOM_TOL
    ]
    if not body_lines:
        return []

    parent = list(range(len(body_lines)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    endpoints = {}

    def point_key(x, y):
        return (round(x / GEOM_TOL), round(y / GEOM_TOL))

    for i, line in enumerate(body_lines):
        for x, y in _line_points(line):
            key = point_key(x, y)
            for other in endpoints.get(key, []):
                union(i, other)
            endpoints.setdefault(key, []).append(i)

    components = {}
    for i, line in enumerate(body_lines):
        root = find(i)
        components.setdefault(root, []).append(line)

    rects = []
    for comp in components.values():
        xs = []
        ys = []
        for line in comp:
            xs.extend([line["x1"], line["x2"]])
            ys.extend([line["y1"], line["y2"]])
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        if x1 - x0 >= MIN_SYMBOL_W and y1 - y0 >= MIN_SYMBOL_H:
            rects.append({
                "x0": _round_coord(x0),
                "y0": _round_coord(y0),
                "x1": _round_coord(x1),
                "y1": _round_coord(y1),
            })
    return rects


def _dedupe_rectangles(rects: list[dict]) -> list[dict]:
    rects = sorted(
        rects,
        key=lambda r: ((r["x1"] - r["x0"]) * (r["y1"] - r["y0"]), r["x0"], r["y0"]),
        reverse=True,
    )
    kept = []
    for rect in rects:
        area = (rect["x1"] - rect["x0"]) * (rect["y1"] - rect["y0"])
        duplicate = False
        for prev in kept:
            ix0 = max(rect["x0"], prev["x0"])
            iy0 = max(rect["y0"], prev["y0"])
            ix1 = min(rect["x1"], prev["x1"])
            iy1 = min(rect["y1"], prev["y1"])
            inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
            if inter >= area * 0.80:
                duplicate = True
                break
        if not duplicate:
            kept.append(rect)
    kept.sort(key=lambda r: (r["y0"], r["x0"]))
    return kept


def _text_center(text: dict) -> tuple[float, float]:
    return ((text["x"] + text["x1"]) / 2, (text["y"] + text["y1"]) / 2)


def _nearest_reference(
    bbox: dict, texts: list[dict], flavor: str | None = None
) -> dict | None:
    refs = [
        text
        for text in texts
        if is_reference_text(
            text,
            flavor,
            at_body=_point_in_rect_margin(*_text_center(text), bbox, 8.0),
        )
    ]
    if not refs:
        return None

    def score(text):
        cx, cy = _text_center(text)
        # Distance to nearest point on the top edge of the body
        nearest_x = max(bbox["x0"], min(cx, bbox["x1"]))
        dist = math.hypot(cx - nearest_x, cy - bbox["y0"])
        inside_or_near = _point_in_rect_margin(cx, cy, bbox, 8.0)
        if (
            flavor == "altium"
            and -GEOM_TOL <= text["y"] - bbox["y1"] <= 2.54
            and text["x1"] >= bbox["x0"]
            and text["x"] <= bbox["x1"]
        ):
            # Altium also prints designators directly below the body, out
            # of reach of a tall body's top edge.  No text away from the
            # body is preferred to one there.
            dist = min(dist, 25.0)
        penalty = 0.0 if inside_or_near else 25.0
        return (dist + penalty, dist)

    best = min(refs, key=score)
    if score(best)[0] > 45.0:
        return None
    return {
        "text": best["text"],
        "x": best["x"],
        "y": best["y"],
        "x1": best["x1"],
        "y1": best["y1"],
        "angle": best["angle"],
        **({"dnp": True} if best.get("dnp") else {}),
    }


def _pin_orientation(pin: dict) -> str:
    dx = pin["hot"]["x"] - pin["other"]["x"]
    dy = pin["hot"]["y"] - pin["other"]["y"]
    if abs(dx) >= abs(dy):
        return "left" if dx < 0 else "right"
    return "up" if dy < 0 else "down"


def _is_gray_pin_text(text: dict) -> bool:
    """Whether an Altium text may be a pin number of a not-fitted part.

    Such a part prints its designator and parameters in the same gray, so
    only a text in a font they are never printed in is told from them.
    """
    return text.get("color") in ALTIUM_DNP_DRAW_COLORS and not text.get(
        "font", ""
    ).startswith(("Times", "Consolas"))


def _pin_number_candidates(
    texts: list[dict], flavor: str | None = None
) -> list[dict]:
    candidates = []
    for text in texts:
        value = text.get("text", "").strip()
        if (
            not value
            or len(value) > PIN_NUMBER_MAX_LEN
            or (
                text.get("color") != PIN_NUMBER_COLOR
                and not (flavor == "altium" and _is_gray_pin_text(text))
            )
            or not any(ch.isdigit() for ch in value)
        ):
            continue
        if flavor == "altium" and "source_color" in text:
            # Recolored spans are designators, values, or DNP texts (a gray
            # "R27" would otherwise become a pin number); Altium pin
            # numbers are natively black.
            continue
        candidates.append(text)
    return candidates


def _text_distance_to_point(text: dict, x: float, y: float) -> float:
    cx, cy = _text_center(text)
    return math.hypot(cx - x, cy - y)


def _pin_number_score(pin: dict, text: dict) -> float | None:
    if text.get("color") in ALTIUM_DNP_DRAW_COLORS and not pin.get("gray"):
        # A gray number belongs to a not-fitted part, whose pins are gray.
        return None
    scores = [
        score
        for score in (
            _pin_number_beside_score(pin, text),
            _pin_number_inside_score(pin, text),
        )
        if score is not None
    ]
    return min(scores) if scores else None


def _pin_number_beside_score(pin: dict, text: dict) -> float | None:
    """A number printed beside the pin: above a horizontal pin, left of a
    vertical one, towards the body end."""
    hot = pin["hot"]
    other = pin["other"]
    side = pin["side"]
    tx0, ty0 = text["x"], text["y"]
    tx1, ty1 = text["x1"], text["y1"]
    cx, cy = _text_center(text)

    if side in ("left", "right"):
        x0, x1 = sorted((hot["x"], other["x"]))
        y = hot["y"]
        above = ty1 <= y + 0.5 and y - ty1 <= 4.0
        inside_or_near_segment = tx1 >= x0 - 0.5 and tx0 <= x1 + 2.5
        vertically_near = ty0 <= y + 2.0 and ty1 >= y - 2.0
        if above and inside_or_near_segment and vertically_near:
            target_x = other["x"]
            return abs(target_x - cx) + abs(y - cy)
    else:
        y0, y1 = sorted((hot["y"], other["y"]))
        x = hot["x"]
        left = tx1 <= x + 0.5 and x - tx1 <= 5.0
        between_or_near_segment = ty1 >= y0 - 0.5 and ty0 <= y1 + 2.5
        horizontally_near = tx0 <= x + 2.0 and tx1 >= x - 2.0
        if left and between_or_near_segment and horizontally_near:
            target_y = other["y"]
            return abs(x - cx) + abs(target_y - cy)
    return None


def _pin_number_inside_score(pin: dict, text: dict) -> float | None:
    """A number printed inside the body on the pin's own row, as some
    connector symbols do: a plain number centred on the pin's line, just
    inside the edge the pin meets."""
    if not text.get("text", "").strip().isdigit():
        return None
    hot = pin["hot"]
    other = pin["other"]
    cx, cy = _text_center(text)
    if pin["side"] in ("left", "right"):
        across = abs(cy - hot["y"])
        if other["x"] > hot["x"]:
            inward = text["x"] - other["x"]
        else:
            inward = other["x"] - text["x1"]
    else:
        across = abs(cx - hot["x"])
        if other["y"] > hot["y"]:
            inward = text["y"] - other["y"]
        else:
            inward = other["y"] - text["y1"]
    if across <= 0.5 and -0.5 <= inward <= 2.5:
        return abs(inward) + across
    return None


def _pin_number_for_pin(pin: dict, texts: list[dict], used: set[int]) -> tuple[int, dict] | None:
    candidates = []
    for i, text in enumerate(texts):
        if i in used:
            continue
        score = _pin_number_score(pin, text)
        if score is not None:
            candidates.append((score, i, text))
    if not candidates:
        return None
    _, i, text = min(candidates, key=lambda item: item[0])
    hot = pin["hot"]
    other = pin["other"]
    if min(
        _text_distance_to_point(text, hot["x"], hot["y"]),
        _text_distance_to_point(text, other["x"], other["y"]),
    ) > 7.0:
        return None
    return i, {
        "text": text["text"],
        "x": text["x"],
        "y": text["y"],
        "x1": text["x1"],
        "y1": text["y1"],
        "angle": text["angle"],
    }


def _pin_name_candidates(texts: list[dict]) -> list[dict]:
    return [
        text for text in texts
        if (
            text.get("text", "").strip()
            and text.get("color") == PIN_NAME_COLOR
        )
    ]


def _pin_name_score(pin: dict, bbox: dict, text: dict) -> float | None:
    hot = pin["hot"]
    side = pin["side"]
    tx0, ty0 = text["x"], text["y"]
    tx1, ty1 = text["x1"], text["y1"]
    cx, cy = _text_center(text)
    midx = (bbox["x0"] + bbox["x1"]) / 2
    midy = (bbox["y0"] + bbox["y1"]) / 2

    if side == "left":
        y = hot["y"]
        if ty0 - PIN_NAME_TOL <= y <= ty1 + PIN_NAME_TOL:
            if tx1 >= bbox["x0"] - PIN_NAME_TOL and tx0 <= midx + PIN_NAME_TOL:
                return abs(cy - y) + max(0.0, tx0 - bbox["x0"]) * 0.05
    elif side == "right":
        y = hot["y"]
        if ty0 - PIN_NAME_TOL <= y <= ty1 + PIN_NAME_TOL:
            if tx0 <= bbox["x1"] + PIN_NAME_TOL and tx1 >= midx - PIN_NAME_TOL:
                return abs(cy - y) + max(0.0, bbox["x1"] - tx1) * 0.05
    elif side == "up":
        x = hot["x"]
        if tx0 - PIN_NAME_TOL <= x <= tx1 + PIN_NAME_TOL:
            if ty1 >= bbox["y0"] - PIN_NAME_TOL and ty0 <= midy + PIN_NAME_TOL:
                return abs(cx - x) + max(0.0, ty0 - bbox["y0"]) * 0.05
    elif side == "down":
        x = hot["x"]
        if tx0 - PIN_NAME_TOL <= x <= tx1 + PIN_NAME_TOL:
            if ty0 <= bbox["y1"] + PIN_NAME_TOL and ty1 >= midy - PIN_NAME_TOL:
                return abs(cx - x) + max(0.0, bbox["y1"] - ty1) * 0.05
    return None


def _pin_name_for_pin(pin: dict, bbox: dict, texts: list[dict], used: set[int]) -> tuple[int, dict] | None:
    candidates = []
    for i, text in enumerate(texts):
        if i in used:
            continue
        score = _pin_name_score(pin, bbox, text)
        if score is not None:
            candidates.append((score, i, text))
    if not candidates:
        return None
    _, i, text = min(candidates, key=lambda item: item[0])
    return i, {
        "text": text["text"],
        "x": text["x"],
        "y": text["y"],
        "x1": text["x1"],
        "y1": text["y1"],
        "angle": text["angle"],
    }


def _pins_for_body(
    bbox: dict,
    lines: list[dict],
    texts: list[dict],
    reference_text: dict | None = None,
    curves: list[dict] | None = None,
    flavor: str | None = None,
) -> list[dict]:
    pins = []
    center = ((bbox["x0"] + bbox["x1"]) / 2, (bbox["y0"] + bbox["y1"]) / 2)
    seen = set()
    inverted_bubbles = _inverted_pin_bubbles(bbox, curves or [])
    used_bubbles = set()
    pin_number_texts = _pin_number_candidates(texts, flavor)
    pin_name_texts = _pin_name_candidates(texts)
    if reference_text:
        pin_number_texts = [
            text for text in pin_number_texts
            if not (
                text["text"] == reference_text["text"]
                and abs(text["x"] - reference_text["x"]) <= GEOM_TOL
                and abs(text["y"] - reference_text["y"]) <= GEOM_TOL
            )
        ]
    for line_index, line in enumerate(lines):
        if line.get("color") != PIN_COLOR:
            continue
        length = _line_length(line)
        if length < 0.4 or length > 12.0:
            continue
        p0, p1 = _line_points(line)
        d0 = _dist_point_to_rect_edge(p0[0], p0[1], bbox)
        d1 = _dist_point_to_rect_edge(p1[0], p1[1], bbox)
        inverted = None
        if min(d0, d1) > EDGE_TOL:
            for bubble_index, bubble in enumerate(inverted_bubbles):
                if bubble_index in used_bubbles:
                    continue
                bubble_bbox = bubble["bbox"]
                point_distances = [
                    _point_to_bbox_distance(p0, bubble_bbox),
                    _point_to_bbox_distance(p1, bubble_bbox),
                ]
                if min(point_distances) > GEOM_TOL:
                    continue
                stub_index = min(
                    range(2),
                    key=lambda index: point_distances[index],
                )
                hot = (p0, p1)[1 - stub_index]
                other = _body_edge_from_hot(hot, bbox)
                if (
                    other is None
                    or _point_to_bbox_distance(other, bubble_bbox)
                    > EDGE_TOL
                ):
                    continue
                inverted = (hot, other, bubble_index, bubble)
                break
            if inverted is None:
                continue
        if not (
            _point_in_rect_margin(p0[0], p0[1], bbox, 8.0)
            or _point_in_rect_margin(p1[0], p1[1], bbox, 8.0)
        ):
            continue

        if inverted:
            hot, other, bubble_index, bubble = inverted
            used_bubbles.add(bubble_index)
        else:
            c0 = math.hypot(p0[0] - center[0], p0[1] - center[1])
            c1 = math.hypot(p1[0] - center[0], p1[1] - center[1])
            other, hot = (p0, p1) if c0 <= c1 else (p1, p0)
        key = (round(hot[0], 2), round(hot[1], 2), round(other[0], 2), round(other[1], 2))
        if key in seen:
            continue
        seen.add(key)
        pin = {
            "hot": _point_dict(hot),
            "other": _point_dict(other),
            "length": _round_coord(
                math.hypot(hot[0] - other[0], hot[1] - other[1])
                if inverted
                else length
            ),
            "line_index": line_index,
        }
        if line.get("source_color") in ALTIUM_DNP_DRAW_COLORS:
            pin["gray"] = True
        if inverted:
            pin["graphic_style"] = "inverted"
            pin["curve_indexes"] = bubble["curve_indexes"]
        pin["side"] = _pin_orientation(pin)
        pins.append(pin)
    pins.sort(key=lambda p: (p["side"], p["hot"]["y"], p["hot"]["x"]))
    used_texts = set()
    for pin in pins:
        number = _pin_number_for_pin(pin, pin_number_texts, used_texts)
        if number:
            text_index, number_text = number
            used_texts.add(text_index)
            pin["number"] = number_text["text"]
            pin["number_text"] = number_text
    used_name_texts = set()
    for pin in pins:
        name = _pin_name_for_pin(pin, bbox, pin_name_texts, used_name_texts)
        if name:
            text_index, name_text = name
            used_name_texts.add(text_index)
            pin["name"] = name_text["text"]
            pin["name_text"] = name_text
    return pins


def _promote_numeric_pin_names(pins: list[dict]) -> bool:
    if not pins or any(pin.get("number") for pin in pins):
        return False
    if not all(pin.get("name") and pin["name"].isdigit() for pin in pins):
        return False
    for pin in pins:
        pin["number"] = pin.pop("name")
        if "name_text" in pin:
            pin["number_text"] = pin.pop("name_text")
    return True


def _decode_wires(lines: list[dict]) -> list[dict]:
    wires = []
    seen = set()
    for line in lines:
        if line.get("color") != WIRE_COLOR or _line_length(line) < GEOM_TOL:
            continue
        p0, p1 = _line_points(line)
        key = tuple(round(v, 2) for point in sorted((p0, p1)) for v in point)
        if key in seen:
            continue
        seen.add(key)
        wires.append({
            "start": _point_dict(p0),
            "end": _point_dict(p1),
            "length": _round_coord(_line_length(line)),
        })
    wires.sort(key=lambda w: (w["start"]["y"], w["start"]["x"], w["end"]["y"], w["end"]["x"]))
    return wires


def _points_close(a, b, tolerance=CHEVRON_POINT_TOL) -> bool:
    return math.hypot(a[0] - b[0], a[1] - b[1]) <= tolerance


def _chevrons(lines: list[dict]) -> list[dict]:
    """Find the one- or two-chevron glyph used by OrCAD off-page ports."""
    arms = []
    for index, line in enumerate(lines):
        dx = line["x2"] - line["x1"]
        dy = line["y2"] - line["y1"]
        length = math.hypot(dx, dy)
        if not (CHEVRON_MIN_ARM <= length <= CHEVRON_MAX_ARM):
            continue
        if abs(dx) <= GEOM_TOL or abs(dy) <= GEOM_TOL:
            continue
        if not (0.55 <= abs(dx / dy) <= 1.8):
            continue
        arms.append((index, line))

    found = []
    seen = set()
    for arm_index, (first_index, first) in enumerate(arms):
        first_points = _line_points(first)
        for second_index, second in arms[arm_index + 1:]:
            if first.get("color") != second.get("color"):
                continue
            second_points = _line_points(second)
            for fi, apex in enumerate(first_points):
                for si, other_apex in enumerate(second_points):
                    if not _points_close(apex, other_apex):
                        continue
                    q = first_points[1 - fi]
                    r = second_points[1 - si]
                    axis = None
                    if (
                        abs(q[0] - r[0]) <= CHEVRON_POINT_TOL
                        and abs(q[1] - r[1]) > 2 * GEOM_TOL
                        and abs(apex[1] - (q[1] + r[1]) / 2)
                            <= CHEVRON_POINT_TOL * 1.5
                    ):
                        axis = "horizontal"
                    elif (
                        abs(q[1] - r[1]) <= CHEVRON_POINT_TOL
                        and abs(q[0] - r[0]) > 2 * GEOM_TOL
                        and abs(apex[0] - (q[0] + r[0]) / 2)
                            <= CHEVRON_POINT_TOL * 1.5
                    ):
                        axis = "vertical"
                    if axis is None:
                        continue

                    base = ((q[0] + r[0]) / 2, (q[1] + r[1]) / 2)
                    key = (
                        axis,
                        round(apex[0] / CHEVRON_POINT_TOL),
                        round(apex[1] / CHEVRON_POINT_TOL),
                        round(base[0] / CHEVRON_POINT_TOL),
                        round(base[1] / CHEVRON_POINT_TOL),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    if axis == "horizontal":
                        direction = "right" if apex[0] > base[0] else "left"
                    else:
                        direction = "down" if apex[1] > base[1] else "up"
                    found.append({
                        "axis": axis,
                        "direction": direction,
                        "apex": apex,
                        "base": base,
                        "line_indexes": (first_index, second_index),
                    })
    return found


def _text_chevron_score(text: dict, chevron: dict) -> float | None:
    angle = int(round(text.get("angle", 0.0))) % 360
    axis = "horizontal" if angle in (0, 180) else "vertical"
    if chevron["axis"] != axis:
        return None

    apex = chevron["apex"]
    base = chevron["base"]
    size = max(float(text.get("size", 0.0)), 0.1)
    if axis == "horizontal":
        center = (text["y"] + text["y1"]) / 2
        cross_distance = abs((apex[1] + base[1]) / 2 - center)
        gap = max(
            text["x"] - max(apex[0], base[0]),
            min(apex[0], base[0]) - text["x1"],
            0.0,
        )
    else:
        center = (text["x"] + text["x1"]) / 2
        cross_distance = abs((apex[0] + base[0]) / 2 - center)
        gap = max(
            text["y"] - max(apex[1], base[1]),
            min(apex[1], base[1]) - text["y1"],
            0.0,
        )

    if cross_distance > max(0.45, size * 0.35):
        return None
    # Old Capture PDFs leave room for a separately rendered page reference
    # between the net text and port glyph. The newer PDFs place them together.
    if gap > max(1.0, size * 3.0):
        return None
    return gap + cross_distance


def _complete_chevron_line_indexes(
    selected: dict,
    chevrons: list[dict],
) -> list[int]:
    """Return every arm in one compact OrCAD port glyph."""
    indexes = set(selected["line_indexes"])
    frontier = [selected["base"]]
    seen = {tuple(selected["line_indexes"])}
    axis_index = 0 if selected["axis"] == "horizontal" else 1
    chevron_depth = abs(
        selected["apex"][axis_index] - selected["base"][axis_index]
    )
    join_tolerance = max(CHEVRON_POINT_TOL, chevron_depth * 0.5)
    while frontier:
        point = frontier.pop()
        for chevron in chevrons:
            key = tuple(chevron["line_indexes"])
            if (
                key in seen
                or chevron["axis"] != selected["axis"]
                or chevron["direction"] != selected["direction"]
                or not _points_close(
                    chevron["apex"],
                    point,
                    join_tolerance,
                )
            ):
                continue
            seen.add(key)
            indexes.update(chevron["line_indexes"])
            frontier.append(chevron["base"])

    # Bidirectional ports add an opposite-facing pair on the wire side.  It is
    # separated from the text-side chain by a small gap, but shares its axis
    # and centreline.  Grow the compact glyph interval without absorbing ports
    # on adjacent, closely stacked wires.
    cross_index = 1 - axis_index
    selected_cross = (
        selected["apex"][cross_index] + selected["base"][cross_index]
    ) / 2
    cross_tolerance = max(CHEVRON_POINT_TOL * 1.5, chevron_depth * 0.3)
    changed = True
    while changed:
        changed = False
        included = [
            chevron
            for chevron in chevrons
            if tuple(chevron["line_indexes"]) in seen
        ]
        interval_start = min(
            min(chevron["apex"][axis_index], chevron["base"][axis_index])
            for chevron in included
        )
        interval_end = max(
            max(chevron["apex"][axis_index], chevron["base"][axis_index])
            for chevron in included
        )
        for chevron in chevrons:
            key = tuple(chevron["line_indexes"])
            chevron_cross = (
                chevron["apex"][cross_index]
                + chevron["base"][cross_index]
            ) / 2
            chevron_start = min(
                chevron["apex"][axis_index],
                chevron["base"][axis_index],
            )
            chevron_end = max(
                chevron["apex"][axis_index],
                chevron["base"][axis_index],
            )
            interval_gap = max(
                interval_start - chevron_end,
                chevron_start - interval_end,
                0.0,
            )
            if (
                key in seen
                or chevron["axis"] != selected["axis"]
                or abs(chevron_cross - selected_cross) > cross_tolerance
                or interval_gap > chevron_depth
            ):
                continue
            seen.add(key)
            indexes.update(chevron["line_indexes"])
            changed = True
    return sorted(indexes)


def _page_reference_for_label(
    label_text: dict,
    direction: str,
    texts: list[dict],
) -> dict | None:
    """Find the red <page,...> annotation immediately beyond a port name."""
    size = max(float(label_text.get("size", 0.0)), 0.1)
    angle = int(round(label_text.get("angle", 0.0))) % 360
    horizontal = direction in ("left", "right")
    label_cross = (
        (label_text["y"] + label_text["y1"]) / 2
        if horizontal
        else (label_text["x"] + label_text["x1"]) / 2
    )
    candidates = []
    for text in texts:
        value = text.get("text", "").strip()
        if (
            text is label_text
            or text.get("color") != GLOBAL_LABEL_TEXT_COLOR
            or not GLOBAL_LABEL_PAGE_REFERENCE_RE.fullmatch(value)
            or int(round(text.get("angle", 0.0))) % 360 != angle
            or abs(float(text.get("size") or 0.0) - size) > size * 0.35
        ):
            continue
        text_cross = (
            (text["y"] + text["y1"]) / 2
            if horizontal
            else (text["x"] + text["x1"]) / 2
        )
        cross_distance = abs(text_cross - label_cross)
        if direction == "right":
            gap = text["x"] - label_text["x1"]
        elif direction == "left":
            gap = label_text["x"] - text["x1"]
        elif direction == "down":
            gap = text["y"] - label_text["y1"]
        else:
            gap = label_text["y"] - text["y1"]
        if (
            -GEOM_TOL <= gap <= max(1.5, size * 3.0)
            and cross_distance <= max(0.45, size * 0.35)
        ):
            candidates.append((max(gap, 0.0) + cross_distance, text))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def decode_global_labels(page_data: dict) -> list[dict]:
    """Decode OrCAD off-page ports from red text plus chevron geometry.

    Red text alone is insufficient: it is also used for page references,
    warnings, and, in newer Capture PDFs, some ordinary annotations. Off-page
    ports are distinguished by their adjacent 45-degree chevron glyph.
    """
    chevrons = _chevrons(page_data["lines"])
    labels = []
    seen = set()
    for text in page_data["texts"]:
        name = text.get("text", "").strip()
        if not name or text.get("color") != GLOBAL_LABEL_TEXT_COLOR:
            continue
        if GLOBAL_LABEL_PAGE_REFERENCE_RE.fullmatch(name):
            continue
        angle = int(round(text.get("angle", 0.0))) % 360
        if angle not in (0, 90, 180, 270):
            continue
        candidates = []
        for chevron in chevrons:
            score = _text_chevron_score(text, chevron)
            if score is not None:
                candidates.append((score, chevron))
        if not candidates:
            continue
        _, chevron = min(candidates, key=lambda item: item[0])
        key = (
            name,
            round(text["x"] / GEOM_TOL),
            round(text["y"] / GEOM_TOL),
            angle,
        )
        if key in seen:
            continue
        seen.add(key)
        line_indexes = _complete_chevron_line_indexes(
            chevron,
            chevrons,
        )
        glyph_points = [
            point
            for line_index in line_indexes
            for point in _line_points(page_data["lines"][line_index])
        ]
        if chevron["axis"] == "horizontal":
            hot_x = (
                min(point[0] for point in glyph_points)
                if chevron["direction"] == "right"
                else max(point[0] for point in glyph_points)
            )
            hotpoint = (hot_x, chevron["apex"][1])
        else:
            hot_y = (
                min(point[1] for point in glyph_points)
                if chevron["direction"] == "down"
                else max(point[1] for point in glyph_points)
            )
            hotpoint = (chevron["apex"][0], hot_y)
        page_reference = _page_reference_for_label(
            text,
            chevron["direction"],
            page_data["texts"],
        )
        labels.append({
            "name": name,
            "direction": chevron["direction"],
            "angle": angle,
            "apex": _point_dict(chevron["apex"]),
            "base": _point_dict(chevron["base"]),
            "hotpoint": _point_dict(hotpoint),
            "line_indexes": line_indexes,
            "page_references": (
                [{
                    "text": page_reference["text"],
                    "x": page_reference["x"],
                    "y": page_reference["y"],
                    "x1": page_reference["x1"],
                    "y1": page_reference["y1"],
                    "size": page_reference.get("size"),
                    "angle": page_reference.get("angle"),
                    "color": page_reference.get("color"),
                }]
                if page_reference else []
            ),
            "text": {
                "x": text["x"], "y": text["y"],
                "x1": text["x1"], "y1": text["y1"],
                "size": text.get("size"), "angle": text.get("angle"),
                "color": text.get("color"),
            },
        })
    labels.sort(key=lambda label: (
        label["text"]["y"], label["text"]["x"], label["name"],
    ))
    return labels


WORKSHEET_LABEL_ALIASES = {
    "title": {"title"},
    "size": {"size"},
    "document_number": {
        "document number", "document no", "doc no", "code-nr.", "km-nr.",
    },
    "revision": {"rev", "revision", "issue", "swv"},
    "date": {"date"},
    "sheet": {"sheet", "page"},
    "page_name": {"page name"},
    "of": {"of", "o f"},
}


def _worksheet_frame(page_data: dict) -> dict | None:
    """Find Capture's inset drawing frame without relying on a paper size."""
    width = page_data["width"]
    height = page_data["height"]
    horizontals = []
    verticals = []
    for index, line in enumerate(page_data["lines"]):
        if line.get("color") != "#000000":
            continue
        x0, x1 = sorted((line["x1"], line["x2"]))
        y0, y1 = sorted((line["y1"], line["y2"]))
        if y1 - y0 <= GEOM_TOL and x1 - x0 >= width * 0.80:
            horizontals.append((index, x0, x1, (y0 + y1) / 2))
        if x1 - x0 <= GEOM_TOL and y1 - y0 >= height * 0.80:
            verticals.append((index, (x0 + x1) / 2, y0, y1))

    tolerance = max(0.45, GEOM_TOL * 2)
    candidates = []
    for top in horizontals:
        if not 0.3 <= top[3] <= height * 0.10:
            continue
        for bottom in horizontals:
            if (
                # "Fit to page" exports can leave a sizeable unused bottom
                # margin while the frame itself still spans most of the page.
                bottom[3] <= height * 0.78
                or abs(top[1] - bottom[1]) > tolerance
                or abs(top[2] - bottom[2]) > tolerance
            ):
                continue
            for left in verticals:
                if (
                    abs(left[1] - top[1]) > tolerance
                    or abs(left[2] - top[3]) > tolerance
                    or abs(left[3] - bottom[3]) > tolerance
                ):
                    continue
                for right in verticals:
                    if (
                        abs(right[1] - top[2]) > tolerance
                        or abs(right[2] - top[3]) > tolerance
                        or abs(right[3] - bottom[3]) > tolerance
                    ):
                        continue
                    candidates.append({
                        "x0": top[1],
                        "y0": top[3],
                        "x1": top[2],
                        "y1": bottom[3],
                        "line_indexes": [
                            top[0], right[0], bottom[0], left[0],
                        ],
                    })
    if not candidates:
        return None
    # Some exporters draw both an outer trim border and the actual coordinate
    # frame.  The most inset qualifying rectangle is the worksheet frame.
    return min(
        candidates,
        key=lambda box: (
            (box["x1"] - box["x0"]) * (box["y1"] - box["y0"]),
            -box["x0"] - box["y0"],
        ),
    )


def _worksheet_label_name(value: str) -> str | None:
    normalized = re.sub(r"\s+", " ", value.strip().lower().rstrip(":"))
    for name, aliases in WORKSHEET_LABEL_ALIASES.items():
        if normalized in aliases:
            return name
    return None


def _worksheet_text_values(cell: dict, texts: list[dict]) -> list[str]:
    values = []
    seen = set()
    tolerance = max(0.35, GEOM_TOL * 2)
    for text in sorted(texts, key=lambda item: (item["x"], item["y"])):
        center = (
            (text["x"] + text["x1"]) / 2,
            (text["y"] + text["y1"]) / 2,
        )
        if not (
            cell["x0"] - tolerance <= center[0] <= cell["x1"] + tolerance
            and cell["y0"] - tolerance <= center[1] <= cell["y1"] + tolerance
        ):
            continue
        value = text.get("text", "").strip()
        key = (
            value,
            round(text["x"] / GEOM_TOL),
            round(text["y"] / GEOM_TOL),
        )
        if (
            not value
            or _worksheet_label_name(value) is not None
            or key in seen
        ):
            continue
        seen.add(key)
        values.append(value)
    return values


def _boxes_touch(first: dict, second: dict, tolerance: float) -> bool:
    return not (
        first["x1"] < second["x0"] - tolerance
        or second["x1"] < first["x0"] - tolerance
        or first["y1"] < second["y0"] - tolerance
        or second["y1"] < first["y0"] - tolerance
    )


def _primitive_bbox(primitive: dict) -> dict:
    if "points" in primitive:
        points = primitive["points"]
        return {
            "x0": min(point[0] for point in points),
            "y0": min(point[1] for point in points),
            "x1": max(point[0] for point in points),
            "y1": max(point[1] for point in points),
        }
    if "x2" in primitive:
        return {
            "x0": min(primitive["x1"], primitive["x2"]),
            "y0": min(primitive["y1"], primitive["y2"]),
            "x1": max(primitive["x1"], primitive["x2"]),
            "y1": max(primitive["y1"], primitive["y2"]),
        }
    if "x" in primitive:
        return {
            "x0": min(primitive["x"], primitive["x1"]),
            "y0": min(primitive["y"], primitive["y1"]),
            "x1": max(primitive["x"], primitive["x1"]),
            "y1": max(primitive["y"], primitive["y1"]),
        }
    return {
        "x0": min(primitive["x0"], primitive.get("x1", primitive["x0"])),
        "y0": min(primitive["y0"], primitive.get("y1", primitive["y0"])),
        "x1": max(primitive["x0"], primitive.get("x1", primitive["x0"])),
        "y1": max(primitive["y0"], primitive.get("y1", primitive["y0"])),
    }


def _worksheet_title_block(
    page_data: dict,
    frame: dict,
    anchors: list[tuple[str, dict]],
) -> tuple[dict | None, list[dict]]:
    """Find a variable-layout corner block from its cells or ruled lines."""
    frame_width = frame["x1"] - frame["x0"]
    frame_height = frame["y1"] - frame["y0"]
    tolerance = max(0.5, GEOM_TOL * 3)

    cells = []
    seen_cells = set()
    for rectangle in page_data["rectangles"]:
        if (
            rectangle.get("color") != "#000000"
            or rectangle["x0"] < frame["x0"] + frame_width * 0.35
            or rectangle["y0"] < frame["y0"] + frame_height * 0.60
            or rectangle["x1"] > frame["x1"] + tolerance
            or rectangle["y1"] > frame["y1"] + tolerance
        ):
            continue
        key = tuple(
            round(rectangle[name] / GEOM_TOL)
            for name in ("x0", "y0", "x1", "y1")
        )
        if key not in seen_cells:
            seen_cells.add(key)
            cells.append(rectangle)

    components = []
    for cell in cells:
        touching = [
            index
            for index, component in enumerate(components)
            if any(_boxes_touch(cell, other, tolerance) for other in component)
        ]
        if not touching:
            components.append([cell])
            continue
        merged = [cell]
        for index in reversed(touching):
            merged.extend(components.pop(index))
        components.append(merged)

    def anchor_count(component):
        return sum(
            any(
                cell["x0"] - tolerance <= (text["x"] + text["x1"]) / 2
                <= cell["x1"] + tolerance
                and cell["y0"] - tolerance <= (text["y"] + text["y1"]) / 2
                <= cell["y1"] + tolerance
                for cell in component
            )
            for _name, text in anchors
        )

    if components:
        best = max(
            components,
            key=lambda component: (anchor_count(component), len(component)),
        )
        if anchor_count(best) >= 2:
            return ({
                "x0": min(cell["x0"] for cell in best),
                "y0": min(cell["y0"] for cell in best),
                "x1": max(cell["x1"] for cell in best),
                "y1": max(cell["y1"] for cell in best),
            }, best)

    if len(anchors) < 2:
        return None, []

    anchor_left = min(text["x"] for _name, text in anchors)
    probe_left = anchor_left - frame_width * 0.02
    probe_top = frame["y0"] + frame_height * 0.65
    minimum_length = max(1.0, min(frame_width, frame_height) * 0.015)
    structural_lines = []
    for line in page_data["lines"]:
        bbox = _primitive_bbox(line)
        if (
            line.get("color") == "#000000"
            and _line_length(line) >= minimum_length
            and bbox["x0"] >= probe_left
            and bbox["y0"] >= probe_top
            and bbox["x1"] <= frame["x1"] + tolerance
            and bbox["y1"] <= frame["y1"] + tolerance
        ):
            structural_lines.append(bbox)
    if structural_lines:
        return ({
            "x0": min(box["x0"] for box in structural_lines),
            "y0": min(box["y0"] for box in structural_lines),
            "x1": max(box["x1"] for box in structural_lines),
            "y1": max(box["y1"] for box in structural_lines),
        }, [])

    return ({
        "x0": max(frame["x0"], probe_left),
        "y0": max(
            frame["y0"],
            min(text["y"] for _name, text in anchors) - frame_height * 0.08,
        ),
        "x1": frame["x1"],
        "y1": frame["y1"],
    }, [])


def _is_worksheet_primitive(
    primitive: dict,
    frame: dict,
    title_block: dict | None,
) -> bool:
    bbox = _primitive_bbox(primitive)
    # Text bounding boxes commonly overhang the ruled cell/frame by almost a
    # millimetre even though their baselines are inside it.
    tolerance = max(2.0, GEOM_TOL * 10)
    in_border_band = (
        bbox["x1"] <= frame["x0"] + tolerance
        or bbox["x0"] >= frame["x1"] - tolerance
        or bbox["y1"] <= frame["y0"] + tolerance
        or bbox["y0"] >= frame["y1"] - tolerance
    )
    center = (
        (bbox["x0"] + bbox["x1"]) / 2,
        (bbox["y0"] + bbox["y1"]) / 2,
    )
    in_title_block = (
        title_block is not None
        and title_block["x0"] - tolerance <= center[0]
        <= title_block["x1"] + tolerance
        and title_block["y0"] - tolerance <= center[1]
        <= title_block["y1"] + tolerance
    )
    return in_border_band or in_title_block


def _unique_worksheet_texts(texts: list[dict]) -> list[dict]:
    unique = []
    seen = set()
    for text in texts:
        key = (
            text.get("text", "").strip(),
            round(text["x"] / GEOM_TOL),
            round(text["y"] / GEOM_TOL),
            int(round(text.get("angle", 0.0))) % 360,
        )
        if key not in seen:
            seen.add(key)
            unique.append(text)
    return unique


def _worksheet_fields(
    texts: list[dict],
    anchors: list[tuple[str, dict]],
    title_block: dict | None,
    cells: list[dict],
) -> dict:
    if title_block is None:
        return {}
    tolerance = max(0.5, GEOM_TOL * 3)
    block_texts = [
        text for text in texts
        if _is_worksheet_primitive(
            text,
            {
                "x0": -1e9, "y0": -1e9,
                "x1": 1e9, "y1": 1e9,
            },
            title_block,
        )
    ]
    anchors_by_name = {}
    for name, text in anchors:
        anchors_by_name.setdefault(name, []).append(text)

    def center(text):
        return (
            (text["x"] + text["x1"]) / 2,
            (text["y"] + text["y1"]) / 2,
        )

    def containing_cells(anchor):
        point = center(anchor)
        return sorted(
            (
                cell for cell in cells
                if (
                    cell["x0"] - tolerance <= point[0] <= cell["x1"] + tolerance
                    and cell["y0"] - tolerance <= point[1]
                    <= cell["y1"] + tolerance
                )
            ),
            key=lambda cell: (
                (cell["x1"] - cell["x0"]) * (cell["y1"] - cell["y0"])
            ),
        )

    def nearby_values(name, validator=None):
        candidates = []
        for anchor in anchors_by_name.get(name, []):
            for cell in containing_cells(anchor):
                values = _worksheet_text_values(cell, block_texts)
                if validator:
                    values = [value for value in values if validator(value)]
                if values:
                    return values
            anchor_center = center(anchor)
            size = max(float(anchor.get("size") or 0), 1.0)
            for text in block_texts:
                value = text.get("text", "").strip()
                if (
                    not value
                    or _worksheet_label_name(value) is not None
                    or (validator and not validator(value))
                ):
                    continue
                text_center = center(text)
                dx = text["x"] - anchor["x"]
                dy = text_center[1] - anchor_center[1]
                if (
                    dx >= -tolerance
                    and -size <= dy <= max(size * 4, (
                        title_block["y1"] - title_block["y0"]
                    ) * 0.24)
                ):
                    candidates.append((
                        abs(dy) * 3 + max(dx, 0),
                        value,
                    ))
        return [min(candidates)[1]] if candidates else []

    fields = {}
    title_values = nearby_values("title")
    if title_values:
        fields["title"] = max(title_values, key=len)
    size_values = nearby_values(
        "size",
        lambda value: re.fullmatch(
            r"(?:A[0-5]|[A-E])",
            value.upper(),
        ) is not None,
    )
    if size_values:
        fields["size"] = size_values[0].upper()
    document_values = nearby_values("document_number")
    if document_values:
        fields["document_number"] = max(document_values, key=len)
    revision_values = nearby_values("revision")
    if revision_values:
        fields["revision"] = min(revision_values, key=len)
    date_values = nearby_values("date")
    if date_values:
        fields["date"] = max(date_values, key=len)
    page_name_values = nearby_values("page_name")
    if page_name_values:
        fields["page_name"] = max(page_name_values, key=len)

    title_anchors = anchors_by_name.get("title", [])
    if title_anchors:
        title_y = min(center(anchor)[1] for anchor in title_anchors)
        company_candidates = [
            text.get("text", "").strip()
            for text in block_texts
            if (
                text.get("text", "").strip()
                and _worksheet_label_name(text.get("text", "")) is None
                and center(text)[1] < title_y - tolerance
                and not re.fullmatch(
                    r"[A-Z0-9]",
                    text.get("text", "").strip(),
                )
            )
        ]
        if company_candidates:
            fields["company"] = max(company_candidates, key=len)

    page_pattern = re.compile(
        r"(?:page|sheet)\s*:?\s*(\d+)\s*"
        r"(?:of|o\s*f)\s*(\d+)",
        re.IGNORECASE,
    )
    page_text = None
    for text in block_texts:
        match = page_pattern.fullmatch(text.get("text", "").strip())
        if match:
            fields["sheet"], fields["sheet_count"] = match.groups()
            page_text = text
            break

    if "sheet" not in fields:
        for anchor in anchors_by_name.get("sheet", []):
            anchor_center = center(anchor)
            size = max(float(anchor.get("size") or 0), 1.0)
            numbers = sorted(
                (
                    (center(text)[0], text.get("text", "").strip())
                    for text in block_texts
                    if (
                        re.fullmatch(r"\d+", text.get("text", "").strip())
                        and center(text)[0] >= anchor_center[0] - tolerance
                        and abs(center(text)[1] - anchor_center[1])
                        <= size * 1.5
                    )
                ),
            )
            if numbers:
                fields["sheet"] = numbers[0][1]
            if len(numbers) >= 2:
                fields["sheet_count"] = numbers[-1][1]
            if numbers:
                break

    # Some older line-only blocks put an unlabeled revision immediately after
    # a combined "PAGE n OF m" span.
    if "revision" not in fields and page_text is not None:
        page_center = center(page_text)
        trailing = [
            text.get("text", "").strip()
            for text in block_texts
            if (
                text["x"] >= page_text["x1"] - tolerance
                and abs(center(text)[1] - page_center[1])
                <= max(float(page_text.get("size") or 0), 1.0)
                and re.fullmatch(
                    r"[A-Za-z]?\d+(?:\.\d+)*",
                    text.get("text", "").strip(),
                )
            )
        ]
        if trailing:
            fields["revision"] = min(trailing, key=len)
    return fields


def decode_worksheet(page_data: dict) -> dict | None:
    """Decode and identify an OrCAD worksheet for native KiCad replacement."""
    frame = _worksheet_frame(page_data)
    if frame is None:
        return None

    frame_width = frame["x1"] - frame["x0"]
    frame_height = frame["y1"] - frame["y0"]
    unique_texts = _unique_worksheet_texts(page_data["texts"])
    anchors = [
        (name, text)
        for text in unique_texts
        if (
            text["x"] >= frame["x0"] + frame_width * 0.35
            and text["y"] >= frame["y0"] + frame_height * 0.60
            and (name := _worksheet_label_name(text.get("text", "")))
            is not None
        )
    ]
    title_block, cells = _worksheet_title_block(
        page_data,
        frame,
        anchors,
    )
    fields = _worksheet_fields(
        unique_texts,
        anchors,
        title_block,
        cells,
    )

    line_indexes = {
        index
        for index, line in enumerate(page_data["lines"])
        if _is_worksheet_primitive(line, frame, title_block)
    }
    line_indexes.update(frame["line_indexes"])
    rectangle_indexes = {
        index
        for index, rectangle in enumerate(page_data["rectangles"])
        if (
            _is_worksheet_primitive(rectangle, frame, title_block)
            or (
                rectangle.get("fill") == "#ffffff"
                and rectangle["x0"] <= frame["x0"]
                and rectangle["y0"] <= frame["y0"]
                and rectangle["x1"] >= frame["x1"]
                and rectangle["y1"] >= frame["y1"]
            )
        )
    }
    curve_indexes = {
        index
        for index, curve in enumerate(page_data["curves"])
        if _is_worksheet_primitive(curve, frame, title_block)
    }
    text_indexes = {
        index
        for index, text in enumerate(page_data["texts"])
        if _is_worksheet_primitive(text, frame, title_block)
    }

    return {
        "frame": {
            name: _round_coord(frame[name])
            for name in ("x0", "y0", "x1", "y1")
        },
        "title_block": (
            {
                name: _round_coord(title_block[name])
                for name in ("x0", "y0", "x1", "y1")
            }
            if title_block is not None else None
        ),
        "fields": fields,
        "line_indexes": sorted(line_indexes),
        "rectangle_indexes": sorted(rectangle_indexes),
        "curve_indexes": sorted(curve_indexes),
        "text_indexes": sorted(text_indexes),
    }


def _is_orcad_stroke(color: str | None) -> bool:
    """Whether a stroke color is OrCAD's alone, re-encoders allowed for."""
    return color is not None and any(
        all(
            abs(a - b) <= ALTIUM_PALETTE_TOL
            for a, b in zip(_hex_rgb(color), _hex_rgb(orcad))
        )
        for orcad in (WIRE_COLOR, BODY_COLOR, PIN_COLOR)
    )


def detect_flavor(metadata: dict | None, page_drawings=()) -> str:
    """Classify the authoring EDA tool of a PDF document.

    The metadata decide where they name one of the tools.  Where they do not
    (stripped, or written by a printer driver or a converter) the drawings
    do: ``page_drawings`` yields every page's ``get_drawings()`` result and
    is read only then.  Altium's are told by three colors on one page, the
    wires', the body outlines' and the body fill; a wire, body or pin stroke
    in OrCAD's colors on any page rules Altium out.  OrCAD's bus blue and
    junction red are Altium colors too (symbol art, no-ERC crosses) and tell
    nothing.
    """
    blob = " ".join(
        str((metadata or {}).get(key) or "")
        for key in ("creator", "producer")
    ).lower()
    if "altium" in blob:
        return "altium"
    if "orcad" in blob or "capture" in blob:
        return "orcad"
    flavor = "orcad"
    for drawings in page_drawings:
        strokes = {_color_hex(path.get("color")) for path in drawings}
        fills = {_color_hex(path.get("fill")) for path in drawings}
        if any(map(_is_orcad_stroke, strokes)):
            return "orcad"
        if (
            {ALTIUM_WIRE_COLOR, ALTIUM_ACCENT_COLOR}
            <= set(map(_snap_altium_color, strokes))
            and ALTIUM_BODY_FILL in map(_snap_altium_color, fills)
        ):
            flavor = "altium"
    return flavor


def _remember_color(obj: dict, key: str = "color") -> None:
    if "source_" + key not in obj:
        obj["source_" + key] = obj.get(key)


def _is_solid(line: dict) -> bool:
    return not line.get("dashed")


def _is_axis_aligned(line: dict) -> bool:
    return (
        abs(line["y2"] - line["y1"]) <= 0.08
        or abs(line["x2"] - line["x1"]) <= 0.08
    )


def _altium_titleblock_bbox(page_data: dict) -> dict:
    """The bottom-right sheet-template region holding title/date/page texts.

    A rescaled sheet's own paper, around its border, need not be the page it
    was printed on.
    """
    left = top = 0.0
    width = page_data.get("width") or 0.0
    height = page_data.get("height") or 0.0
    border = page_data.get("sheet_border")
    if border:
        width, height = PAPER_SIZES[altium_sheet_paper(border)]
        left = (border["x0"] + border["x1"] - width) / 2
        top = (border["y0"] + border["y1"] - height) / 2
    return {
        "x0": left + width * 0.60,
        "y0": top + height * 0.84,
        "x1": left + width,
        "y1": top + height,
    }


def _altium_body_boxes(page_data: dict) -> list[dict]:
    """Component body bounding boxes from the pale-yellow Altium body fill."""
    lines = page_data["lines"]
    fill_records = [
        (index, line)
        for index, line in enumerate(lines)
        if line.get("fill") == ALTIUM_BODY_FILL and not line.get("color")
    ]
    parent = list(range(len(fill_records)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    endpoints = {}
    for record_index, (_index, line) in enumerate(fill_records):
        for x, y in _line_points(line):
            key = (round(x / GEOM_TOL), round(y / GEOM_TOL))
            for other in endpoints.get(key, []):
                union(record_index, other)
            endpoints.setdefault(key, []).append(record_index)

    grouped = {}
    for record_index, record in enumerate(fill_records):
        grouped.setdefault(find(record_index), []).append(record)

    boxes = []
    for group in grouped.values():
        xs = [x for _index, line in group for x in (line["x1"], line["x2"])]
        ys = [y for _index, line in group for y in (line["y1"], line["y2"])]
        box = {
            "x0": min(xs), "y0": min(ys),
            "x1": max(xs), "y1": max(ys),
            "line_indexes": [index for index, _line in group],
        }
        if (
            box["x1"] - box["x0"] >= MIN_SYMBOL_W
            and box["y1"] - box["y0"] >= MIN_SYMBOL_H
        ):
            boxes.append(box)

    for rectangle in page_data.get("rectangles", []):
        if rectangle.get("fill") == ALTIUM_BODY_FILL:
            box = {
                "x0": min(rectangle["x0"], rectangle["x1"]),
                "y0": min(rectangle["y0"], rectangle["y1"]),
                "x1": max(rectangle["x0"], rectangle["x1"]),
                "y1": max(rectangle["y0"], rectangle["y1"]),
                "line_indexes": [],
            }
            if (
                box["x1"] - box["x0"] >= MIN_SYMBOL_W
                and box["y1"] - box["y0"] >= MIN_SYMBOL_H
            ):
                boxes.append(box)
    return boxes


def _rect_matches_box(rectangle: dict, box: dict, tolerance: float) -> bool:
    return (
        abs(min(rectangle["x0"], rectangle["x1"]) - box["x0"]) <= tolerance
        and abs(min(rectangle["y0"], rectangle["y1"]) - box["y0"]) <= tolerance
        and abs(max(rectangle["x0"], rectangle["x1"]) - box["x1"]) <= tolerance
        and abs(max(rectangle["y0"], rectangle["y1"]) - box["y1"]) <= tolerance
    )


ALTIUM_SNAP_MM = 0.05
# Coordinates this close are one point in the source: a pin end and its wire
# can straddle a grid midpoint (10.023 vs 10.028) and round apart.
ALTIUM_MERGE_MM = 0.02


def _snap_axis(
    values, step: float = ALTIUM_SNAP_MM, phase: float = 0.0
) -> dict[float, float]:
    """Grid-snap values, sending each run of near-equal values to one point."""
    mapping = {}
    cluster = []

    def flush():
        steps = round((sum(cluster) / len(cluster) - phase) / step)
        snapped = round(phase + steps * step, 3)
        for value in cluster:
            mapping[value] = snapped

    for value in sorted(set(values)):
        if cluster and value - cluster[-1] > ALTIUM_MERGE_MM:
            flush()
            cluster = []
        cluster.append(value)
    if cluster:
        flush()
    return mapping


def _hex_rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


_ALTIUM_PALETTE_RGB = [(color, _hex_rgb(color)) for color in ALTIUM_PALETTE]


def _snap_altium_color(color: str | None) -> str | None:
    """The nearest Altium palette color within ALTIUM_PALETTE_TOL, else as is."""
    if not color:
        return color
    rgb = _hex_rgb(color)
    best = None
    for candidate, candidate_rgb in _ALTIUM_PALETTE_RGB:
        distance = max(abs(a - b) for a, b in zip(rgb, candidate_rgb))
        if distance <= ALTIUM_PALETTE_TOL and (
            best is None or distance < best[0]
        ):
            best = (distance, candidate)
    return best[1] if best else color


def _point_segment_distance(point, start, end) -> float:
    (px, py), (x1, y1), (x2, y2) = point, start, end
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _gray_line_free_ends(
    lines: list[dict], curves: list[dict]
) -> dict[int, int]:
    """How many endpoints of each gray stroke touch no other gray stroke.

    Curves of the same part count as strokes too.
    """
    gray = [
        (index, line)
        for index, line in enumerate(lines)
        if (
            line.get("color") in ALTIUM_DNP_DRAW_COLORS
            and _is_solid(line)
            and 0.15 <= float(line.get("width") or 0.0) <= 0.4
        )
    ]
    if not gray:
        return {}
    segments = []
    for index, line in gray:
        start, end = _line_points(line)
        segments.append((index, start, end))
    for curve in curves:
        if curve.get("color") not in ALTIUM_DNP_DRAW_COLORS:
            continue
        points = [tuple(point) for point in curve.get("points", [])]
        for start, end in zip(points, points[1:]):
            segments.append((None, start, end))
    touch = GEOM_TOL
    result = {}
    for index, line in gray:
        free = 0
        for point in _line_points(line):
            held = any(
                other_index != index
                and _point_segment_distance(point, start, end) <= touch
                for other_index, start, end in segments
            )
            if not held:
                free += 1
        result[index] = free
    return result


def _gray_pins_that_meet(
    strokes: dict[int, tuple],
    curves: list[dict],
    outlines: list[dict],
    stubs: set[int],
    pin_sized: set[int],
) -> set[int]:
    """The gray strokes held at both ends that are pins, not body edges.

    Not-fitted parts can meet pin to pin.  Strokes as long as pins then end
    in one place, where nothing else is, and no stroke ends on them in
    between.  Each stands on its part, where no other pin is.  But for such
    places the parts are not connected, and as a symbol is printed in one
    go, one part is printed after the other.

    Altium draws a pin from the body outwards, so the places all strokes
    were drawn towards come first.  Any other may lie within a symbol, where
    a lead joins a pin or two edges join, and is taken only if each part has
    another pin, a plate, an arc or a rectangle.

    ``strokes`` are the ends of the gray strokes by line index, ``stubs``
    those known to be pins, and ``pin_sized`` those that could be.
    """
    pieces = {index: [points] for index, points in strokes.items()}
    for number, curve in enumerate(curves):
        points = [tuple(point) for point in curve.get("points", [])]
        if curve.get("color") in ALTIUM_DNP_DRAW_COLORS and len(points) > 1:
            pieces["curve", number] = list(zip(points, points[1:]))
    for number, outline in enumerate(outlines):
        corners = [
            (outline[x], outline[y])
            for x, y in (("x0", "y0"), ("x1", "y0"), ("x1", "y1"),
                         ("x0", "y1"), ("x0", "y0"))
        ]
        pieces["outline", number] = list(zip(corners, corners[1:]))
    piece_ends, boxes = {}, {}
    for piece, segments in pieces.items():
        piece_ends[piece] = (segments[0][0], segments[-1][1])
        xs, ys = zip(*itertools.chain.from_iterable(segments))
        boxes[piece] = {
            "x0": min(xs), "y0": min(ys), "x1": max(xs), "y1": max(ys),
        }

    def lies_on(point, piece):
        return _point_in_rect_margin(*point, boxes[piece], GEOM_TOL) and any(
            _point_segment_distance(point, *segment) <= GEOM_TOL
            for segment in pieces[piece]
        )

    def others_at(point, piece):
        return {
            other for other in pieces
            if other != piece and lies_on(point, other)
        }

    neighbours = {}

    def touching(piece):
        if piece not in neighbours:
            neighbours[piece] = set().union(
                *(others_at(end, piece) for end in piece_ends[piece]),
                (
                    other for other, ends in piece_ends.items()
                    if other != piece
                    and any(lies_on(end, piece) for end in ends)
                ),
            )
        return neighbours[piece]

    def ends_between(stroke):
        return any(
            lies_on(end, stroke)
            and all(math.dist(end, own) > GEOM_TOL for own in strokes[stroke])
            for other in touching(stroke) & strokes.keys()
            for end in strokes[other]
        )

    # Each place as the strokes that meet there, with the end that does.
    meetings = set()
    for index in pin_sized - stubs:
        for place in strokes[index]:
            met = others_at(place, index)
            if not met or not met <= pin_sized:
                continue
            meeting = frozenset(
                (stroke, end) for stroke in (index, *met) for end in (0, 1)
                if math.dist(strokes[stroke][end], place) <= GEOM_TOL
            )
            if len(meeting) == len(met) + 1 and not any(
                ends_between(stroke) for stroke, _ in meeting
            ):
                meetings.add(meeting)

    def joints(places):
        # The pairs of strokes that are not connected where they meet.
        return {
            frozenset((first, second))
            for meeting in places
            for (first, _), (second, _) in itertools.combinations(meeting, 2)
        }

    def parts_at(meeting, cut):
        # All that is connected to each stroke, by the stroke.
        parts = {}
        for stroke, _ in meeting:
            part, todo = {stroke}, [stroke]
            while todo:
                piece = todo.pop()
                reached = {
                    other for other in touching(piece) - part
                    if frozenset((piece, other)) not in cut
                }
                part |= reached
                todo += reached
            parts[stroke] = part
        return parts

    def printed_apart(parts):
        spans = sorted(
            (min(part & strokes.keys()), max(part & strokes.keys()))
            for part in parts.values()
        )
        return all(
            last < first for (_, last), (first, _) in itertools.pairwise(spans)
        )

    def confirmed(candidates, found):
        # Those that remain when all of them are taken for such places.
        while True:
            places = found | candidates
            pins = stubs | {stroke for place in places for stroke, _ in place}
            cut = joints(places)
            kept = set()
            for meeting in candidates:
                feet = [
                    others_at(strokes[stroke][1 - end], stroke)
                    for stroke, end in meeting
                ]
                if (
                    all(feet)
                    and not any(foot & pins for foot in feet)
                    and printed_apart(parts_at(meeting, cut))
                ):
                    kept.add(meeting)
            if kept == candidates:
                return kept
            candidates = kept

    def join_parts(meeting, found):
        parts = parts_at(meeting, joints(found | {meeting}))
        pins = stubs | {stroke for place in found for stroke, _ in place}
        return printed_apart(parts) and all(
            part & pins
            or part - strokes.keys()
            or any(map(ends_between, part & strokes.keys()))
            for part in parts.values()
        )

    found = confirmed(
        {
            meeting for meeting in meetings
            if all(end == 1 for _, end in meeting)
        },
        set(),
    )
    while more := confirmed(
        {
            meeting for meeting in meetings - found
            if join_parts(meeting, found)
        },
        found,
    ):
        found |= more
    return {stroke for meeting in found for stroke, _ in meeting}


def _gray_pin_stubs(
    lines: list[dict],
    rectangles: list[dict],
    curves: list[dict],
    joining_pin_stubs: set[int],
) -> set[int]:
    """The gray strokes that hang off a gray body as pin stubs do.

    Altium prints a not-fitted part entirely in gray, so its pin stubs and
    its body edges cannot be told apart by colour or width.  A pin stub
    hangs off the body: one end touches the outline, the other is free.  A
    body edge meets the rest of the outline at both ends.

    A body can also be a gray rectangle.  A stub then stands on an edge and
    runs square away from it; a stroke that touches the rectangle otherwise,
    running into it, across it or along its edge, is part of the body.  So
    are two strokes that run away from it to the ends of a third, the sides
    of a tab.

    Where it meets other gray pins a pin has no free end;
    _gray_pins_that_meet() finds those.
    """
    outlines = [
        rectangle
        for rectangle in rectangles
        if rectangle.get("source_color", rectangle.get("color"))
        in ALTIUM_DNP_DRAW_COLORS
    ]
    stubs = set()
    tips = {}
    free_ends = _gray_line_free_ends(lines, curves)
    for index, free in free_ends.items():
        start, end = _line_points(lines[index])
        on_start, on_end = (
            [
                outline for outline in outlines
                if _dist_point_to_rect_edge(*point, outline) <= GEOM_TOL
            ]
            for point in (start, end)
        )
        if not on_start and not on_end:
            if free == 1:
                stubs.add(index)
        elif free and not (on_start and on_end):
            tip = end if on_start else start
            length = _line_length(lines[index])
            if all(
                _point_to_bbox_distance(tip, outline) >= length - GEOM_TOL
                for outline in on_start or on_end
            ):
                stubs.add(index)
                tips[index] = tip
    for index in free_ends.keys() - tips.keys():
        sides = [
            {
                stub for stub, tip in tips.items()
                if math.dist(point, tip) <= GEOM_TOL
            }
            for point in _line_points(lines[index])
        ]
        if all(sides):
            stubs.difference_update(*sides)
    pin_sized = {
        index for index in free_ends
        if _is_axis_aligned(lines[index])
        and (
            ALTIUM_MIN_PIN_MM <= _line_length(lines[index])
            <= ALTIUM_MAX_PIN_MM
            or index in joining_pin_stubs
        )
    }
    stubs &= pin_sized
    strokes = {index: _line_points(lines[index]) for index in free_ends}
    return stubs | _gray_pins_that_meet(
        strokes, curves, outlines, stubs, pin_sized
    )


# A black stroke of this length is taken for a pin whatever it touches, a
# shorter one only if it joins a net to a symbol.
ALTIUM_MIN_PIN_MM = 1.0
ALTIUM_MAX_PIN_MM = 8.2
ALTIUM_MIN_JOINING_PIN_MM = 0.4


def _joining_pin_stubs(
    lines: list[dict], rectangles: list[dict], curves: list[dict]
) -> set[int]:
    """The strokes too short for a pin that join a net to a symbol.

    On a sheet printed scaled down pins can be as short as drawn marks, and
    on one left as printed the scale is not known.  What a short stroke joins
    tells the two apart: one end of a pin lies on a wire or on an end of a
    power port's strokes, the other on a symbol.  A cross, a dash, an arrow
    head, a polarity mark and a lead drawn inside a symbol lack one or the
    other.

    A not-fitted symbol and its pins are the same gray, so a gray stroke is
    only looked at for its net here; _gray_pin_stubs() tells whether it
    hangs off the symbol.
    """
    short = [
        (index, line)
        for index, line in enumerate(lines)
        if (
            line.get("color") in (PIN_NUMBER_COLOR, *ALTIUM_DNP_DRAW_COLORS)
            and _is_axis_aligned(line)
            and ALTIUM_MIN_JOINING_PIN_MM
            <= _line_length(line)
            < ALTIUM_MIN_PIN_MM
        )
    ]
    if not short:
        return set()

    wires = [
        _line_points(line)
        for line in lines
        if (
            line.get("color") == ALTIUM_WIRE_COLOR
            and not line.get("closed")
            and _is_solid(line)
            and float(line.get("width") or 0.0) >= 0.1
        )
    ]
    port_ends = [
        point
        for line in lines
        if (
            line.get("color")
            in (ALTIUM_ACCENT_COLOR, ALTIUM_DIMMED_ACCENT_COLOR)
            and _is_solid(line)
            and float(line.get("width") or 0.0) >= 0.15
        )
        for point in _line_points(line)
    ]
    art = [
        _line_points(line)
        for line in lines
        if line.get("color") in (ALTIUM_GRAPHIC_COLOR, BODY_COLOR)
    ]
    for curve in curves:
        if curve.get("color") == ALTIUM_GRAPHIC_COLOR:
            points = [tuple(point) for point in curve.get("points", [])]
            art.extend(zip(points, points[1:]))
    outlines = [
        rectangle
        for rectangle in rectangles
        if rectangle.get("color") == BODY_COLOR
    ]

    def on_net(point):
        return any(
            math.dist(point, end) <= GEOM_TOL for end in port_ends
        ) or any(
            _point_segment_distance(point, *wire) <= GEOM_TOL
            for wire in wires
        )

    def on_symbol(point):
        return any(
            _point_segment_distance(point, *stroke) <= GEOM_TOL
            for stroke in art
        ) or any(
            _dist_point_to_rect_edge(*point, outline) <= GEOM_TOL
            for outline in outlines
        )

    stubs = set()
    for index, line in short:
        start, end = _line_points(line)
        gray = line["color"] in ALTIUM_DNP_DRAW_COLORS
        if any(
            on_net(hot) and (gray or on_symbol(other))
            for hot, other in ((start, end), (end, start))
        ):
            stubs.add(index)
    return stubs


# Altium's drawing unit, its default grid, and how far inside the outer of the
# two rectangles it draws around a sheet the inner one lies, at full size.
ALTIUM_UNIT_MM = 0.254
ALTIUM_GRID_MM = 1.27
ALTIUM_MARGIN_MM = 5.08
# Width and height of the outer rectangle of each sheet style, in units.
ALTIUM_SHEET_STYLES = (
    # A4 to A0
    (1150, 760), (1550, 1110), (2230, 1570), (3150, 2230), (4460, 3150),
    # A to E
    (950, 750), (1500, 950), (2000, 1500), (3200, 2000), (4200, 3200),
    # Letter, Legal, Tabloid
    (1100, 850), (1400, 850), (1700, 1100),
    # OrCAD A to E
    (990, 790), (1540, 990), (2060, 1560), (3260, 2060), (4280, 3280),
)
# Below, a symbol's fill and outline can look like a border; above, a sheet
# is recognized as printed.
ALTIUM_PRINT_SCALES = (0.3, 0.95)
# No side of a border printed within that range is shorter: the inner one of
# the smallest style is 69.3 x 54.1 mm at 0.3, 68.9 x 53.7 with the tolerances.
ALTIUM_MIN_BORDER_MM = (68.0, 53.0)
# The scales the user can give, and how far off the one given that of a
# border may be.
ALTIUM_GIVEN_SCALES = (0.1, 1.0)
ALTIUM_GIVEN_TOL = 0.01
# A sheet whose scale comes out as this or more was printed at full size.
ALTIUM_FULL_SCALE = 0.9995
PRINT_SCALE_RULE = "The print scale must be auto or a factor from 0.1 to 1."
ALTIUM_BORDER_TOL = 0.1
# Wire ends at fewer places than this on either axis do not show a grid.
ALTIUM_MIN_GRID_ENDS = 12
# The width that hairlines of a rescaled page get, about theirs at full size.
ALTIUM_HAIRLINE_MM = 0.04


@dataclass(frozen=True)
class PrintScale:
    """How much smaller than its own size a sheet was printed."""

    scale: float = 1.0
    # The outer rectangle, as printed.
    border: tuple[float, float, float, float] | None = None
    # Of the wire grid's x and y, in full-size millimetres.
    phase: tuple[float, float] | None = None


def _large_sides(
    page_data: dict, smallest: tuple[float, float] = ALTIUM_MIN_BORDER_MM
) -> tuple[list[dict], list[dict]]:
    """The horizontal and the vertical lines long enough for a border."""
    min_width, min_height = smallest
    lines = [line for line in page_data["lines"] if _is_axis_aligned(line)]
    return (
        [line for line in lines if abs(line["x2"] - line["x1"]) >= min_width],
        [line for line in lines if abs(line["y2"] - line["y1"]) >= min_height],
    )


def _large_rectangles(
    page_data: dict, smallest: tuple[float, float] = ALTIUM_MIN_BORDER_MM
) -> list[tuple[float, float, float, float]]:
    """The rectangles large enough for a border, drawn as one or as four lines
    that meet at their corners.
    """
    min_width, min_height = smallest
    rectangles = []
    for rectangle in page_data["rectangles"]:
        x0, x1 = sorted((rectangle["x0"], rectangle["x1"]))
        y0, y1 = sorted((rectangle["y0"], rectangle["y1"]))
        if x1 - x0 >= min_width and y1 - y0 >= min_height:
            rectangles.append((x0, y0, x1, y1))

    def meet(first, second):
        return _points_close(first, second, ALTIUM_BORDER_TOL)

    # Each row from left to right and each column from top to bottom, once:
    # a side drawn over and over would multiply the rectangles.
    horizontals, verticals = _large_sides(page_data, smallest)
    rows = sorted({
        tuple(sorted(points)) for points in map(_line_points, horizontals)
    })
    columns = sorted({
        tuple(sorted(points, key=lambda point: point[1]))
        for points in map(_line_points, verticals)
    })
    for top_left, top_right in rows:
        lefts = [column for column in columns if meet(column[0], top_left)]
        rights = [column for column in columns if meet(column[0], top_right)]
        for left, right in itertools.product(lefts, rights):
            for bottom_left, bottom_right in rows:
                if meet(left[1], bottom_left) and meet(right[1], bottom_right):
                    rectangles.append((
                        (left[0][0] + left[1][0]) / 2,
                        (top_left[1] + top_right[1]) / 2,
                        (right[0][0] + right[1][0]) / 2,
                        (bottom_left[1] + bottom_right[1]) / 2,
                    ))
    return rectangles


def _altium_borders(
    page_data: dict, smallest: tuple[float, float] = ALTIUM_MIN_BORDER_MM
) -> list[tuple[float, tuple[float, float, float, float]]]:
    """Scale and outer rectangle of everything drawn like a sheet's border.

    Two nested rectangles, the outer one of a sheet style's shape and the
    inner one at the margin inside it, are a border.  No style is taller than
    wide, so a sheet that lies turned on the page has none.  Rectangles that
    are not as large as ``smallest`` are not looked at.
    """
    rectangles = _large_rectangles(page_data, smallest)
    borders = []
    for outer in rectangles:
        x0, y0, x1, y1 = outer
        for width, height in ALTIUM_SHEET_STYLES:
            across = (x1 - x0) / (width * ALTIUM_UNIT_MM)
            down = (y1 - y0) / (height * ALTIUM_UNIT_MM)
            scale = (across + down) / 2
            if abs(across - down) > 0.005 * scale:
                continue
            margin = ALTIUM_MARGIN_MM * scale
            tolerance = max(ALTIUM_BORDER_TOL, 0.02 * margin)
            inside = (x0 + margin, y0 + margin, x1 - margin, y1 - margin)
            if any(
                all(abs(a - b) <= tolerance for a, b in zip(inner, inside))
                for inner in rectangles
            ):
                borders.append((scale, outer))
    return borders


def _side_by_side(
    borders: list[tuple[float, tuple[float, float, float, float]]],
) -> bool:
    """Whether the borders are those of several sheets.

    One sheet's can be found twice, as fill and outline, but then at nearly
    the same place.
    """
    return any(
        first[2] <= second[0] or second[2] <= first[0]
        or first[3] <= second[1] or second[3] <= first[1]
        for (_, first), (_, second) in itertools.combinations(borders, 2)
    )


def _borders_near(
    page_data: dict, factor: float
) -> list[tuple[float, tuple[float, float, float, float]]]:
    """Scale and outer rectangle of the border of a sheet printed at about
    ``factor``.  Several sheets on one page have none.
    """
    # The size filter, for this scale.  It leaves room for the tolerance and
    # for those that do not shrink with the sheet.
    smallest = tuple(
        0.95 * size * factor / ALTIUM_PRINT_SCALES[0]
        for size in ALTIUM_MIN_BORDER_MM
    )
    borders = [
        border for border in _altium_borders(page_data, smallest)
        if abs(border[0] - factor) <= ALTIUM_GIVEN_TOL * factor
    ]
    return [] if _side_by_side(borders) else borders


def _printed_wires(page_data: dict, scale: float) -> list[dict]:
    """The lines of a page printed at ``scale`` that are wires.

    The page is as extracted, its colors not yet snapped.
    """
    return [
        line for line in page_data.get("lines", [])
        if (
            _snap_altium_color(line.get("color")) == ALTIUM_WIRE_COLOR
            and _is_solid(line)
            and not line.get("closed")
            and _is_axis_aligned(line)
            and float(line.get("width") or 0.0) >= 0.1 * scale
        )
    ]


def _wire_ends(
    page_data: dict, scale: float
) -> tuple[list[float], list[float]]:
    """The distinct x and y of the ends of wires printed at ``scale``."""
    xs = set()
    ys = set()
    for line in _printed_wires(page_data, scale):
        xs.update((line["x1"], line["x2"]))
        ys.update((line["y1"], line["y2"]))
    return sorted(xs), sorted(ys)


def _grid_mean(values: list[float], pitch: float) -> complex:
    """The mean of the values' phases in a grid of ``pitch``.

    Its length is 1 where all values are whole steps apart and near 0 where
    they are anywhere; its angle is their place between two steps.
    """
    return sum(
        cmath.exp(2j * math.pi * value / pitch) for value in values
    ) / len(values)


def estimate_print_scale(
    page_data: dict, requested: float | None = None
) -> PrintScale:
    """The scale an Altium page was printed at, by its border and wires.

    ``page_data`` is the page as extracted, in millimetres, its colors not
    yet snapped.  Where the scale is not certain it is 1: a wrong one damages
    the whole sheet.  ``requested`` is the scale the user gave, if any.  It
    may be rounded, so a border near it and the wires still refine it, but
    nothing contradicts it.  If that ends at full size or beyond, it is 1.
    """
    if requested == 1:
        return PrintScale()
    if requested is not None:
        borders = _borders_near(page_data, requested)
    else:
        lowest, highest = ALTIUM_PRINT_SCALES
        borders = [
            border for border in _altium_borders(page_data)
            if border[0] >= lowest
        ]
        scales = [scale for scale, _outer in borders]
        if (
            not borders
            or max(scales) > highest
            # One sheet's border can be found twice, as fill and outline, but
            # then at nearly the same scale.
            or max(scales) > 1.01 * min(scales)
            or _side_by_side(borders)
        ):
            return PrintScale()
    scale, outer = max(
        borders, key=lambda border: border[1][2] - border[1][0],
        default=(requested, None),
    )

    def printed(final, phase=None):
        # Only the scale the user gave can end at full size.
        if final >= ALTIUM_FULL_SCALE:
            return PrintScale()
        return PrintScale(final, outer, phase)

    ends = _wire_ends(page_data, scale)
    if min(map(len, ends)) < ALTIUM_MIN_GRID_ENDS:
        return printed(scale)

    def fit(pitch):
        return min(abs(_grid_mean(values, pitch)) for values in ends)

    # Within 1 % of this scale, the one whose grid the ends fit best.
    refined = max(
        (scale * (1 + step / 10000) for step in range(-100, 101)),
        key=lambda candidate: fit(ALTIUM_GRID_MM * candidate),
    )
    pitch = ALTIUM_GRID_MM * refined
    if fit(pitch) >= 0.6:
        x_phase, y_phase = (
            cmath.phase(_grid_mean(values, pitch)) / (2 * math.pi)
            * ALTIUM_GRID_MM
            for values in ends
        )
        return printed(refined, (x_phase, y_phase))
    if requested is None and fit(ALTIUM_GRID_MM) >= 0.8:
        # The wires lie on the full-size grid and contradict the border.
        return PrintScale()
    return printed(scale)


def parse_print_scale(text: str) -> float | None:
    """The value of ``--print-scale``: a number, or None for auto."""
    if text == "auto":
        return None
    try:
        return float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(PRINT_SCALE_RULE) from None


def print_scale_refusal(print_scale: float | None, flavor: str) -> str | None:
    """Why the scale the user gave cannot be used, or None if it can."""
    if print_scale is None:
        return None
    lowest, highest = ALTIUM_GIVEN_SCALES
    if not lowest <= print_scale <= highest:
        return PRINT_SCALE_RULE
    if flavor != "altium":
        return ("A print scale can only be given for an Altium PDF; this one "
                "was read as OrCAD.")
    return None


PAPER_SIZES = {
    "A0": (1189.0, 841.0),
    "A1": (841.0, 594.0),
    "A2": (594.0, 420.0),
    "A3": (420.0, 297.0),
    "A4": (297.0, 210.0),
}


def altium_sheet_paper(border: dict) -> str:
    """The smallest paper for a sheet with this outer border, at full size.

    The border may exceed it by 10 mm either way: the drawing area, inside
    the inner border, then still fits.
    """
    width = border["x1"] - border["x0"]
    height = border["y1"] - border["y0"]
    return min(
        (
            paper
            for paper, (paper_width, paper_height) in PAPER_SIZES.items()
            if width <= paper_width + 10.0 and height <= paper_height + 10.0
        ),
        key=lambda paper: PAPER_SIZES[paper],
        default="A0",
    )


def rescale_altium_page(page_data: dict, printed: PrintScale) -> None:
    """Enlarge a page that was printed scaled down to its full size.

    ``page_data`` is the page as extracted.  Nothing is moved, so the page
    grows with the sheet.  The results are rounded as extraction rounds:
    wires are when they are decoded, and pins that were not would end beside
    them.

    A printer driver draws no stroke thinner than one of its steps, which
    divided by the scale is too thick for a no-ERC marker or the outline of a
    port.  So what is drawn in the color of either, and much thinner than the
    wires, becomes as thin as hairlines are at full size.  Where the wires
    were drawn hardly thicker than hairlines nothing tells the two apart, and
    all widths are only divided.  So are those of all other strokes, none of
    which is recognized by being thin.
    """
    scale = printed.scale
    page_data["print_scale"] = scale
    if scale == 1.0:
        return

    def enlarge(record, *keys, digits=3):
        for key in keys:
            # A width can be missing.
            if record.get(key):
                record[key] = round(record[key] / scale, digits)

    # The most common width, not that of a few buses; of several the thinnest,
    # as it makes the fewest strokes hairlines.
    widths = [wire["width"] for wire in _printed_wires(page_data, scale)]
    wire_width = max(sorted(set(widths)), key=widths.count, default=0.0)

    def enlarge_width(stroke):
        drawn = stroke.get("width") or 0.0
        enlarge(stroke, "width")
        # Power ports have the color of ports and can be half as wide as thick
        # wires.  They are 0.254 mm wide at full size, so nothing from three
        # quarters of that on is a hairline.
        if (
            0.0 < drawn <= 0.6 * wire_width
            and stroke["width"] < 0.19
            and _snap_altium_color(stroke.get("color"))
            in (ALTIUM_NOERC_COLOR, ALTIUM_ACCENT_COLOR)
        ):
            stroke["width"] = ALTIUM_HAIRLINE_MM

    enlarge(page_data, "width", "height")
    for kind in ("lines", "curves", "rectangles", "texts",
                 "component_markers"):
        for primitive in page_data.get(kind, []):
            enlarge(primitive, "x", "y", "x0", "y0", "x1", "y1", "x2", "y2")
            enlarge_width(primitive)
            enlarge(primitive, "size", digits=2)
            for key in ("points", "control_points"):
                if key in primitive:
                    primitive[key] = [
                        [round(x / scale, 3), round(y / scale, 3)]
                        for x, y in primitive[key]
                    ]
    if printed.border:
        page_data["sheet_border"] = {
            key: round(value / scale, 3)
            for key, value in zip(("x0", "y0", "x1", "y1"), printed.border)
        }
    if printed.phase:
        # Its last digits are those of the C library.  Adding 0 makes a zero
        # of a minus zero.
        page_data["grid_phase"] = tuple(
            round(value, 6) + 0.0 for value in printed.phase
        )


def normalize_altium_page(page_data: dict) -> None:
    """Recolor Altium drawing conventions into the OrCAD decode language.

    Colors a PDF/A re-encoder moved off the Altium palette are first snapped
    back onto it; that restores the authored color, so it is not recorded as
    a recoloring.  Every recolored primitive keeps its original color in
    "source_color" so residual graphics can still be emitted faithfully.
    Stroke coordinates are snapped to a 0.05 mm grid: llPDFLib emits
    sub-hundredth float noise that would otherwise separate a pin end from
    its wire after rounding.  The noise of a small print grows with the
    rescaling, so where the phase of a rescaled page's wire grid is known
    they are snapped to Altium's drawing unit in that phase.
    """
    lines = page_data["lines"]
    curves = page_data["curves"]
    rectangles = page_data["rectangles"]
    texts = page_data["texts"]

    for primitive in (*lines, *curves, *rectangles, *texts):
        for key in ("color", "fill"):
            if primitive.get(key):
                primitive[key] = _snap_altium_color(primitive[key])

    step, phases = ALTIUM_SNAP_MM, (0.0, 0.0)
    if page_data.get("grid_phase"):
        step, phases = ALTIUM_UNIT_MM, page_data["grid_phase"]
    axes = (
        (("x1", "x2"), ("x0", "x1"), phases[0]),
        (("y1", "y2"), ("y0", "y1"), phases[1]),
    )
    for line_keys, rectangle_keys, phase in axes:
        mapping = _snap_axis(
            [line[key] for line in lines for key in line_keys]
            + [
                rectangle[key]
                for rectangle in rectangles
                for key in rectangle_keys
            ],
            step,
            phase,
        )
        for line in lines:
            for key in line_keys:
                line[key] = mapping[line[key]]
        for rectangle in rectangles:
            for key in rectangle_keys:
                rectangle[key] = mapping[rectangle[key]]

    body_boxes = _altium_body_boxes(page_data)
    page_data["altium_body_boxes"] = body_boxes
    for box in body_boxes:
        for index in box["line_indexes"]:
            line = lines[index]
            _remember_color(line)
            line["color"] = BODY_COLOR
            if not line.get("width"):
                line["width"] = 0.254

    for rectangle in rectangles:
        if rectangle.get("fill") == ALTIUM_BODY_FILL:
            _remember_color(rectangle)
            rectangle["color"] = BODY_COLOR
        elif rectangle.get("color") == ALTIUM_ACCENT_COLOR or (
            rectangle.get("color") in ALTIUM_DNP_DRAW_COLORS
        ):
            _remember_color(rectangle)
            rectangle["color"] = BODY_COLOR
        elif rectangle.get("color") == "#000000" and any(
            _rect_matches_box(rectangle, box, 0.6) for box in body_boxes
        ):
            _remember_color(rectangle)
            rectangle["color"] = BODY_COLOR

    joining_pin_stubs = _joining_pin_stubs(lines, rectangles, curves)
    gray_pin_stubs = _gray_pin_stubs(
        lines, rectangles, curves, joining_pin_stubs
    )

    for index, line in enumerate(lines):
        color = line.get("color")
        width = float(line.get("width") or 0.0)
        length = _line_length(line)
        axis_aligned = _is_axis_aligned(line)
        if (
            # A closed outline is a drawn box, neither wiring nor pins.
            line.get("closed")
            and color in (ALTIUM_WIRE_COLOR, PIN_NUMBER_COLOR)
        ):
            continue
        if color == ALTIUM_WIRE_COLOR and _is_solid(line) and width >= 0.1:
            _remember_color(line)
            line["color"] = WIRE_COLOR
        elif color == ALTIUM_GRAPHIC_COLOR:
            _remember_color(line)
            line["color"] = BODY_COLOR
        elif (
            color == PIN_NUMBER_COLOR
            and _is_solid(line)
            and 0.15 <= width <= 0.4
            and (
                ALTIUM_MIN_PIN_MM <= length <= ALTIUM_MAX_PIN_MM
                or index in joining_pin_stubs
            )
        ):
            # Altium pins are axis-aligned; a sloped stroke (a switch lever,
            # a diode arm) is symbol body art that anchors the cluster.
            _remember_color(line)
            line["color"] = PIN_COLOR if axis_aligned else BODY_COLOR
        elif (
            color in ALTIUM_DNP_DRAW_COLORS
            and _is_solid(line)
            and 0.15 <= width <= 0.4
        ):
            # A not-fitted part is drawn entirely in gray, so pin stubs and
            # body edges share colour and width.
            _remember_color(line)
            line["color"] = (
                PIN_COLOR if index in gray_pin_stubs else BODY_COLOR
            )
        elif (
            color == ALTIUM_DIMMED_ACCENT_COLOR
            and _is_solid(line)
            and 0.15 <= width <= 0.4
        ):
            _remember_color(line)
            line["color"] = ALTIUM_ACCENT_COLOR
        elif (
            color == ALTIUM_NOERC_COLOR
            and _is_solid(line)
            and width < 0.1
            and 2.2 <= length <= 3.4
            and min(
                abs(line["x2"] - line["x1"]),
                abs(line["y2"] - line["y1"]),
            ) >= 1.2
        ):
            _remember_color(line)
            line["color"] = NO_CONNECT_COLOR

    for curve in curves:
        color = curve.get("color")
        if color == ALTIUM_GRAPHIC_COLOR or color in ALTIUM_DNP_DRAW_COLORS:
            _remember_color(curve)
            curve["color"] = BODY_COLOR
        elif color == ALTIUM_DIMMED_ACCENT_COLOR:
            _remember_color(curve)
            curve["color"] = ALTIUM_ACCENT_COLOR
        elif (
            color in ALTIUM_JUNCTION_FILLS
            and curve.get("fill") == color
        ):
            bbox = _curve_bbox(curve)
            if max(bbox["x1"] - bbox["x0"], bbox["y1"] - bbox["y0"]) <= 1.2:
                _remember_color(curve)
                _remember_color(curve, "fill")
                curve["color"] = "#ff0000"
                curve["fill"] = "#ff0000"

    titleblock = _altium_titleblock_bbox(page_data)
    for text in texts:
        color = text.get("color")
        font = text.get("font", "")
        cx = (text["x"] + text["x1"]) / 2
        cy = (text["y"] + text["y1"]) / 2
        in_titleblock = (
            titleblock["x0"] <= cx <= titleblock["x1"]
            and titleblock["y0"] <= cy <= titleblock["y1"]
        )
        if (
            color == ALTIUM_TEXT_COLOR
            and font.startswith("Times")
            and not in_titleblock
        ):
            _remember_color(text)
            text["color"] = "#000000"
        elif (
            color in ALTIUM_DNP_DRAW_COLORS
            and font.startswith("Times")
            and not in_titleblock
        ):
            _remember_color(text)
            text["color"] = "#000000"
            text["dnp"] = True
        elif (
            color in ALTIUM_DNP_DRAW_COLORS
            and font.startswith("Courier")
        ):
            _remember_color(text)
            text["color"] = "#000000"
        elif color == ALTIUM_DIMMED_ACCENT_COLOR:
            _remember_color(text)
            text["color"] = ALTIUM_ACCENT_COLOR
        elif (
            color == "#000000"
            and font.startswith("Courier")
            and any(
                box["x0"] - GEOM_TOL <= cx <= box["x1"] + GEOM_TOL
                and box["y0"] - GEOM_TOL <= cy <= box["y1"] + GEOM_TOL
                for box in body_boxes
            )
        ):
            _remember_color(text)
            text["color"] = PIN_NAME_COLOR
        elif color == "#000000" and any(
            box["x0"] - GEOM_TOL <= cx <= box["x1"] + GEOM_TOL
            and box["y0"] - GEOM_TOL <= cy <= box["y1"] + GEOM_TOL
            for box in body_boxes
        ):
            # Pin names are also printed black in the Times New Roman the
            # designators are printed navy in.  A black text inside a body
            # shaped like a designator (C3A, D4) stays text and is never a
            # designator.
            text["pin_label"] = True

    for marker in page_data.get("component_markers", []):
        if not ALTIUM_MARKED_REF_RE.match(marker["text"]):
            continue
        for text in texts:
            cx, cy = _text_center(text)
            if (
                text.get("text", "").strip() == marker["text"]
                and marker["x"] <= cx <= marker["x1"]
                and marker["y"] <= cy <= marker["y1"]
            ):
                text["designator"] = True


def _altium_field_value(
    label: dict,
    texts: list[dict],
    *,
    numeric: bool = False,
    max_dx: float = 60.0,
    max_dy: float = 12.0,
) -> str | None:
    """The navy value text following an Altium title-block label."""
    candidates = []
    for text in texts:
        if text.get("color") != ALTIUM_TEXT_COLOR:
            continue
        value = text.get("text", "").strip()
        if not value or (numeric and not value.isdigit()):
            continue
        dx = text["x"] - label["x"]
        dy = text["y"] - label["y"]
        if -2.0 <= dx <= max_dx and -2.0 <= dy <= max_dy:
            candidates.append((abs(dy) * 3.0 + max(dx, 0.0), value))
    if not candidates:
        return None
    return min(candidates)[1]


def decode_worksheet_altium(page_data: dict) -> dict | None:
    """Title-block fields from the Altium sheet template texts.

    Unlike the OrCAD worksheet decoder this consumes nothing: the sheet
    template remains residual graphics, only the fields are harvested.
    """
    texts = page_data.get("texts", [])
    labels = {}
    for text in texts:
        value = text.get("text", "").strip()
        if value in ("Title:", "Number:", "Date:", "Rev:", "Page", "of"):
            labels.setdefault(value, text)
    fields = {}
    mapping = (
        ("Title:", "title", False),
        ("Number:", "document_number", False),
        ("Date:", "date", False),
        ("Rev:", "revision", False),
    )
    for label_name, field_name, numeric in mapping:
        label = labels.get(label_name)
        if label is None:
            continue
        value = _altium_field_value(label, texts, numeric=numeric)
        if value:
            fields[field_name] = value
    if labels.get("Page"):
        sheet = _altium_field_value(
            labels["Page"], texts, numeric=True, max_dx=20.0, max_dy=4.0
        )
        if sheet:
            fields["sheet"] = sheet
    if labels.get("of"):
        count = _altium_field_value(
            labels["of"], texts, numeric=True, max_dx=20.0, max_dy=4.0
        )
        if count:
            fields["sheet_count"] = count
    if fields.get("title"):
        fields["page_name"] = fields["title"]
    if not fields:
        return None
    return {"fields": fields}


def _mark_altium_pin_numbers(page_data: dict, bodies: list[dict]) -> None:
    """Keep the pin numbers of Altium bodies from becoming designators.

    Contact numbers such as B12 are shaped like designators and printed in
    their font.  A text that numbers a pin and is printed along its stub is
    marked like a pin name inside a body: it stays a pin number or a text.
    """
    numbers = set()
    for bbox in bodies:
        for pin in _pins_for_body(
            bbox,
            page_data["lines"],
            page_data["texts"],
            curves=page_data["curves"],
            flavor="altium",
        ):
            text = pin.get("number_text")
            if not text:
                continue
            axis = "x" if pin["side"] in ("left", "right") else "y"
            center = (text[axis] + text[axis + "1"]) / 2
            ends = sorted((pin["hot"][axis], pin["other"][axis]))
            if ends[0] <= center <= ends[1]:
                numbers.add((text["text"], text["x"], text["y"]))
    for text in page_data["texts"]:
        if (text["text"], text["x"], text["y"]) in numbers:
            text["pin_label"] = True


def decode_page(page_data: dict) -> dict:
    """Infer schematic objects from OrCAD PDF drawing primitives."""
    components = []
    bodies = _find_body_rectangles(page_data["lines"], page_data["rectangles"])
    if page_data.get("flavor") == "altium":
        _mark_altium_pin_numbers(page_data, bodies)
    for bbox in bodies:
        ref = _nearest_reference(bbox, page_data["texts"], page_data.get("flavor"))
        pins = _pins_for_body(
            bbox,
            page_data["lines"],
            page_data["texts"],
            ref,
            page_data["curves"],
            page_data.get("flavor"),
        )
        promoted_pin_names = _promote_numeric_pin_names(pins)
        components.append({
            "reference": ref["text"] if ref else None,
            "reference_text": ref,
            "promoted_pin_names_to_numbers": promoted_pin_names,
            "bbox": {
                "x0": _round_coord(bbox["x0"]),
                "y0": _round_coord(bbox["y0"]),
                "x1": _round_coord(bbox["x1"]),
                "y1": _round_coord(bbox["y1"]),
            },
            "pins": pins,
        })

    components.sort(key=lambda c: (
        c["reference"] is None,
        c["reference"] or "",
        c["bbox"]["y0"],
        c["bbox"]["x0"],
    ))
    wires = _decode_wires(page_data["lines"])
    if page_data.get("flavor") == "altium":
        # Altium net identifiers are plain texts, not chevron glyphs; the
        # sheet template also differs.  pdf2kicad decodes the labels.
        global_labels = []
        worksheet = decode_worksheet_altium(page_data)
    else:
        global_labels = decode_global_labels(page_data)
        worksheet = decode_worksheet(page_data)
    return {
        "components": components,
        "wires": wires,
        "global_labels": global_labels,
        "worksheet": worksheet,
        "summary": {
            "components": len(components),
            "pins": sum(len(c["pins"]) for c in components),
            "wires": len(wires),
            "global_labels": len(global_labels),
            "worksheet": worksheet is not None,
        },
    }


def extract_drawings(
    page, raw: bool, drawings=None, flavor: str | None = None
):
    """Extract all drawing primitives from a page.

    ``drawings`` is the page's ``get_drawings()`` result when the caller
    already has it.

    PyMuPDF reports a path of four lines that returns to its start as one
    quad.  Altium draws symbol bodies that way, so on its pages the four
    edges become lines marked "closed"; on others quads are ignored.

    Returns (lines, curves, rectangles) where:
      lines: [{"x1", "y1", "x2", "y2", "color", "width"}, ...]
      curves: [{"points": [[x,y],...], "color", "width"}, ...]
      rectangles: [{"x0", "y0", "x1", "y1", "color", "fill", "width"}, ...]
    """
    conv = (lambda v: round(v, 3)) if raw else pt2mm
    lines = []
    curves = []
    rectangles = []

    if drawings is None:
        drawings = page.get_drawings()
    for d in drawings:
        color = _color_hex(d.get('color'))
        fill = _color_hex(d.get('fill'))
        width = d.get('width') or 0
        dashes = d.get('dashes')
        dashed = bool(dashes) and dashes != "[] 0"

        for item in d.get('items', []):
            kind = item[0]

            if kind == 'l':
                p1, p2 = item[1], item[2]
                x1, y1 = _pt_xy(p1)
                x2, y2 = _pt_xy(p2)
                if abs(x1 - x2) < 0.01 and abs(y1 - y2) < 0.01:
                    continue
                lines.append({
                    "x1": conv(x1), "y1": conv(y1),
                    "x2": conv(x2), "y2": conv(y2),
                    "color": color,
                    **({"fill": fill} if fill else {}),
                    **({"dashed": True} if dashed else {}),
                    "width": round(width * PT_TO_MM, 3) if not raw else round(width, 3),
                })

            elif kind == 'c':
                pts = [_pt_xy(p) for p in item[1:]]
                if len(pts) == 4:
                    interp = _bezier_points(pts[0], pts[1], pts[2], pts[3])
                    curves.append({
                        "points": [[conv(x), conv(y)] for x, y in interp],
                        "control_points": [[conv(x), conv(y)] for x, y in pts],
                        "color": color,
                        "fill": fill,
                        "width": round(width * PT_TO_MM, 3) if not raw else round(width, 3),
                    })
                elif len(pts) >= 2:
                    curves.append({
                        "points": [[conv(x), conv(y)] for x, y in pts],
                        "color": color,
                        "fill": fill,
                        "width": round(width * PT_TO_MM, 3) if not raw else round(width, 3),
                    })

            elif kind == 're':
                rx0, ry0, rx1, ry1 = _rect_xywh(item[1])
                rectangles.append({
                    "x0": conv(rx0), "y0": conv(ry0),
                    "x1": conv(rx1), "y1": conv(ry1),
                    "color": color,
                    "fill": fill,
                    "width": round(width * PT_TO_MM, 3) if not raw else round(width, 3),
                })

            elif kind == 'qu' and flavor == "altium":
                quad = item[1]
                corners = [
                    _pt_xy(p)
                    for p in (quad.ul, quad.ur, quad.lr, quad.ll, quad.ul)
                ]
                for (x1, y1), (x2, y2) in zip(corners, corners[1:]):
                    if abs(x1 - x2) < 0.01 and abs(y1 - y2) < 0.01:
                        continue
                    lines.append({
                        "x1": conv(x1), "y1": conv(y1),
                        "x2": conv(x2), "y2": conv(y2),
                        "color": color,
                        **({"fill": fill} if fill else {}),
                        **({"dashed": True} if dashed else {}),
                        "closed": True,
                        "width": round(width * PT_TO_MM, 3) if not raw else round(width, 3),
                    })

    return lines, curves, rectangles


def extract_texts(page, raw: bool, markers: list[dict] | None = None):
    """Extract all text spans from a page.

    Returns [{"text", "x", "y", "x1", "y1", "size", "angle", "color", "font"}, ...]
    The designators Altium prints invisibly over the visible ones are added
    to ``markers``.
    """
    conv = (lambda v: round(v, 3)) if raw else pt2mm
    td = page.get_text("dict")
    texts = []

    for block in td.get('blocks', []):
        if 'lines' not in block:
            continue
        for line in block['lines']:
            line_dir = line.get('dir', (1.0, 0.0))
            for span in line.get('spans', []):
                txt = span['text'].strip()
                if not txt:
                    continue
                if span.get('alpha', 255) == 0:
                    # Fully transparent spans are invisible marker text
                    # (Altium emits per-component "CO<ref>" markers).
                    if markers is not None and txt.startswith("CO"):
                        bbox = span.get('bbox', [0, 0, 0, 0])
                        markers.append({
                            "text": txt[2:],
                            "x": conv(bbox[0]),
                            "y": conv(bbox[1]),
                            "x1": conv(bbox[2]),
                            "y1": conv(bbox[3]),
                        })
                    continue
                bbox = span.get('bbox', [0, 0, 0, 0])
                angle = _span_angle({'dir': line_dir})
                texts.append({
                    "text": txt,
                    "x": conv(bbox[0]),
                    "y": conv(bbox[1]),
                    "x1": conv(bbox[2]),
                    "y1": conv(bbox[3]),
                    "size": round(span.get('size', 0) * PT_TO_MM, 2) if not raw else round(span.get('size', 0), 2),
                    "angle": angle,
                    "color": _color_int_hex(span.get('color', 0)),
                    "font": span.get('font', ''),
                    "bold": bool(span.get('flags', 0) & 16),
                    "italic": bool(span.get('flags', 0) & 2),
                })

    return texts


def dump_page(
    page,
    raw: bool,
    decode: bool = False,
    flavor: str | None = None,
    drawings=None,
    print_scale: float | None = None,
) -> dict:
    """Extract all vector elements from a single page.

    An Altium page that was printed scaled down is enlarged to full size,
    unless ``raw``.  ``print_scale`` is the scale the user gave, if any.
    """
    lines, curves, rectangles = extract_drawings(page, raw, drawings, flavor)
    markers = []
    texts = extract_texts(page, raw, markers)

    pw, ph = page.rect.width, page.rect.height
    conv = (lambda v: round(v, 3)) if raw else pt2mm

    result = {
        "width": conv(pw),
        "height": conv(ph),
        "lines": lines,
        "curves": curves,
        "rectangles": rectangles,
        "texts": texts,
    }
    if flavor and flavor != "orcad":
        result["flavor"] = flavor
    if flavor == "altium" and markers:
        result["component_markers"] = markers
    if flavor == "altium" and not raw:
        rescale_altium_page(result, estimate_print_scale(result, print_scale))
        normalize_altium_page(result)
    if decode:
        result["decoded"] = decode_page(result)
    return result


def main():
    parser = argparse.ArgumentParser(
        description="Dump vector lines, curves, rectangles, and text from a PDF as JSON.")
    parser.add_argument("pdf", help="Input PDF file")
    parser.add_argument("--page", type=int, default=None,
                        help="Dump only this page (1-based)")
    parser.add_argument("--raw", action="store_true",
                        help="Output coordinates in PDF points instead of millimeters")
    parser.add_argument("--compact", action="store_true",
                        help="Compact JSON output (no indentation)")
    parser.add_argument("--decode", action="store_true",
                        help="Infer symbol bodies, pins, wires, and global labels")
    parser.add_argument("--flavor", choices=["auto", "orcad", "altium"],
                        default="auto",
                        help="Source EDA tool; auto reads the PDF metadata, "
                             "then the drawing colors")
    parser.add_argument("--print-scale", type=parse_print_scale,
                        default=None, metavar="auto|FACTOR",
                        help="Scale at which the sheets of an Altium PDF were "
                             "printed, from 0.1 to 1, to enlarge them to full "
                             "size; auto tells it from each sheet's border, "
                             "1 leaves them as printed, and so does --raw, "
                             "whatever is given (default: auto)")
    args = parser.parse_args()
    if args.decode and args.raw:
        parser.error("--decode uses millimeter heuristics; omit --raw")

    doc = fitz.open(args.pdf)
    page_drawings = {}  # what detection extracted, for the dump to reuse

    def read_drawings():
        for index in range(len(doc)):
            page_drawings[index] = doc[index].get_drawings()
            yield page_drawings[index]

    flavor = (
        detect_flavor(doc.metadata, read_drawings())
        if args.flavor == "auto" else args.flavor
    )
    refusal = print_scale_refusal(args.print_scale, flavor)
    if refusal:
        parser.error(refusal)

    if args.page is not None:
        if args.page < 1 or args.page > len(doc):
            print(f"Page {args.page} out of range (1-{len(doc)})",
                  file=sys.stderr)
            sys.exit(1)
        page = doc[args.page - 1]
        result = {
            "file": args.pdf,
            "total_pages": len(doc),
            "units": "pt" if args.raw else "mm",
            "pages": [
                {
                    "page": args.page,
                    **dump_page(page, args.raw, args.decode, flavor,
                                page_drawings.pop(args.page - 1, None),
                                args.print_scale),
                },
            ],
        }
    else:
        pages = []
        for i in range(len(doc)):
            pages.append({
                "page": i + 1,
                **dump_page(doc[i], args.raw, args.decode, flavor,
                            page_drawings.pop(i, None),
                            args.print_scale),
            })
        result = {
            "file": args.pdf,
            "total_pages": len(doc),
            "units": "pt" if args.raw else "mm",
            "pages": pages,
        }

    indent = None if args.compact else 2
    json.dump(result, sys.stdout, indent=indent)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
