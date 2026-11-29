#!/usr/bin/env python3
# Copyright (C) 2026 Andrei Errapart
# SPDX-License-Identifier: GPL-2.0-or-later
"""Convert the synthetic schematics end to end and check what comes out.

Each PDF from tests/synthetic_schematics.py is converted with
pdf2kicad.convert_pdf_bytes, the emitted .kicad_sch sheets are read back,
and their connectivity is worked out here the way KiCad does it: a wire
end, pin, label, power pin or junction on a wire connects to it, two wires
crossing mid-span do not, labels connect by name on their sheet, and
global labels and power symbols connect by name across sheets.  The result
must equal the schematic's reference netlist.  No KiCad installation is
needed.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import math
import re
import sys
import tempfile
import unittest
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

import fitz  # PyMuPDF

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "scripts"))
sys.path.insert(0, str(TESTS))

import pdf2kicad  # noqa: E402
import pdf_dump  # noqa: E402
import synthetic_schematics as synthetic  # noqa: E402

# Hundredths of a millimetre: the converter writes coordinates to 0.01 mm.
IntPoint = tuple[int, int]

_TOKEN_RE = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+')


def parse_sexpr(text: str) -> list:
    """Nested lists of atoms and unquoted strings."""
    stack: list[list] = [[]]
    for match in _TOKEN_RE.finditer(text):
        token = match.group(0)
        if token == "(":
            stack.append([])
        elif token == ")":
            node = stack.pop()
            stack[-1].append(node)
        elif token.startswith('"'):
            stack[-1].append(re.sub(r"\\(.)", r"\1", token[1:-1]))
        else:
            stack[-1].append(token)
    (root,) = stack[0]
    return root


def children(node: list, key: str) -> list[list]:
    return [
        item for item in node[1:]
        if isinstance(item, list) and item and item[0] == key
    ]


def child(node: list, key: str) -> list | None:
    found = children(node, key)
    return found[0] if found else None


def property_value(node: list, name: str) -> str | None:
    for item in children(node, "property"):
        if item[1] == name:
            return item[2]
    return None


def _iu(value) -> int:
    return round(float(value) * 100)


def _at(node: list) -> tuple[float, float, int]:
    at = child(node, "at")
    angle = int(float(at[3])) if len(at) > 3 else 0
    return float(at[1]), float(at[2]), angle


def _place(origin: tuple[float, float, int], local) -> IntPoint:
    """A library point (Y up) placed by a symbol instance (Y down)."""
    x, y, angle = origin
    lx, ly = local
    radians = math.radians(angle)
    cos, sin = round(math.cos(radians)), round(math.sin(radians))
    return (
        _iu(x + lx * cos - ly * sin),
        _iu(y - (lx * sin + ly * cos)),
    )


@dataclass
class KicadSheet:
    """The electrically relevant content of one emitted .kicad_sch."""

    file_name: str
    text: str
    title_block: dict[str, list[str]] = field(default_factory=dict)
    wires: list[tuple[IntPoint, IntPoint]] = field(default_factory=list)
    junctions: list[IntPoint] = field(default_factory=list)
    no_connects: list[IntPoint] = field(default_factory=list)
    labels: list[tuple[str, str, IntPoint]] = field(default_factory=list)
    power: list[tuple[str, str, IntPoint]] = field(default_factory=list)
    pins: list[tuple[str, str, IntPoint]] = field(default_factory=list)
    symbols: list[dict] = field(default_factory=list)
    lib_pins: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    buses: int = 0
    bus_entries: int = 0


def read_sheet(file_name: str, text: str) -> KicadSheet:
    root = parse_sexpr(text)
    sheet = KicadSheet(file_name, text)
    for item in child(root, "title_block")[1:]:
        sheet.title_block.setdefault(item[0], []).append(item[-1])

    libraries = {}
    for symbol in children(child(root, "lib_symbols"), "symbol"):
        pins = []
        units = [(0, symbol)] + [
            (int(re.fullmatch(r".*_(\d+)_(\d+)", unit[1]).group(1)), unit)
            for unit in children(symbol, "symbol")
        ]
        for unit, node in units:
            for pin in children(node, "pin"):
                at = child(pin, "at")
                pins.append((
                    unit,
                    child(pin, "number")[1],
                    (float(at[1]), float(at[2])),
                ))
        libraries[symbol[1]] = {
            "power": child(symbol, "power") is not None,
            "pins": pins,
        }
        sheet.lib_pins[symbol[1]] = [
            (unit, number) for unit, number, _local in pins
        ]

    for wire in children(root, "wire"):
        start, end = children(child(wire, "pts"), "xy")
        sheet.wires.append((
            (_iu(start[1]), _iu(start[2])),
            (_iu(end[1]), _iu(end[2])),
        ))
    for junction in children(root, "junction"):
        x, y, _angle = _at(junction)
        sheet.junctions.append((_iu(x), _iu(y)))
    for marker in children(root, "no_connect"):
        x, y, _angle = _at(marker)
        sheet.no_connects.append((_iu(x), _iu(y)))
    for kind, key in (("local", "label"), ("global", "global_label")):
        for label in children(root, key):
            x, y, _angle = _at(label)
            sheet.labels.append((kind, label[1], (_iu(x), _iu(y))))
    sheet.buses = len(children(root, "bus"))
    sheet.bus_entries = len(children(root, "bus_entry"))

    for symbol in children(root, "symbol"):
        if child(symbol, "mirror") is not None:
            raise AssertionError("mirrored symbols are not modelled")
        lib_id = child(symbol, "lib_id")[1]
        unit = int(child(symbol, "unit")[1])
        origin = _at(symbol)
        library = libraries[lib_id]
        reference = property_value(symbol, "Reference")
        value = property_value(symbol, "Value")
        placed = [
            (number, _place(origin, local))
            for pin_unit, number, local in library["pins"]
            if pin_unit in (0, unit)
        ]
        if library["power"]:
            for _number, point in placed:
                sheet.power.append((value, lib_id, point))
            continue
        sheet.symbols.append({
            "reference": reference,
            "value": value,
            "unit": unit,
            "lib_id": lib_id,
            "dnp": child(symbol, "dnp")[1] == "yes",
            "in_bom": child(symbol, "in_bom")[1] == "yes",
            "pins": {number: point for number, point in placed},
        })
        for number, point in placed:
            sheet.pins.append((reference, number, point))
    return sheet


def _on_segment(point: IntPoint, start: IntPoint, end: IntPoint) -> bool:
    (px, py), (ax, ay), (bx, by) = point, start, end
    return (
        (bx - ax) * (py - ay) == (by - ay) * (px - ax)
        and min(ax, bx) <= px <= max(ax, bx)
        and min(ay, by) <= py <= max(ay, by)
    )


class _UnionFind:
    def __init__(self):
        self.parent: dict = {}

    def find(self, item):
        self.parent.setdefault(item, item)
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, first, second) -> None:
        first, second = self.find(first), self.find(second)
        if first != second:
            self.parent[second] = first


def netlist(sheets: list[KicadSheet]):
    """Nets of (reference, pin) and the label or power names on each."""
    groups = _UnionFind()
    for index, sheet in enumerate(sheets):
        def point(location, index=index):
            return ("point", index, location)

        anchors = [location for wire in sheet.wires for location in wire]
        anchors += [location for _ref, _number, location in sheet.pins]
        anchors += [location for _kind, _name, location in sheet.labels]
        anchors += [location for _name, _lib, location in sheet.power]
        anchors += sheet.junctions
        for wire_index, (start, end) in enumerate(sheet.wires):
            wire = ("wire", index, wire_index)
            for location in anchors:
                if _on_segment(location, start, end):
                    groups.union(wire, point(location))
        for reference, number, location in sheet.pins:
            groups.union(("pin", reference, number), point(location))
        for kind, name, location in sheet.labels:
            scope = ("global",) if kind == "global" else ("local", index)
            groups.union(("name", *scope, name), point(location))
        for name, _lib_id, location in sheet.power:
            groups.union(("name", "global", name), point(location))

    nets: dict = {}
    names: dict = {}
    for item in list(groups.parent):
        root = groups.find(item)
        if item[0] == "pin":
            nets.setdefault(root, set()).add(item[1:])
        elif item[0] == "name":
            names.setdefault(root, set()).add(item[-1])
    return {
        frozenset(members): frozenset(names.get(root, ()))
        for root, members in nets.items()
    }


def convert(schematic: synthetic.SyntheticSchematic, **options):
    files, summary = pdf2kicad.convert_pdf_bytes(
        schematic.pdf, f"{schematic.name}.pdf", **options
    )
    sheets = [
        read_sheet(page["sheet_file"], files[page["sheet_file"]])
        for page in summary["pages"]
    ]
    return files, summary, sheets


class _SyntheticSchematicChecks:
    """Checks shared by every synthetic schematic; mixed into a TestCase."""

    build = None

    @classmethod
    def setUpClass(cls):
        cls.schematic = cls.build()
        cls.files, cls.summary, cls.sheets = convert(cls.schematic)
        cls.transform = pdf2kicad.coordinate_transform(cls.summary["paper"])

    def kicad_point(self, point) -> IntPoint:
        x, y = self.transform.xy(*point)
        return _iu(x), _iu(y)

    def assert_points(self, recovered, drawn):
        self.assertEqual(
            sorted(recovered), sorted(self.kicad_point(p) for p in drawn)
        )

    def assert_connectivity(self, sheets):
        recovered = netlist(sheets)
        unnumbered = self.schematic.unnumbered
        expected = synthetic.canonical_nets(self.schematic.nets, unnumbered)
        self.assertEqual(len(expected), len(self.schematic.nets))
        names = {}
        for net, net_names in recovered.items():
            names[next(iter(synthetic.canonical_nets([net], unnumbered)))] = (
                net_names
            )
        missing = sorted(sorted(net) for net in expected - names.keys())
        extra = sorted(sorted(net) for net in names.keys() - expected)
        self.assertEqual((missing, extra), ([], []))
        for net in self.schematic.nets:
            canonical = next(iter(synthetic.canonical_nets([net], unnumbered)))
            name = self.schematic.net_names.get(net)
            self.assertEqual(
                names[canonical],
                frozenset({name} if name else ()),
                sorted(net),
            )

    def test_connectivity_matches_the_reference_netlist(self):
        self.assert_connectivity(self.sheets)

    def test_connectivity_survives_standard_kicad_passives(self):
        _files, summary, sheets = convert(self.schematic, use_kicad_rcl=True)
        standardized = sum(
            page["standardized_passives"] for page in summary["pages"]
        )
        self.assertEqual(standardized, len(self.schematic.unnumbered))
        self.assert_connectivity(sheets)

    def test_flavor_and_paper(self):
        self.assertEqual(self.summary["flavor"], self.schematic.flavor)
        self.assertEqual(self.summary["paper"], "A4")

    def test_every_part_is_recovered_with_its_value(self):
        recovered = {}
        for sheet in self.sheets:
            for symbol in sheet.symbols:
                recovered.setdefault(symbol["reference"], []).append(symbol)
        self.assertEqual(sorted(recovered), self.schematic.references)
        for reference, part in self.schematic.parts.items():
            placements = recovered[reference]
            with self.subTest(reference=reference):
                self.assertEqual(
                    sorted(symbol["unit"] for symbol in placements),
                    list(range(1, part.units + 1)),
                )
                self.assertEqual(
                    {symbol["value"] for symbol in placements}, {part.value}
                )
                self.assertEqual(
                    {symbol["dnp"] for symbol in placements}, {part.dnp}
                )
                self.assertEqual(
                    {symbol["in_bom"] for symbol in placements},
                    {not part.dnp},
                )
                pins = sorted(
                    number
                    for symbol in placements
                    for number in symbol["pins"]
                )
                self.assertEqual(pins, sorted(part.pins))

    def test_sheets_are_named_from_the_page(self):
        self.assertEqual(
            [page["sheet_name"] for page in self.summary["pages"]],
            [sheet.file_stem for sheet in self.schematic.sheets],
        )
        root = parse_sexpr(self.files[f"{self.schematic.name}.kicad_sch"])
        self.assertEqual(
            [
                property_value(sheet, "Sheetname")
                for sheet in children(root, "sheet")
            ],
            [sheet.file_stem for sheet in self.schematic.sheets],
        )

    def test_title_block_fields(self):
        for page, sheet, expected in zip(
            self.summary["pages"], self.sheets, self.schematic.sheets
        ):
            with self.subTest(sheet=expected.file_stem):
                fields = page["worksheet"]
                for key, value in expected.fields.items():
                    self.assertEqual(fields.get(key), value, key)
                block = sheet.title_block
                self.assertEqual(block["title"], [expected.fields["title"]])
                self.assertEqual(block["date"], [expected.fields["date"]])
                self.assertEqual(block["rev"], [expected.fields["revision"]])
                comments = block["comment"]
                self.assertIn(
                    "Document Number: "
                    + expected.fields["document_number"],
                    comments,
                )
                self.assertIn(
                    f"Source sheet {expected.fields['sheet']} of "
                    f"{expected.fields['sheet_count']}",
                    comments,
                )

    def test_power_symbols(self):
        for sheet, expected in zip(self.sheets, self.schematic.sheets):
            with self.subTest(sheet=expected.file_stem):
                self.assertEqual(
                    sorted(name for name, _lib, _point in sheet.power),
                    sorted(expected.power),
                )
                for name, lib_id, _point in sheet.power:
                    self.assertEqual(
                        lib_id,
                        "power:GND" if name == "GND" else "power:VCC",
                    )

    def test_labels(self):
        for sheet, expected in zip(self.sheets, self.schematic.sheets):
            with self.subTest(sheet=expected.file_stem):
                kinds = {"global": [], "local": []}
                for kind, name, _point in sheet.labels:
                    kinds[kind].append(name)
                self.assertEqual(
                    sorted(kinds["global"]), sorted(expected.global_labels)
                )
                self.assertEqual(
                    sorted(kinds["local"]), sorted(expected.local_labels)
                )

    def test_junctions_no_connects_and_buses(self):
        for sheet, expected in zip(self.sheets, self.schematic.sheets):
            with self.subTest(sheet=expected.file_stem):
                self.assert_points(sheet.junctions, expected.junctions)
                self.assert_points(sheet.no_connects, expected.no_connects)
                pin_points = {location for *_pin, location in sheet.pins}
                for marker in sheet.no_connects:
                    self.assertIn(marker, pin_points)
                self.assertEqual(sheet.buses, expected.buses)
                self.assertEqual(sheet.bus_entries, expected.bus_entries)


class SyntheticOrcadSchematicTests(
    _SyntheticSchematicChecks, unittest.TestCase
):
    build = staticmethod(synthetic.orcad_schematic)

    def symbols(self, reference):
        return [
            (index, symbol)
            for index, sheet in enumerate(self.sheets)
            for symbol in sheet.symbols
            if symbol["reference"] == reference
        ]

    def test_units_of_one_part_merge_across_pages(self):
        self.assertEqual(self.summary["multi_units"], {"U1": 2})
        placements = self.symbols("U1")
        self.assertEqual(
            [(index, symbol["unit"]) for index, symbol in placements],
            [(0, 1), (1, 2)],
        )
        lib_ids = {symbol["lib_id"] for _index, symbol in placements}
        self.assertEqual(len(lib_ids), 1)
        for index, symbol in placements:
            self.assertEqual(
                sorted(self.sheets[index].lib_pins[symbol["lib_id"]]),
                [(1, "1"), (1, "2"), (1, "3"), (2, "5"), (2, "6"), (2, "7")],
            )

    def test_not_fitted_value_is_cleaned(self):
        ((_index, symbol),) = self.symbols("R4")
        self.assertEqual(symbol["value"], "33K")
        self.assertTrue(symbol["dnp"])
        self.assertFalse(symbol["in_bom"])
        self.assertEqual(self.summary["pages"][0]["dnp_components"], 1)

    def test_worksheet_is_replaced_by_a_kicad_drawing_sheet(self):
        self.assertIn("synthetic_orcad.kicad_wks", self.files)
        for sheet, expected in zip(self.sheets, self.schematic.sheets):
            self.assertEqual(
                sheet.title_block["company"], [expected.fields["company"]]
            )
            self.assertNotIn('"Document Number"', sheet.text)

    def test_off_page_page_references_are_not_left_as_text(self):
        for sheet in self.sheets:
            self.assertNotIn('"<1>"', sheet.text)
            self.assertNotIn('"<2>"', sheet.text)
            self.assertNotIn('(text "SYN_SIGNAL"', sheet.text)

    def test_crossing_without_a_dot_stays_unconnected(self):
        crossing = self.kicad_point((48 * synthetic.G, 29 * synthetic.G))
        sheet = self.sheets[0]
        through = [
            wire for wire in sheet.wires
            if _on_segment(crossing, *wire) and crossing not in wire
        ]
        self.assertEqual(len(through), 2)
        self.assertNotIn(crossing, sheet.junctions)


class SyntheticAltiumSchematicTests(
    _SyntheticSchematicChecks, unittest.TestCase
):
    build = staticmethod(synthetic.altium_schematic)

    def test_port_becomes_a_global_label_at_its_wire_end(self):
        port = self.kicad_point((155.0, 65.0))
        self.assertIn(("global", "SYN_LINK", port), self.sheets[0].labels)
        wire_ends = {end for wire in self.sheets[0].wires for end in wire}
        self.assertIn(port, wire_ends)
        self.assertNotIn('(text "SYN_LINK"', self.sheets[0].text)

    def test_horizontal_hop_is_bridged_over_the_crossing_wire(self):
        sheet = self.sheets[0]
        gap = tuple(
            sorted((self.kicad_point((139.25, 65.0)),
                    self.kicad_point((140.75, 65.0))))
        )
        self.assertIn(gap, [tuple(sorted(wire)) for wire in sheet.wires])
        crossing = self.kicad_point((140.0, 65.0))
        through = [
            wire for wire in sheet.wires
            if _on_segment(crossing, *wire) and crossing not in wire
        ]
        self.assertEqual(len(through), 2)
        self.assertNotIn(crossing, sheet.junctions)

    def test_power_ports_keep_their_glyph(self):
        glyphs = Counter(
            (name, lib_id)
            for sheet in self.sheets
            for name, lib_id, _point in sheet.power
        )
        self.assertEqual(glyphs, Counter({
            ("GND", "power:GND"): 4,
            ("VSYN_5V0", "power:VCC"): 4,
        }))

    def test_page_name_comes_from_the_title(self):
        for page, expected in zip(
            self.summary["pages"], self.schematic.sheets
        ):
            self.assertEqual(
                page["worksheet"]["page_name"], expected.fields["title"]
            )


class AltiumPrintTests(_SyntheticSchematicChecks, unittest.TestCase):
    """Altium sheets at Altium's own sizes, printed in many ways.

    Printed smaller, they must convert as at full size but for their place.
    A full-size sheet stays where it was printed and is snapped to 0.05 mm; a
    rescaled one goes to the middle of its paper, the 1.27 mm grid of its
    wires onto KiCad's.
    """

    build = staticmethod(synthetic.altium_print_schematic)

    A4, A3, LETTER = (297.0, 210.0), (420.0, 297.0), (279.4, 215.9)
    # The sheet's corner on the A4 page it is printed on at full size, in mm.
    CORNER = (2.45, 8.48)
    # From where that comes out, (-0.09, 5.94), to where it does rescaled,
    # (2.54, 8.89), in hundredths of a millimetre like all places below.
    MOVED = (263, 295)
    # How far snapping to 0.05 mm and rounding can put two places apart.
    TOLERANCE = 6
    # What prints a driver rounded differ in, by their scale and its dpi: the
    # nets lost, those new, the counts of each sheet and how many strokes
    # more are left drawn on it.  Hairlines, of which no-ERC markers and the
    # outline of the port are drawn, are a step wide and the wires two or
    # more.
    ROUNDED = {
        (0.5, 300): ([], [], {}, (0, 0)),
        (0.5, 600): ([], [], {}, (0, 0)),
        (0.733, 300): ([], [], {}, (0, 0)),
        (0.733, 600): ([], [], {}, (0, 0)),
    }

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.full_size = {
            rcl: convert(cls.schematic, use_kicad_rcl=rcl)[1:]
            for rcl in (False, True)
        }

    def kicad_point(self, point) -> IntPoint:
        return super().kicad_point(
            [value + corner for value, corner in zip(point, self.CORNER)]
        )

    def assert_points(self, recovered, drawn):
        self.assert_near(recovered, [self.kicad_point(p) for p in drawn])

    def assert_near(self, places, expected, moved=(0, 0)):
        """The places, x and y in turns, are those expected, but moved."""
        self.assertEqual(len(places), len(expected))
        for place, other in zip(sorted(places), sorted(expected)):
            for value, other_value, offset in zip(
                place, other, itertools.cycle(moved)
            ):
                self.assertAlmostEqual(
                    value, other_value + offset, delta=self.TOLERANCE
                )

    def assert_wires_on_the_grid(self, sheet):
        self.assertEqual(
            [
                wire for wire in sheet.wires
                if any(value % 127 for end in wire for value in end)
            ],
            [],
        )

    def assert_strokes_left(self, sheet, full_sheet, more=0):
        """The sheet has so many strokes more that are only drawn."""
        strokes, full_strokes = (
            len(children(parse_sexpr(text), "polyline"))
            for text in (sheet.text, full_sheet.text)
        )
        self.assertEqual(strokes, full_strokes + more)

    def assert_scale(self, page, scale):
        if scale == 1:
            self.assertEqual(page["print_scale"], 1.0)
        else:
            self.assertAlmostEqual(page["print_scale"], scale, delta=0.002)

    def places(self, sheet):
        """Where everything that connects is on a sheet, by what it is."""
        found = {}

        def add(place, *key):
            found.setdefault(key, []).append(place)

        for point in sheet.junctions:
            add(point, "junction")
        for point in sheet.no_connects:
            add(point, "no-connect")
        for kind, name, point in sheet.labels:
            add(point, kind, name)
        for name, lib_id, point in sheet.power:
            add(point, lib_id, name)
        for reference, number, point in sheet.pins:
            if reference in self.schematic.unnumbered:
                number = "~"
            add(point, "pin", reference, number)
        for wire in sheet.wires:
            start, end = sorted(wire)
            add((*start, *end), "wire")
        return found

    @staticmethod
    def parts(sheet):
        """The symbols on a sheet but for the places of their pins."""
        return sorted(
            ({**symbol, "pins": sorted(symbol["pins"])}
             for symbol in sheet.symbols),
            key=lambda symbol: symbol["reference"],
        )

    def assert_converts_as_at_full_size(self, schematic, scales, rcl):
        _files, summary, sheets = convert(schematic, use_kicad_rcl=rcl)
        full_summary, full_sheets = self.full_size[rcl]
        self.assert_connectivity(sheets)
        for page, scale in zip(summary["pages"], scales, strict=True):
            self.assertEqual(page["paper"], "A4")
            self.assert_scale(page, scale)
            page["print_scale"] = 1.0
        # Sheet names, title-block fields, counts and parts of several units.
        self.assertEqual(summary, full_summary)
        for sheet, full_sheet, scale in zip(
            sheets, full_sheets, scales, strict=True
        ):
            self.assertIn('(paper "A4")', sheet.text)
            self.assertEqual(sheet.title_block, full_sheet.title_block)
            self.assertEqual(self.parts(sheet), self.parts(full_sheet))
            self.assertEqual(sheet.lib_pins, full_sheet.lib_pins)
            self.assert_strokes_left(sheet, full_sheet)
            places, full_places = self.places(sheet), self.places(full_sheet)
            if scale == 1:
                self.assertEqual(places, full_places)
                continue
            self.assertEqual(places.keys(), full_places.keys())
            for key, found in places.items():
                with self.subTest(sheet=sheet.file_name, place=key):
                    self.assert_near(found, full_places[key], self.MOVED)
            self.assert_wires_on_the_grid(sheet)

    def check_print(self, scales, **printed):
        schematic = synthetic.altium_print_schematic(scales, **printed)
        for rcl in (False, True):
            with self.subTest(scales=scales, rcl=rcl, **printed):
                self.assert_converts_as_at_full_size(schematic, scales, rcl)

    def test_prints_scaled_down_convert_as_at_full_size(self):
        for scale in (0.8, 0.733, 0.6, 0.5, 0.35):
            self.check_print((scale, scale))

    def test_prints_in_the_corners_of_the_page_convert_as_at_full_size(self):
        for page in (self.A4, self.LETTER):
            for align in itertools.product((0.0, 1.0), repeat=2):
                self.check_print((0.5, 0.5), page=page, align=align)

    def test_sheets_of_different_scales_convert_as_at_full_size(self):
        for scales in ((1.0, 0.5), (0.6, 0.733)):
            self.check_print(scales)

    def test_units_of_one_part_on_sheets_of_different_scales(self):
        for scales in ((1.0, 1.0), (1.0, 0.5), (0.6, 0.733)):
            schematic = synthetic.altium_print_schematic(scales)
            for rcl in (False, True):
                with self.subTest(scales=scales, rcl=rcl):
                    _files, summary, sheets = convert(
                        schematic, use_kicad_rcl=rcl
                    )
                    self.assertEqual(summary["multi_units"], {"U6": 2})
                    self.check_units(sheets)

    def check_units(self, sheets):
        (unit_a,), (unit_b,) = (
            [
                symbol for symbol in sheet.symbols
                if symbol["reference"] == "U6"
            ]
            for sheet in sheets
        )
        self.assertEqual((unit_a["unit"], unit_b["unit"]), (1, 2))
        self.assertEqual(sorted(unit_a["pins"]), ["1", "2", "3"])
        self.assertEqual(sorted(unit_b["pins"]), ["4", "5", "6"])
        self.assertEqual(unit_a["lib_id"], unit_b["lib_id"])
        (symbol_a,), (symbol_b,) = (
            [
                symbol
                for symbol in children(
                    child(parse_sexpr(sheet.text), "lib_symbols"), "symbol"
                )
                if symbol[1] == unit_a["lib_id"]
            ]
            for sheet in sheets
        )
        self.assertEqual(symbol_a, symbol_b)

    def test_other_prints_are_left_as_printed(self):
        for scale, printed in (
            (0.97, {}), (1.41, {"page": self.A3}), (0.5, {"border": False}),
        ):
            with self.subTest(scale=scale, **printed):
                _files, summary, _sheets = convert(
                    synthetic.altium_print_schematic((scale, scale), **printed)
                )
                for page in summary["pages"]:
                    self.assert_scale(page, 1.0)

    def differing_nets(self, sheets):
        """The nets, with their names, that are lost and those that are new."""
        unnumbered = self.schematic.unnumbered

        def counted(nets):
            return Counter(
                (tuple(sorted(net)), tuple(sorted(names)))
                for pins, names in nets.items()
                for net in synthetic.canonical_nets([pins], unnumbered)
            )

        drawn = counted({
            net: [self.schematic.net_names[net]]
            if net in self.schematic.net_names else []
            for net in self.schematic.nets
        })
        recovered = counted(netlist(sheets))
        return (
            sorted((drawn - recovered).elements()),
            sorted((recovered - drawn).elements()),
        )

    def test_prints_rounded_by_a_driver_differ_in_nothing_else(self):
        for (scale, dpi), (lost, new, counts, strokes) in (
            self.ROUNDED.items()
        ):
            schematic = synthetic.altium_print_schematic(
                (scale, scale), dpi=dpi
            )
            for rcl in (False, True):
                with self.subTest(scale=scale, dpi=dpi, rcl=rcl):
                    _files, summary, sheets = convert(
                        schematic, use_kicad_rcl=rcl
                    )
                    self.assertEqual(
                        self.differing_nets(sheets), (lost, new)
                    )
                    full_summary, full_sheets = self.full_size[rcl]
                    for page, full_page, sheet, full_sheet, more in zip(
                        summary["pages"], full_summary["pages"],
                        sheets, full_sheets, strokes, strict=True,
                    ):
                        self.assert_scale(page, scale)
                        page["print_scale"] = 1.0
                        self.assertEqual(page, {**full_page, **counts})
                        self.assert_wires_on_the_grid(sheet)
                        self.assert_strokes_left(sheet, full_sheet, more)

    def test_no_connects_of_coarsely_rounded_prints_are_in_place(self):
        _full_summary, full_sheets = self.full_size[False]
        for scale in (0.733, 0.5):
            _files, _summary, sheets = convert(
                synthetic.altium_print_schematic((scale, scale), dpi=300)
            )
            for sheet, full_sheet in zip(sheets, full_sheets, strict=True):
                with self.subTest(scale=scale, sheet=sheet.file_name):
                    self.assertEqual(len(sheet.no_connects), 1)
                    self.assert_near(sheet.no_connects,
                                     full_sheet.no_connects, self.MOVED)

    @staticmethod
    def drawings(**printed):
        """What is drawn on the first page of a print."""
        schematic = synthetic.altium_print_schematic(**printed)
        page = fitz.open(stream=schematic.pdf, filetype="pdf")[0]
        return page.get_drawings()

    def test_prints_have_the_size_and_the_place_asked_for(self):
        for page in (self.A4, self.LETTER):
            for align in itertools.product((0.0, 0.5, 1.0), repeat=2):
                with self.subTest(page=page, align=align):
                    border = max(
                        (drawing["rect"] for drawing in self.drawings(
                            scales=(0.5, 0.5), page=page, align=align
                        )),
                        key=lambda rect: rect.width,
                    )
                    for index, size in enumerate((146.05, 96.52)):
                        start = (page[index] - size) * align[index]
                        self.assertAlmostEqual(
                            border[index] / synthetic.MM, start, places=2
                        )
                        self.assertAlmostEqual(
                            border[index + 2] / synthetic.MM, start + size,
                            places=2,
                        )

    def test_rounded_prints_are_drawn_in_the_steps_of_the_driver(self):
        for scale, dpi in self.ROUNDED:
            with self.subTest(scale=scale, dpi=dpi):
                for drawing in self.drawings(scales=(scale, scale), dpi=dpi):
                    for value in (*drawing["rect"], drawing["width"] or 0.0):
                        steps = value * dpi / 72
                        self.assertAlmostEqual(steps, round(steps), places=2)

    def test_wire_ends_show_the_grid(self):
        for sheet in self.sheets:
            for values in zip(*(end for wire in sheet.wires for end in wire)):
                self.assertGreaterEqual(len(set(values)), 14)


def enlarge_pages(schematic, *sizes) -> bytes:
    """The schematic's PDF on larger pages, one size in mm for each page.

    The drawing keeps its scale and its place at the bottom right.
    """
    document = fitz.open(stream=schematic.pdf, filetype="pdf")
    for page, (width, height) in zip(document, sizes, strict=True):
        right, top = page.rect.width, height * synthetic.MM
        page.set_mediabox(
            fitz.Rect(right - width * synthetic.MM, 0, right, top)
        )
    return document.tobytes(no_new_id=True)


class SheetScaleTests(unittest.TestCase):
    """Altium sheets keep their scale on every paper, Capture's do not."""

    A4, A3, A2 = (297, 210), (420, 297), (594, 420)

    @classmethod
    def setUpClass(cls):
        cls.orcad = synthetic.orcad_schematic()
        cls.altium = synthetic.altium_schematic()

    @staticmethod
    def convert(pdf, **options):
        files, summary = pdf2kicad.convert_pdf_bytes(
            pdf, "board.pdf", **options
        )
        return summary, [
            read_sheet(page["sheet_file"], files[page["sheet_file"]])
            for page in summary["pages"]
        ]

    @staticmethod
    def placed(sheet, dx=0, dy=0):
        """What connects on a sheet, with its place moved by dx, dy mm."""

        def moved(point):
            return point[0] + 100 * dx, point[1] + 100 * dy

        return {
            "wires": [
                (moved(start), moved(end)) for start, end in sheet.wires
            ],
            "junctions": [moved(point) for point in sheet.junctions],
            "no_connects": [moved(point) for point in sheet.no_connects],
            "labels": [(*label, moved(at)) for *label, at in sheet.labels],
            "power": [(*power, moved(at)) for *power, at in sheet.power],
            "pins": [(*pin, moved(at)) for *pin, at in sheet.pins],
        }

    def test_full_size_altium_sheets_larger_than_a4_keep_their_scale(self):
        for rcl in (False, True):
            _summary, originals = self.convert(
                self.altium.pdf, use_kicad_rcl=rcl
            )
            for paper, (width, height) in (("A3", self.A3), ("A2", self.A2)):
                with self.subTest(paper=paper, rcl=rcl):
                    summary, sheets = self.convert(
                        enlarge_pages(self.altium, *[(width, height)] * 2),
                        use_kicad_rcl=rcl,
                    )
                    self.assertEqual(summary["paper"], paper)
                    for sheet, original in zip(sheets, originals, strict=True):
                        self.assertIn(f'(paper "{paper}")', sheet.text)
                        self.assertEqual(
                            self.placed(sheet),
                            self.placed(original, width - 297, height - 210),
                        )
                    self.assertEqual(netlist(sheets), netlist(originals))
                    # The border is drawn 10 mm short of the page's corner.
                    corner = f"(xy {width - 12.54:.2f} {height - 12.54:.2f})"
                    self.assertIn(corner, sheets[0].text)

    def test_altium_sheets_of_different_sizes_have_the_same_scale(self):
        _summary, originals = self.convert(self.altium.pdf)
        summary, sheets = self.convert(
            enlarge_pages(self.altium, self.A4, self.A3)
        )
        self.assertEqual(
            [page["paper"] for page in summary["pages"]], ["A4", "A3"]
        )
        self.assertEqual(self.placed(sheets[0]), self.placed(originals[0]))
        self.assertEqual(
            self.placed(sheets[1]), self.placed(originals[1], 123, 87)
        )

    def test_chosen_paper_does_not_scale_an_altium_sheet(self):
        for rcl in (False, True):
            _summary, originals = self.convert(
                self.altium.pdf, use_kicad_rcl=rcl
            )
            for paper in ("A4", "A3", "A2", "A1", "A0"):
                with self.subTest(paper=paper, rcl=rcl):
                    summary, sheets = self.convert(
                        self.altium.pdf, paper=paper, use_kicad_rcl=rcl
                    )
                    self.assertEqual(summary["paper"], paper)
                    self.assertEqual(
                        [sheet.text for sheet in sheets],
                        [
                            original.text.replace(
                                '(paper "A4")', f'(paper "{paper}")'
                            )
                            for original in originals
                        ],
                    )

    def test_chosen_paper_scales_an_orcad_sheet(self):
        for paper, scale in (("A4", 1), ("A3", 10 / 7), ("A2", 2)):
            with self.subTest(paper=paper):
                summary, sheets = self.convert(self.orcad.pdf, paper=paper)
                self.assertEqual(summary["paper"], paper)
                for sheet, expected in zip(
                    sheets, self.orcad.sheets, strict=True
                ):
                    self.assertEqual(
                        sorted(sheet.junctions),
                        sorted(
                            (_iu(x * scale - 2.54), _iu(y * scale - 2.54))
                            for x, y in expected.junctions
                        ),
                    )

    def test_chosen_paper_scales_an_altium_sheet_read_as_orcad(self):
        summary, sheets = self.convert(
            self.altium.pdf, paper="A3", flavor="orcad"
        )
        self.assertEqual(summary["flavor"], "orcad")
        # A stroke drawn from (70, 65) to (95, 65) mm.
        self.assertIn("(xy 97.46 90.32) (xy 133.17 90.32)", sheets[0].text)


def rewrite(schematic, *, cover=False, append=None, **metadata) -> bytes:
    """The schematic's PDF with other metadata and, if asked, more pages."""
    document = fitz.open(stream=schematic.pdf, filetype="pdf")
    if cover:
        page = document.new_page(0, width=842, height=595)
        page.draw_rect((30, 30, 812, 565), color=(0, 0, 0))
        page.insert_text((300, 280), "Synthetic Board", fontsize=24)
    if append is not None:
        document.insert_pdf(fitz.open(stream=append.pdf, filetype="pdf"))
    document.set_metadata({})  # what is not given would be kept
    document.set_metadata(metadata)
    return document.tobytes(no_new_id=True)


class FlavorDetectionTests(unittest.TestCase):
    """What automatic detection makes of PDFs whose metadata is gone."""

    @classmethod
    def setUpClass(cls):
        cls.orcad = synthetic.orcad_schematic()
        cls.altium = synthetic.altium_schematic()

    def assert_detected(self, pdf, flavor):
        """Detected as ``flavor``, with the output of the forced option."""
        detected = pdf2kicad.convert_pdf_bytes(pdf, "board.pdf")
        self.assertEqual(detected[1]["flavor"], flavor)
        for forced in ("orcad", "altium"):
            converted = pdf2kicad.convert_pdf_bytes(
                pdf, "board.pdf", flavor=forced
            )
            self.assertEqual(converted[1]["flavor"], forced)
            if forced == flavor:
                self.assertEqual(detected, converted)
        return detected[1]

    def test_rewriting_leaves_the_given_metadata_only(self):
        document = fitz.open(
            stream=rewrite(self.altium, producer="Example Print Driver 1.0"),
            filetype="pdf",
        )
        self.assertEqual(
            {key: value for key, value in document.metadata.items()
             if value and key != "format"},
            {"producer": "Example Print Driver 1.0"},
        )

    def test_altium_without_metadata(self):
        summary = self.assert_detected(rewrite(self.altium), "altium")
        self.assertEqual(
            [page["components"] for page in summary["pages"]], [4, 2]
        )

    def test_altium_behind_a_cover_page(self):
        summary = self.assert_detected(
            rewrite(self.altium, cover=True), "altium"
        )
        self.assertEqual(
            [page["components"] for page in summary["pages"]], [0, 4, 2]
        )

    def test_altium_printed_through_a_driver(self):
        self.assert_detected(
            rewrite(self.altium, producer="Example Print Driver 1.0"),
            "altium",
        )

    def test_orcad_without_metadata(self):
        for cover in (False, True):
            self.assert_detected(rewrite(self.orcad, cover=cover), "orcad")

    def test_orcad_printed_through_a_driver(self):
        self.assert_detected(
            rewrite(self.orcad, producer="Example Print Driver 1.0"),
            "orcad",
        )

    def test_mixed_document_without_metadata_stays_orcad(self):
        for first, second in (
            (self.altium, self.orcad), (self.orcad, self.altium)
        ):
            self.assert_detected(rewrite(first, append=second), "orcad")

    def test_metadata_naming_a_tool_decides(self):
        self.assert_detected(self.altium.pdf, "altium")
        self.assert_detected(self.orcad.pdf, "orcad")
        self.assert_detected(
            rewrite(self.altium, creator="OrCAD Capture"), "orcad"
        )
        self.assert_detected(
            rewrite(self.orcad, creator="Altium Designer"), "altium"
        )

    def test_pdf_that_is_no_schematic_keeps_the_default(self):
        document = fitz.open()
        page = document.new_page(width=842, height=595)
        # A chart in office-palette navy, maroon and light yellow.
        for x, color in ((100, (0, 0, 0.502)), (200, (0.502, 0, 0))):
            page.draw_line((x, 500), (x, 200), color=color)
        page.draw_rect((400, 100, 500, 150), fill=(1, 1, 0.5))
        self.assert_detected(document.tobytes(), "orcad")

    def test_pages_are_extracted_once(self):
        pdf = rewrite(self.altium, cover=True)
        with mock.patch.object(
            fitz.Page, "get_drawings", autospec=True,
            side_effect=fitz.Page.get_drawings,
        ) as extracted:
            pdf2kicad.convert_pdf_bytes(pdf, "board.pdf")
        self.assertEqual(extracted.call_count, 3)

    def dump(self, pdf, *flags):
        """The page flavors pdf_dump prints and the pages it extracted."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "board.pdf"
            path.write_bytes(pdf)
            stdout = io.StringIO()
            with mock.patch.object(
                fitz.Page, "get_drawings", autospec=True,
                side_effect=fitz.Page.get_drawings,
            ) as extracted, mock.patch.object(
                sys, "argv", ["pdf_dump", str(path), *flags]
            ), contextlib.redirect_stdout(stdout):
                pdf_dump.main()
        pages = json.loads(stdout.getvalue())["pages"]
        return (
            [page.get("flavor", "orcad") for page in pages],
            extracted.call_count,
        )

    def test_pdf_dump_gives_the_same_answer(self):
        altium = rewrite(self.altium, cover=True)
        orcad = rewrite(self.orcad, cover=True)
        for pdf, flavor in ((altium, "altium"), (orcad, "orcad")):
            for flags, pages in (([], 3), (["--page", "1"], 1),
                                 (["--page", "3"], 1)):
                with self.subTest(flavor=flavor, flags=flags):
                    flavors, extractions = self.dump(pdf, *flags)
                    self.assertEqual(flavors, [flavor] * pages)
                    self.assertLessEqual(extractions, 3)
        self.assertEqual(
            self.dump(altium, "--flavor", "orcad"), (["orcad"] * 3, 3)
        )

    def test_pdf_dump_reads_one_page_where_detection_needs_no_drawings(self):
        self.assertEqual(
            self.dump(self.altium.pdf, "--page", "2"), (["altium"], 1)
        )
        self.assertEqual(
            self.dump(rewrite(self.altium), "--page", "2",
                      "--flavor", "altium"),
            (["altium"], 1),
        )


if __name__ == "__main__":
    unittest.main()
