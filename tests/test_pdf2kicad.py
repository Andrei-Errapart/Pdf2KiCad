#!/usr/bin/env python3
# Copyright (C) 2026 Andrei Errapart
# SPDX-License-Identifier: GPL-2.0-or-later

import argparse
import copy
import dataclasses
import io
import itertools
import json
import math
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fitz  # PyMuPDF


TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))

import pdf2kicad  # noqa: E402
import pdf_dump  # noqa: E402
import synthetic_schematics as synthetic  # noqa: E402
import test_synthetic_schematics as synthetic_checks  # noqa: E402


def line(color, x1, y1, x2, y2):
    return {
        "color": color,
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
    }


def component(reference, pin_number="1"):
    return {
        "reference": reference,
        "value": "Example IC",
        "bbox": {"x0": 10.0, "y0": 10.0, "x1": 15.0, "y1": 15.0},
        "body_lines": [],
        "pins": [
            {
                "number": pin_number,
                "hot": {"x": 8.0, "y": 12.5},
                "other": {"x": 10.0, "y": 12.5},
                "length": 2.0,
            }
        ],
    }


class CoordinateTransformTests(unittest.TestCase):
    def test_capture_a2_print_transform(self):
        transform = pdf2kicad.coordinate_transform("A2")
        self.assertEqual(transform.xy(45.72, 41.91), (88.9, 81.28))

    def test_capture_a3_print_transform(self):
        transform = pdf2kicad.coordinate_transform("A3")
        self.assertEqual(transform.xy(53.34, 55.118), (73.66, 76.2))

    def test_altium_sheets_are_not_scaled_on_any_paper(self):
        for paper in ("A4", "A3", "A2", "A1", "A0"):
            with self.subTest(paper=paper):
                transform = pdf2kicad.coordinate_transform(paper, "altium")
                self.assertEqual(transform.paper, paper)
                self.assertEqual(transform.xy(53.34, 55.15), (50.8, 52.61))
                self.assertEqual(transform.xy(411.35, 290.7), (408.81, 288.16))
                self.assertEqual(transform.delta(7.62), 7.62)
                self.assertEqual(
                    transform.source(408.81, 288.16), (411.35, 290.7)
                )

    def test_orcad_sheets_keep_the_capture_print_factors(self):
        for paper, scale in (
            ("A4", 1), ("A3", 10 / 7), ("A2", 2), ("A1", 20 / 7), ("A0", 4)
        ):
            for flavor in ("orcad", None):
                with self.subTest(paper=paper, flavor=flavor):
                    self.assertEqual(
                        pdf2kicad.coordinate_transform(paper, flavor),
                        pdf2kicad.CoordinateTransform(
                            paper, scale, 2.54 / scale, 2.54 / scale
                        ),
                    )

    def test_paper_is_detected_from_title_block(self):
        page = {
            "width": 297.0,
            "height": 210.0,
            "texts": [{"text": "A3", "x": 270.0, "y": 190.0}],
        }
        self.assertEqual(pdf2kicad.detect_paper([page], "auto"), "A3")
        self.assertEqual(pdf2kicad.detect_paper([page], "A2"), "A2")

    def test_symbol_local_point_preserves_rounded_absolute_hotpoint(self):
        transform = pdf2kicad.coordinate_transform("A2")
        origin = (231.119, 13.6525)
        hotpoint = (227.33, 13.97)

        local_x, local_y = pdf2kicad._symbol_local_point(
            transform,
            origin,
            hotpoint,
        )
        origin_x, origin_y = transform.xy(*origin)

        self.assertEqual((local_x, local_y), (-7.58, -0.63))
        self.assertEqual(
            (
                round(origin_x + local_x, 2),
                round(origin_y - local_y, 2),
            ),
            transform.xy(*hotpoint),
        )


class PinLengthTests(unittest.TestCase):
    @staticmethod
    def named_two_pin_component():
        return {
            "reference": "U1",
            "value": "Example IC",
            "bbox": {
                "x0": 10.0,
                "y0": 10.0,
                "x1": 15.0,
                "y1": 15.0,
            },
            "body_lines": [],
            "pins": [
                {
                    "number": "1",
                    "name": "LEFT",
                    "hot": {"x": 8.0, "y": 11.5},
                    "other": {"x": 10.0, "y": 11.5},
                    "length": 2.0,
                },
                {
                    "number": "123",
                    "name": "RIGHT",
                    "hot": {"x": 17.0, "y": 13.5},
                    "other": {"x": 15.0, "y": 13.5},
                    "length": 2.0,
                },
            ],
        }

    def test_all_pins_fit_the_longest_visible_pin_number(self):
        rendered = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"elongated-pins"),
            pdf2kicad.coordinate_transform("A4"),
            self.named_two_pin_component(),
            "pdf2kicad:U1",
        )

        self.assertEqual(rendered.count("(length 5.08)"), 2)
        self.assertIn("(at -7.58 1.00 0)", rendered)
        self.assertIn("(at 7.58 -1.00 180)", rendered)

    def test_wire_endpoints_follow_elongated_pin_hotpoints(self):
        part = self.named_two_pin_component()
        relocation = pdf2kicad._pin_relocations(
            [part],
            pdf2kicad.coordinate_transform("A4"),
            {},
        )
        wire = {
            "start": {"x": 8.0, "y": 11.5},
            "end": {"x": 3.0, "y": 11.5},
        }

        relocated = pdf2kicad._wire_with_relocated_pins(
            wire,
            relocation,
        )

        self.assertEqual(relocated["start"], {"x": 4.92, "y": 11.5})
        self.assertEqual(relocated["end"], wire["end"])
        self.assertEqual(relocation.bridges, [])


class ComponentEnrichmentTests(unittest.TestCase):
    @staticmethod
    def passive(reference, value):
        return {
            "reference": reference,
            "value": value,
            "bbox": {
                "x0": 10.0,
                "y0": 10.0,
                "x1": 15.0,
                "y1": 15.0,
            },
            "body_lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 10.0, 15.0, 15.0)
            ],
            "pins": [
                {
                    "number": "1",
                    "hot": {"x": 8.0, "y": 12.5},
                    "other": {"x": 10.0, "y": 12.5},
                    "length": 2.0,
                },
                {
                    "number": "2",
                    "hot": {"x": 17.0, "y": 12.5},
                    "other": {"x": 15.0, "y": 12.5},
                    "length": 2.0,
                },
            ],
        }

    @staticmethod
    def enrich(part, *, footprints=False, rcl=False):
        pdf2kicad._enrich_component(
            part,
            pdf2kicad.coordinate_transform("A4"),
            infer_footprints=footprints,
            use_kicad_rcl=rcl,
        )

    def test_dnp_suffix_sets_native_component_options_and_cleans_value(self):
        for suffix in ("*DNP", " *DNP", "\t*DNP"):
            with self.subTest(suffix=repr(suffix)):
                part = self.passive("C412", f"47u/6.3V/1608{suffix}")
                self.enrich(part)

                rendered = pdf2kicad._component_instance(
                    pdf2kicad.UuidFactory(b"dnp"),
                    pdf2kicad.coordinate_transform("A4"),
                    part,
                    "pdf2kicad:C412",
                )

                self.assertEqual(part["value"], "47u/6.3V/1608")
                self.assertTrue(part["dnp"])
                self.assertIn("(in_bom no)", rendered)
                self.assertIn("(dnp yes)", rendered)
                self.assertIn('(property "Value" "47u/6.3V/1608"', rendered)
                self.assertNotIn("*DNP", rendered)

    def test_infers_two_terminal_passive_footprints_from_package_tokens(self):
        fixtures = [
            ("R1", "10K/0603", "Resistor_SMD:R_0603_1608Metric"),
            ("C1", "0.22u/16V/1608 *DNP", "Capacitor_SMD:C_0603_1608Metric"),
            ("L1", "4.7uH/2012", "Inductor_SMD:L_0805_2012Metric"),
            ("FB1", "120R/1005", "Inductor_SMD:L_0402_1005Metric"),
        ]

        for reference, value, footprint in fixtures:
            with self.subTest(reference=reference):
                part = self.passive(reference, value)
                self.enrich(part, footprints=True)
                self.assertEqual(part["footprint"], footprint)

    def test_footprint_inference_ignores_part_numbers_and_four_pin_filters(self):
        part_number = self.passive("R1", "ZRX0805-FT-R010Q")
        self.enrich(part_number, footprints=True)
        four_pin_filter = self.passive("FB2", "220R/0603")
        four_pin_filter["pins"].extend(copy.deepcopy(four_pin_filter["pins"]))
        self.enrich(four_pin_filter, footprints=True)

        self.assertNotIn("footprint", part_number)
        self.assertNotIn("footprint", four_pin_filter)

    def test_inferred_footprint_is_emitted_on_library_and_instance(self):
        part = self.passive("R1", "10K/0603")
        self.enrich(part, footprints=True)
        definition = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"footprint-definition"),
            pdf2kicad.coordinate_transform("A4"),
            part,
            "pdf2kicad:R1",
        )
        instance = pdf2kicad._component_instance(
            pdf2kicad.UuidFactory(b"footprint-instance"),
            pdf2kicad.coordinate_transform("A4"),
            part,
            "pdf2kicad:R1",
        )

        expected = '(property "Footprint" "Resistor_SMD:R_0603_1608Metric"'
        self.assertIn(expected, definition)
        self.assertIn(expected, instance)

    def test_kicad_rcl_loads_standard_device_library_symbols(self):
        fixtures = [
            ("R1", "10K", "R", "Device:R"),
            ("C1", "0.1u", "C", "Device:C"),
            ("L1", "10uH", "L", "Device:L"),
            ("FB1", "600R", "FB", "Device:FerriteBead"),
        ]

        for reference, value, kind, lib_id in fixtures:
            with self.subTest(reference=reference):
                part = self.passive(reference, value)
                self.enrich(part, rcl=True)
                definition = pdf2kicad._standard_passive_definition(kind)

                self.assertEqual(part["standard_lib_id"], lib_id)
                self.assertEqual(part["standard_angle"], 90)
                self.assertIn(f'(symbol "{lib_id}"', definition)
                self.assertIn("(at 0 3.81 270)", definition)
                self.assertIn("(at 0 -3.81 90)", definition)

    def test_kicad_rcl_shares_one_definition_per_device_symbol(self):
        parts = [
            self.passive("R1", "10K"),
            self.passive("R2", "22K"),
            self.passive("C1", "0.1u"),
        ]
        for part in parts:
            self.enrich(part, rcl=True)
        rendered = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"shared-passives"),
            {"lines": [], "rectangles": [], "curves": [], "texts": []},
            {
                "components": parts,
                "wires": [],
                "power_ports": [],
                "global_labels": [],
                "local_labels": [],
                "consumed_texts": set(),
                "semantic_lines": set(),
                "semantic_rectangles": set(),
                "semantic_curves": set(),
                "worksheet": None,
            },
            pdf2kicad.coordinate_transform("A4"),
            "Shared passives",
            False,
        )

        self.assertEqual(rendered.count('(symbol "Device:R"\n'), 1)
        self.assertEqual(rendered.count('(lib_id "Device:R")'), 2)
        self.assertEqual(rendered.count('(symbol "Device:C"\n'), 1)
        self.assertEqual(rendered.count('(lib_id "Device:C")'), 1)
        self.assertNotIn('(symbol "pdf2kicad:R', rendered)

    def test_kicad_rcl_moves_collinear_wires_to_stock_hotpoints(self):
        part = self.passive("R1", "10K")
        self.enrich(part, rcl=True)
        wires = [
            {
                "start": {"x": 8.0, "y": 12.5},
                "end": {"x": 3.0, "y": 12.5},
            },
            {
                "start": {"x": 17.0, "y": 12.5},
                "end": {"x": 22.0, "y": 12.5},
            },
        ]
        relocation = pdf2kicad._pin_relocations(
            [part],
            pdf2kicad.coordinate_transform("A4"),
            {},
            {"wires": wires},
        )

        relocated = [
            pdf2kicad._wire_with_relocated_pins(wire, relocation)
            for wire in wires
        ]
        self.assertEqual(relocated[0]["start"], {"x": 8.69, "y": 12.5})
        self.assertEqual(relocated[1]["start"], {"x": 16.31, "y": 12.5})
        self.assertEqual(relocation.bridges, [])

    def test_kicad_rcl_bridges_a_wire_that_cannot_follow_its_pin(self):
        part = self.passive("R1", "10K")
        self.enrich(part, rcl=True)
        wire = {
            "start": {"x": 8.0, "y": 12.5},
            "end": {"x": 8.0, "y": 5.0},
        }

        relocation = pdf2kicad._pin_relocations(
            [part],
            pdf2kicad.coordinate_transform("A4"),
            {},
            {"wires": [wire]},
        )

        self.assertEqual(
            pdf2kicad._wire_with_relocated_pins(wire, relocation),
            wire,
        )
        self.assertEqual(
            relocation.bridges,
            [{
                "start": {"x": 8.0, "y": 12.5},
                "end": {"x": 8.69, "y": 12.5},
            }],
        )

    def test_kicad_rcl_bridges_when_a_label_anchors_the_old_hotpoint(self):
        part = self.passive("R1", "10K")
        self.enrich(part, rcl=True)
        wire = {
            "start": {"x": 8.0, "y": 12.5},
            "end": {"x": 3.0, "y": 12.5},
        }

        relocation = pdf2kicad._pin_relocations(
            [part],
            pdf2kicad.coordinate_transform("A4"),
            {},
            {
                "wires": [wire],
                "local_labels": [{"point": (8.0, 12.5)}],
            },
        )

        relocated = pdf2kicad._wire_with_relocated_pins(wire, relocation)
        self.assertEqual(relocated["start"], {"x": 8.69, "y": 12.5})
        self.assertEqual(
            relocation.bridges,
            [{
                "start": {"x": 8.0, "y": 12.5},
                "end": {"x": 8.69, "y": 12.5},
            }],
        )
        self.assertEqual(
            pdf2kicad._relocated_point(
                (8.0, 12.5),
                relocation.object_moves,
            ),
            (8.0, 12.5),
        )

    def test_kicad_rcl_accepts_hotpoints_inside_the_stock_body_span(self):
        part = self.passive("R1", "10K")
        part["pins"][0].update({
            "hot": {"x": 11.5, "y": 12.5},
            "other": {"x": 12.0, "y": 12.5},
            "length": 0.5,
        })
        part["pins"][1].update({
            "hot": {"x": 13.5, "y": 12.5},
            "other": {"x": 13.0, "y": 12.5},
            "length": 0.5,
        })

        self.enrich(part, rcl=True)

        self.assertEqual(part["standard_passive"], "R")
        self.assertEqual(part["standard_hotpoints"]["1"], (8.69, 12.5))
        self.assertEqual(part["standard_hotpoints"]["2"], (16.31, 12.5))

    def test_kicad_rcl_suppresses_original_pin_to_pin_wire(self):
        part = self.passive("R1", "10K")
        self.enrich(part, rcl=True)
        wire = {
            "start": {"x": 8.0, "y": 12.5},
            "end": {"x": 17.0, "y": 12.5},
        }

        relocation = pdf2kicad._pin_relocations(
            [part],
            pdf2kicad.coordinate_transform("A4"),
            {},
            {"wires": [wire]},
        )

        self.assertIn(
            pdf2kicad._wire_key(wire),
            relocation.suppressed_wires,
        )

    def test_kicad_rcl_leaves_four_pin_inductors_unchanged(self):
        part = self.passive("L2", "COMMON_MODE")
        part["pins"].extend(copy.deepcopy(part["pins"]))
        self.enrich(part, rcl=True)

        self.assertNotIn("standard_passive", part)

    def test_kicad_rcl_leaves_nonstandard_pin_numbers_unchanged(self):
        part = self.passive("L3", "10uH")
        part["pins"][0]["number"] = "3"
        part["pins"][1]["number"] = "4"
        self.enrich(part, rcl=True)

        self.assertNotIn("standard_passive", part)

    def test_testpoint_uses_stock_connector_symbol_at_recovered_hotpoint(self):
        part = component("TP36")
        part["value"] = "TP_PAD"
        part["pins"][0].update({
            "hot": {"x": 12.5, "y": 18.0},
            "other": {"x": 12.5, "y": 15.0},
            "length": 3.0,
        })

        self.enrich(part)
        rendered = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"standard-testpoint"),
            {"lines": [], "rectangles": [], "curves": [], "texts": []},
            {
                "components": [part],
                "wires": [],
                "power_ports": [],
                "global_labels": [],
                "local_labels": [],
                "consumed_texts": set(),
                "semantic_lines": set(),
                "semantic_rectangles": set(),
                "semantic_curves": set(),
                "worksheet": None,
            },
            pdf2kicad.coordinate_transform("A4"),
            "Stock testpoint",
            False,
        )

        self.assertTrue(part["standard_testpoint"])
        self.assertEqual(part["standard_lib_id"], "Connector:TestPoint")
        self.assertEqual(part["standard_origin"], (12.5, 18.0))
        self.assertEqual(part["standard_angle"], 0)
        self.assertEqual(rendered.count('(symbol "Connector:TestPoint"\n'), 1)
        self.assertIn('(lib_id "Connector:TestPoint")', rendered)
        self.assertIn('(property "Value" "TP_PAD"', rendered)
        self.assertNotIn('(symbol "pdf2kicad:TP_PAD"', rendered)


def kicad_connections(sheet):
    """An emitted sheet's pins and net names, grouped as kicad-cli does.

    Wires, pins and power pins connect where their ends coincide; junctions
    and labels connect on the middle of a wire too.  The pins of a part are
    told apart by their place, so that swapped numbers do not matter.
    """
    groups = synthetic_checks._UnionFind()
    for start, end in sheet.wires:
        groups.union(start, end)
    labels = [(name, point) for _kind, name, point in sheet.labels]
    power = [(name, point) for name, _lib_id, point in sheet.power]
    for joint in sheet.junctions + [point for _name, point in labels]:
        for start, end in sheet.wires:
            if synthetic_checks._on_segment(joint, start, end):
                groups.union(start, joint)
    members = {
        (symbol["reference"], symbol["unit"], side): point
        for symbol in sheet.symbols
        for side, point in enumerate(sorted(symbol["pins"].values()))
    }
    for name, point in labels + power:
        groups.union(members.setdefault(("name", name), point), point)
    nets = {}
    for member, point in members.items():
        nets.setdefault(groups.find(point), set()).add(member)
    return {frozenset(net) for net in nets.values()}


class StandardPassiveConnectionTests(unittest.TestCase):
    """--kicad-rcl must connect exactly what is connected without it."""

    @staticmethod
    def part(reference, first, second, lengths=(1.0, 1.0)):
        """A two-pin part, from the free end of pin 1 to that of pin 2."""
        span = math.dist(first, second)
        inner = [
            tuple(
                round(a + (b - a) * length / span, 3)
                for a, b in zip(hot, other)
            )
            for hot, other, length in (
                (first, second, lengths[0]), (second, first, lengths[1])
            )
        ]
        xs, ys = zip(*inner)
        return {
            "reference": reference,
            "value": "1K",
            "bbox": {
                "x0": min(xs) - 0.5, "y0": min(ys) - 0.5,
                "x1": max(xs) + 0.5, "y1": max(ys) + 0.5,
            },
            "body_lines": [],
            "pins": [
                {
                    "number": number,
                    "hot": {"x": hot[0], "y": hot[1]},
                    "other": {"x": other[0], "y": other[1]},
                    "length": length,
                }
                for number, hot, other, length in zip(
                    "12", (first, second), inner, lengths
                )
            ],
        }

    @staticmethod
    def label(name, x, y):
        return {
            "name": name, "point": (x, y), "angle": 0, "kind": "global",
        }

    @staticmethod
    def power(name, x, y):
        return {"name": name, "point": (x, y), "angle": 0}

    @staticmethod
    def emit(parts, wires, *, rcl, paper="A4", **objects):
        transform = pdf2kicad.coordinate_transform(paper)
        semantic = {
            "components": copy.deepcopy(parts),
            "wires": wires,
            "power_ports": [],
            "global_labels": [],
            "local_labels": [],
            "consumed_texts": set(),
            "semantic_lines": set(),
            "semantic_rectangles": set(),
            "semantic_curves": set(),
            "worksheet": None,
            **objects,
        }
        for part in semantic["components"]:
            pdf2kicad._enrich_component(
                part, transform, infer_footprints=False, use_kicad_rcl=rcl
            )
        groups = pdf2kicad.detect_multi_units([semantic])
        pdf2kicad._undo_unfaithful_pin_lengths(semantic, transform, groups)
        if rcl:
            pdf2kicad._undo_unfaithful_passives(semantic, transform, groups)
        return synthetic_checks.read_sheet("sheet", pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"passives"),
            {"lines": [], "rectangles": [], "curves": [], "texts": []},
            semantic,
            transform,
            "Passives",
            False,
            groups,
        ))

    def assert_same_connections(self, parts, wires, kept=(), **options):
        """Compare with and without the option; return the sheet with it.

        ``kept`` names the parts which stay as they were recovered.
        """
        plain = self.emit(parts, wires, rcl=False, **options)
        sheet = self.emit(parts, wires, rcl=True, **options)
        self.assertEqual(
            sorted(
                symbol["reference"] for symbol in sheet.symbols
                if not symbol["lib_id"].startswith("Device:")
            ),
            sorted(kept),
        )
        self.assertEqual(kicad_connections(sheet), kicad_connections(plain))
        # That does not tell the numbers of a part's pins, which must stay too.
        numbered = LengthenedPinConnectionTests.connections
        self.assertEqual(numbered(sheet), numbered(plain))
        return sheet

    def test_pins_keep_their_numbers_in_every_orientation(self):
        # Where kicad-cli 10.0.8 has pin 1 of each Device symbol, by its angle.
        sides = {0: (0, -1), 90: (-1, 0), 180: (0, 1), 270: (1, 0)}
        for kind, lib_id in pdf2kicad.STANDARD_PASSIVE_LIB_IDS.items():
            reference = f"{kind}5"
            # Pins closer together than the stock symbol's, as far apart and
            # further apart.
            for reach in (1.25, 3.81, 5.08):
                for angle, (dx, dy) in sides.items():
                    first, second, end1, end2 = (
                        (round(60.0 + dx * d, 2), round(50.0 + dy * d, 2))
                        for d in (reach, -reach, 10.0, -10.0)
                    )
                    with self.subTest(lib_id, reach=reach, angle=angle):
                        sheet = self.assert_same_connections(
                            [self.part(reference, first, second)],
                            [wire(*first, *end1), wire(*second, *end2)],
                            global_labels=[self.label("NET_A", *end1),
                                           self.label("NET_B", *end2)],
                        )
                        self.assertEqual(synthetic_checks.netlist([sheet]), {
                            frozenset({(reference, "1")}): {"NET_A"},
                            frozenset({(reference, "2")}): {"NET_B"},
                        })
                        self.assertEqual(
                            re.findall(
                                r'\(lib_id "(Device:\w+)"\)\s+'
                                r"\(at \S+ \S+ (\d+)\)",
                                sheet.text,
                            ),
                            [(lib_id, str(angle))],
                        )

    def test_pins_meet_their_wires_for_every_span_and_orientation(self):
        spans = (2.5, 3.7, 3.75, 5.05, 5.1, 5.95, 7.6, 7.65, 10.15, 10.2,
                 13.85, 20.3)
        ways = ((1, 0), (-1, 0), (0, 1), (0, -1))
        for paper in ("A4", "A3", "A2"):
            for span in spans:
                for step, (dx, dy) in enumerate(ways):
                    length = round(span / pdf2kicad.PAPER_SCALES[paper], 3)
                    x, y = 70.05 + 0.05 * step, 60.1
                    along = [
                        (round(x + dx * d, 3), round(y + dy * d, 3))
                        for d in (-6.0, 0.0, length, length + 6.0)
                    ]
                    with self.subTest(paper=paper, span=span, way=(dx, dy)):
                        sheet = self.assert_same_connections(
                            [self.part("R5", along[1], along[2])],
                            [wire(*along[0], *along[1]),
                             wire(*along[2], *along[3])],
                            paper=paper,
                            global_labels=[self.label("NET_A", *along[0]),
                                           self.label("NET_B", *along[3])],
                        )
                        wire_ends = {end for w in sheet.wires for end in w}
                        for _reference, _number, pin in sheet.pins:
                            self.assertIn(pin, wire_ends)

    def test_pins_meet_wires_that_turn_at_the_pin(self):
        for span in (3.7, 5.05, 7.6, 7.65, 10.15):
            for upright in (False, True):
                points = [(50.0, 50.05), (50.0 + span, 50.05),
                          (50.0, 44.05), (50.0 + span, 56.05)]
                if upright:
                    points = [(y, x) for x, y in points]
                first, second, end1, end2 = points
                with self.subTest(span=span, upright=upright):
                    self.assert_same_connections(
                        [self.part("C7", first, second)],
                        [wire(*first, *end1), wire(*second, *end2)],
                        global_labels=[self.label("NET_A", *end1),
                                       self.label("NET_B", *end2)],
                    )

    def test_pins_of_unequal_length_meet_their_wires(self):
        # Without the option such pins are drawn out to fit their numbers.
        for span in (5.05, 7.65, 10.15):
            for lengths in ((0.6, 2.0), (2.0, 0.6)):
                bottom = round(50.0 + span, 3)
                with self.subTest(span=span, lengths=lengths):
                    self.assert_same_connections(
                        [self.part("L2", (60.0, 50.0), (60.0, bottom),
                                   lengths)],
                        [wire(60.0, 50.0, 60.0, 42.0),
                         wire(60.0, bottom, 60.0, bottom + 8.0)],
                        global_labels=[
                            self.label("NET_A", 60.0, 42.0),
                            self.label("NET_B", 60.0, bottom + 8.0),
                        ],
                    )

    def test_pins_one_step_out_of_line_meet_their_wires(self):
        self.assert_same_connections(
            [self.part("FB3", (50.0, 50.0), (60.15, 50.05))],
            [wire(50.0, 50.0, 44.0, 50.0), wire(60.15, 50.05, 70.0, 50.05)],
            global_labels=[
                self.label("NET_A", 44.0, 50.0),
                self.label("NET_B", 48.0, 50.0),
                self.label("NET_C", 70.0, 50.05),
                self.label("NET_D", 66.0, 50.05),
            ],
        )

    def test_power_ports_and_parts_on_a_pin_stay_connected(self):
        for span in (3.7, 5.05, 7.65, 10.15):
            top, middle, bottom = 40.0, 40.0 + span, 40.0 + 2 * span
            with self.subTest(span=span):
                self.assert_same_connections(
                    [self.part("R1", (50.0, top), (50.0, middle)),
                     self.part("C1", (50.0, middle), (50.0, bottom))],
                    [],
                    power_ports=[self.power("VDD", 50.0, top),
                                 self.power("GND", 50.0, bottom)],
                )

    def test_label_on_a_wire_square_to_the_pin_is_kept(self):
        # The span is a hair over the stock symbol's, so the pin moves by
        # less than a wire may be off; tilting the wire would lose the label.
        for kind in ("global_labels", "local_labels"):
            with self.subTest(kind):
                sheet = self.assert_same_connections(
                    [self.part("C9", (80.0, 50.0), (80.0, 57.65))],
                    [wire(74.0, 50.0, 80.0, 50.0),
                     wire(80.0, 50.0, 95.0, 50.0),
                     wire(80.0, 57.65, 80.0, 60.0)],
                    power_ports=[self.power("GND", 80.0, 60.0)],
                    **{kind: [self.label("RESET", 83.0, 50.0)]},
                )
                self.assertIn(
                    frozenset({("C9", 1, 0), ("name", "RESET")}),
                    kicad_connections(sheet),
                )

    def test_junction_on_a_wire_square_to_the_pin_is_kept(self):
        sheet = self.assert_same_connections(
            [self.part("C9", (80.0, 50.0), (80.0, 57.65)),
             self.part("R4", (86.0, 40.0), (86.0, 47.6))],
            [wire(74.0, 50.0, 80.0, 50.0), wire(80.0, 50.0, 95.0, 50.0),
             wire(86.0, 50.0, 86.0, 47.6)],
            junctions=[(86.0, 50.0)],
        )
        self.assertIn(
            frozenset({("C9", 1, 0), ("R4", 1, 1)}), kicad_connections(sheet)
        )

    def test_junction_on_the_pin_itself_moves_with_it(self):
        sheet = self.assert_same_connections(
            [self.part("C9", (80.0, 50.0), (80.0, 57.65))],
            [wire(74.0, 50.0, 80.0, 50.0), wire(80.0, 50.0, 95.0, 50.0)],
            junctions=[(80.0, 50.0)],
        )
        self.assertIn(sheet.junctions[0], sheet.symbols[0]["pins"].values())
        self.assertEqual(len(sheet.wires), 2)

    def test_connections_on_a_shortened_wire_are_kept(self):
        # The stock symbol is the longer one and covers the branch, the
        # label and the next wire piece, which all stand close to the pins.
        self.assert_same_connections(
            [self.part("R8", (50.0, 50.0), (53.7, 50.0)),
             self.part("R9", (48.8, 60.0), (48.8, 67.6))],
            [wire(50.0, 50.0, 40.0, 50.0), wire(48.8, 50.0, 48.8, 60.0),
             wire(53.7, 50.0, 54.5, 50.0), wire(54.5, 50.0, 65.0, 50.0)],
            junctions=[(48.8, 50.0)],
            global_labels=[
                self.label("NET_A", 40.0, 50.0),
                self.label("NET_B", 48.8, 67.6),
                self.label("NET_C", 54.2, 50.0),
                self.label("NET_D", 65.0, 50.0),
            ],
        )

    def test_wire_shorter_than_the_move_stays_connected(self):
        # Each pin moves past the corner its wire turns at.
        self.assert_same_connections(
            [self.part("R8", (50.0, 50.0), (53.7, 50.0))],
            [wire(50.0, 50.0, 49.0, 50.0), wire(49.0, 50.0, 49.0, 40.0),
             wire(53.7, 50.0, 54.7, 50.0), wire(54.7, 40.0, 54.7, 50.0),
             wire(54.7, 50.0, 54.7, 60.0)],
            junctions=[(54.7, 50.0)],
            global_labels=[
                self.label("NET_A", 49.0, 40.0),
                self.label("NET_B", 54.7, 40.0),
                self.label("NET_B", 54.7, 60.0),
            ],
        )

    def test_objects_emitted_at_the_pin_follow_it(self):
        # OrCAD coordinates are not snapped: what KiCad finds at one point
        # can lie some microns apart in the PDF.
        self.assert_same_connections(
            [self.part("R6", (50.0, 50.0), (60.0, 50.0))],
            [wire(50.003, 50.002, 40.0, 50.002),
             wire(60.002, 49.997, 60.002, 60.0)],
            power_ports=[self.power("VDD", 60.003, 50.0)],
            global_labels=[self.label("NET_A", 40.0, 50.002),
                           self.label("NET_B", 60.002, 60.0)],
        )
        self.assert_same_connections(
            [self.part("R6", (50.0, 50.0), (60.0, 50.0)),
             self.part("R7", (60.003, 50.0), (70.003, 50.0))],
            [],
        )
        sheet = self.assert_same_connections(
            [self.part("R6", (50.0, 50.0), (60.0, 50.0))],
            [],
            power_ports=[self.power("VDD", 60.003, 50.0)],
            no_connects=[(50.003, 50.0)],
        )
        self.assertIn(
            sheet.no_connects[0], sheet.symbols[0]["pins"].values()
        )

    def test_part_whose_stock_pin_would_reach_another_net_is_kept(self):
        # Two short parts in a row: their stock pins would meet halfway.
        parts = [
            self.part("R1", (50.0, 50.0), (55.08, 50.0)),
            self.part("R2", (57.62, 50.0), (62.7, 50.0)),
            self.part("R3", (50.0, 70.0), (55.08, 70.0)),
        ]
        wires = [
            wire(hot["x"], hot["y"], hot["x"], hot["y"] - 6.0)
            for part in parts
            for hot in (pin["hot"] for pin in part["pins"])
        ]
        self.assert_same_connections(
            parts,
            wires,
            kept=["R2"],
            global_labels=[
                self.label(f"NET_{index}", w["end"]["x"], w["end"]["y"])
                for index, w in enumerate(wires)
            ],
        )

    def test_part_whose_lead_would_cover_another_label_is_kept(self):
        self.assert_same_connections(
            [self.part("R1", (50.0, 50.0), (53.7, 50.0))],
            [wire(50.0, 50.0, 50.0, 40.0), wire(53.7, 50.0, 53.7, 40.0),
             wire(54.5, 45.0, 54.5, 50.0)],
            kept=["R1"],
            global_labels=[
                self.label("NET_A", 50.0, 40.0),
                self.label("NET_B", 53.7, 40.0),
                self.label("NET_C", 54.5, 50.0),
            ],
        )

    def test_part_whose_stock_pin_would_reach_a_power_port_is_kept(self):
        # Nothing on this page but the port is on GND.
        self.assert_same_connections(
            [self.part("R1", (50.0, 50.0), (55.08, 50.0))],
            [wire(50.0, 50.0, 50.0, 40.0), wire(55.08, 50.0, 55.08, 40.0)],
            kept=["R1"],
            power_ports=[self.power("GND", 56.35, 50.0)],
        )

    def test_units_of_a_resistor_array_are_kept(self):
        # The stock symbol has one unit only.
        self.assert_same_connections(
            [self.part("R5A", (50.0, 50.0), (60.0, 50.0)),
             self.part("R5B", (50.0, 60.0), (60.0, 60.0)),
             self.part("R6", (50.0, 70.0), (60.0, 70.0))],
            [wire(x, y, x + dx, y)
             for y in (50.0, 60.0, 70.0)
             for x, dx in ((50.0, -5.0), (60.0, 5.0))],
            kept=["R5", "R5"],
            global_labels=[
                self.label(f"NET_{y:.0f}_{x:.0f}", x, y)
                for y in (50.0, 60.0, 70.0) for x in (45.0, 65.0)
            ],
        )

    def test_wire_drawn_through_a_replaced_part_is_dropped(self):
        sheet = self.emit(
            [self.part("R1", (50.0, 50.0), (60.0, 50.0))],
            [wire(50.0, 50.0, 40.0, 50.0), wire(50.0, 50.0, 60.0, 50.0),
             wire(60.0, 50.0, 70.0, 50.0)],
            rcl=True,
            global_labels=[self.label("NET_A", 40.0, 50.0),
                           self.label("NET_B", 70.0, 50.0)],
        )

        self.assertEqual(sheet.symbols[0]["lib_id"], "Device:R")
        self.assertEqual(kicad_connections(sheet), {
            frozenset({("R1", 1, 0), ("name", "NET_A")}),
            frozenset({("R1", 1, 1), ("name", "NET_B")}),
        })

    def test_part_is_replaced_though_its_own_pins_would_lose_a_label(self):
        # Drawn out to fit its number, pin 1 would drag the end of a wire that
        # runs square to it.
        sheet = self.emit(
            [self.part("L2", (60.0, 50.0), (70.15, 50.0), (0.6, 2.0))],
            [wire(60.0, 50.0, 60.0, 40.0), wire(70.15, 50.0, 80.0, 50.0)],
            rcl=True,
            global_labels=[self.label("NET_A", 60.0, 45.0),
                           self.label("NET_B", 80.0, 50.0)],
        )

        self.assertEqual(sheet.symbols[0]["lib_id"], "Device:L")
        self.assertEqual(kicad_connections(sheet), {
            frozenset({("L2", 1, 0), ("name", "NET_A")}),
            frozenset({("L2", 1, 1), ("name", "NET_B")}),
        })

    @staticmethod
    def ic(x, y, pin_length):
        """An example IC, its pin 1 ending at (x, y) and 204 below it."""
        left = x + pin_length
        return {
            "reference": "U4",
            "value": "EXAMPLE",
            "bbox": {"x0": left, "y0": y - 2, "x1": left + 10, "y1": y + 6},
            "body_lines": [],
            "pins": [
                {
                    "number": number,
                    "name": name,
                    "hot": {"x": x, "y": pin_y},
                    "other": {"x": left, "y": pin_y},
                    "length": pin_length,
                }
                for number, name, pin_y in (
                    ("1", "IN", y), ("204", "EN", y + 4)
                )
            ],
        }

    def test_pin_drawn_out_at_a_pin_that_stays_keeps_it(self):
        # R3 is as long as the stock symbol, so its pins do not move; the
        # pin of U4 that touches one does, to make room for its number.
        sheet = self.assert_same_connections(
            [self.ic(58.0, 43.0, 2.0),
             self.part("R3", (58.0, 35.38), (58.0, 43.0))],
            [wire(58.0, 43.0, 52.0, 43.0)],
            kept=["U4"],
            global_labels=[self.label("NET_A", 52.0, 43.0)],
        )
        self.assertIn(
            frozenset({("U4", 1, 0), ("R3", 1, 1), ("name", "NET_A")}),
            kicad_connections(sheet),
        )

    def test_pin_of_a_part_that_stays_keeps_a_pin_that_moves(self):
        for x in (58.0, 58.003):
            with self.subTest(x=x):
                sheet = self.assert_same_connections(
                    [self.ic(58.0, 43.0, 6.0),
                     self.part("R3", (x, 32.85), (x, 43.0))],
                    [],
                    kept=["U4"],
                )
                self.assertIn(
                    frozenset({("U4", 1, 0), ("R3", 1, 1)}),
                    kicad_connections(sheet),
                )

    @staticmethod
    def draw_part(sheet, flavor, unit, reference, value, hot, span, upright):
        """Draw a two-pin part from its left or top pin end; a step is
        ``unit`` millimetres."""
        altium = flavor == "altium"
        body_color, pin_color = (
            (synthetic.ALTIUM_GRAPHIC, synthetic.BLACK)
            if altium else (synthetic.ORCAD_BODY, synthetic.ORCAD_PIN)
        )

        def point(along, across=0.0):
            dx, dy = (across, along) if upright else (along, across)
            return hot[0] + dx * unit, hot[1] + dy * unit

        inner, outer = span / 4, span * 3 / 4
        sheet.line(pin_color, *point(0), *point(inner))
        sheet.line(pin_color, *point(outer), *point(span))
        sheet.lines(body_color, [
            point(inner, -0.6), point(outer, -0.6), point(outer, 0.6),
            point(inner, 0.6), point(inner, -0.6),
        ])
        for text, way in ((reference, -1), (value, 1)):
            at = (
                point(span / 2 + 0.8 * way, 1.5) if upright
                else point(span / 2, 1.2 * way)
            )
            sheet.text_at(
                text, *at, 1.4 * unit,
                synthetic.ALTIUM_TEXT if altium else synthetic.BLACK,
                "tiro" if altium else "helv",
                align="left" if upright else "center",
                valign=(
                    "middle" if upright else "bottom" if way < 0 else "top"
                ),
            )

    @staticmethod
    def draw_wire(sheet, flavor, unit, name, points):
        """Draw a wire whose last, lying stretch carries a net label."""
        color, draw_label = (
            (synthetic.ALTIUM_WIRE, synthetic._altium_net_label)
            if flavor == "altium"
            else (synthetic.ORCAD_WIRE, synthetic._orcad_label)
        )
        sheet.lines(color, points)
        x = min(points[-2][0], points[-1][0])
        draw_label(sheet, name, x + 3 * unit, points[-1][1])

    def convert_drawing(self, document, flavor, paper="A4", rcl=True):
        files, summary = pdf2kicad.convert_pdf_bytes(
            document.tobytes(no_new_id=True), "passives.pdf",
            flavor=flavor, paper=paper, use_kicad_rcl=rcl,
        )
        (page,) = summary["pages"]
        sheet = synthetic_checks.read_sheet(
            page["sheet_file"], files[page["sheet_file"]]
        )
        self.assertEqual(
            page["standardized_passives"],
            sum(s["lib_id"].startswith("Device:") for s in sheet.symbols),
        )
        return sheet

    def assert_drawn_passives_stay_connected(
        self, flavor, unit, spans, paper="A4"
    ):
        """Draw a page of passives and compare its nets with the drawn ones.

        For every span, in steps, two parts lie and two stand; of each two,
        one has wires that leave its pins straight on and the other wires
        that leave them square.
        """
        document = fitz.open()
        sheet = synthetic._Sheet(document)
        nets = set()
        for index in range(4 * len(spans)):
            column, row = divmod(index, 4)
            upright, square = row >= 2, row % 2 == 1
            span = spans[column]
            x, y = (26 + 40 * column) * unit, (24 + 34 * row) * unit
            reference = f"{('R', 'C', 'L', 'FB')[index % 4]}{index + 1}"
            self.draw_part(sheet, flavor, unit, reference, f"{index + 1}K1",
                           (x, y), span, upright)
            for side, away in enumerate((-unit, unit)):
                pin = (x, y + side * span * unit) if upright else (
                    x + side * span * unit, y
                )
                way = -unit if upright else away
                points = [pin]
                if upright != square:
                    points.append((pin[0], pin[1] + 4 * away))
                points.append((pin[0] + 12 * way, points[-1][1]))
                name = f"SYN_{index + 1}{'AB'[side]}"
                self.draw_wire(sheet, flavor, unit, name, points)
                nets.add(frozenset({(reference, 1, side), ("name", name)}))
        for rcl in (False, True):
            converted = self.convert_drawing(document, flavor, paper, rcl)
            self.assertEqual(kicad_connections(converted), nets)
            self.assertEqual(
                {
                    symbol["lib_id"].startswith("Device:")
                    for symbol in converted.symbols
                },
                {rcl},
            )

    def test_drawn_altium_passives_stay_connected(self):
        # 0.05 mm is as fine as Altium coordinates are kept, so a 300 mil
        # part spans 7.6 or 7.65 mm, hardly ever the stock symbol's 7.62.
        self.assert_drawn_passives_stay_connected(
            "altium", 1.27, (4, 6, 8, 10)
        )

    def test_drawn_altium_passives_printed_scaled_down_stay_connected(self):
        self.assert_drawn_passives_stay_connected(
            "altium", 0.94, (4, 6, 8, 10, 12)
        )

    def test_drawn_orcad_passives_stay_connected(self):
        self.assert_drawn_passives_stay_connected(
            "orcad", 1.27, (4, 6, 8, 10)
        )
        self.assert_drawn_passives_stay_connected(
            "orcad", 0.889, (4, 6, 8, 10, 12), paper="A3"
        )

    def test_drawn_part_next_to_another_is_kept(self):
        # The stock pins of two 200 mil parts 100 mil apart would touch.
        document = fitz.open()
        sheet = synthetic._Sheet(document)
        unit = 1.27
        nets = set()
        for index, x in enumerate((50 * unit, 56 * unit)):
            reference = f"R{index + 1}"
            self.draw_part(sheet, "orcad", unit, reference, "1K1",
                           (x, 50 * unit), 4, False)
            for side in (0, 1):
                name = f"SYN_{index}{'AB'[side]}"
                pin = (x + 4 * side * unit, 50 * unit)
                bottom = pin[1] + (10 * index + 4 * side + 4) * unit
                self.draw_wire(sheet, "orcad", unit, name, [
                    pin, (pin[0], bottom), (pin[0] + 12 * unit, bottom),
                ])
                nets.add(frozenset({(reference, 1, side), ("name", name)}))

        converted = self.convert_drawing(document, "orcad")

        self.assertEqual(kicad_connections(converted), nets)
        self.assertEqual(
            sorted(symbol["lib_id"] for symbol in converted.symbols),
            ["Device:R", "pdf2kicad:1K1"],
        )


class CapacitorDrawing:
    """A drawn page of capacitors, and what it should look like in KiCad.

    ``strokes`` has the ends of all its strokes but pins and wires, ``nets``
    what its named wires connect, as ``kicad_connections`` gives it.
    """

    WAYS = {"left": (-1, 0), "up": (0, -1), "right": (1, 0), "down": (0, 1)}
    # Half the width of a plate and of the gap between two, and how far from
    # the middle the pins end.
    PLATE, GAP, PIN = 1.8, 0.5, 5.0
    # How thick the plates are that are drawn as boxes, and their fills.
    BOXES = {"hollow": (0.5, None), "filled": (0.5, True),
             "slim": (0.2, None), "solid": (0.2, True),
             "white": (0.5, "#ffffff")}

    def __init__(self, flavor):
        self.flavor = flavor
        self.altium = flavor == "altium"
        self.document = fitz.open()
        self.sheet = synthetic._Sheet(self.document)
        self.body, self.pin, self.wire, self.ink, self.font, self.width = (
            (synthetic.ALTIUM_GRAPHIC, synthetic.BLACK,
             synthetic.ALTIUM_WIRE, synthetic.ALTIUM_TEXT, "tiro", 0.254)
            if self.altium else
            (synthetic.ORCAD_BODY, synthetic.ORCAD_PIN,
             synthetic.ORCAD_WIRE, synthetic.BLACK, "helv", 0.15)
        )
        self.strokes, self.nets = [], set()

    def line(self, *points, color=None):
        self.sheet.lines(color or self.body, points, self.width)
        if color != self.wire:
            self.strokes += zip(points, points[1:])

    def text(self, value, x, y, color=None):
        self.sheet.text_at(value, x, y, 1.6, color or self.ink, self.font,
                           align="center", valign="middle")

    def plus(self, x, y, arm=0.4, color=None):
        self.line((x - arm, y), (x + arm, y), color=color)
        self.line((x, y - arm), (x, y + arm), color=color)

    def capacitor(self, reference, middle, way="right",
                  plates=("line", "line"), beside=5.5, wires=True):
        """Draw a capacitor and return its ``place(u, v)``.

        ``u`` runs from its middle the given way, where the first plate is,
        and ``v`` across.  The texts of an upright one are ``beside`` it.
        """
        dx, dy = self.WAYS[way]

        def place(u, v=0.0):
            return (round(middle[0] + dx * u - dy * v, 3),
                    round(middle[1] + dy * u + dx * v, 3))

        ends = [place(self.PIN), place(-self.PIN)]
        for side, plate, end in zip((1, -1), plates, ends):
            back = lead = self.plate(place, side, plate)
            # An Altium pin ends on a lead that is drawn as part of the body.
            if self.altium and abs(back) < 1.0:
                lead = side * 1.3
                self.line(place(lead), place(back))
            self.sheet.line(self.pin, *end, *place(lead), self.width)
            if not wires:
                continue
            points = [end, place(side * (self.PIN + 5.0))]
            if dy:
                points.append((points[-1][0] + 12.0, points[-1][1]))
            self.line(*points, color=self.wire)
            name = f"SYN_{reference}{'AB'[side < 0]}"
            label = (
                synthetic._altium_net_label if self.altium
                else synthetic._orcad_label
            )
            label(self.sheet, name,
                  min(x for x, _y in points[-2:]) + 1.0, points[-1][1])
            self.nets.add(frozenset({
                (reference, 1, sorted(ends).index(end)), ("name", name),
            }))
        for text, row in ((reference, -1), ("4u7", 1)):
            if dy:
                self.text(text, middle[0] + beside, middle[1] + 1.2 * row)
            else:
                self.text(text, middle[0], middle[1] + 4.0 * row)
        return place

    def plate(self, place, side, plate):
        """Draw a plate and return how far from the middle its back is."""
        near = back = side * self.GAP
        half = self.PLATE
        if plate in ("line", "short"):
            half /= 2 if plate == "short" else 1
            self.line(place(near, -half), place(near, half))
        elif plate == "bent":
            self.line(*(
                place(near + side * u, v)
                for u, v in ((0.6, -1.8), (0.2, -1.2), (0.0, -0.4),
                             (0.0, 0.4), (0.2, 1.2), (0.6, 1.8))
            ))
        elif plate == "curved":
            points = [place(near + side * u, v)
                      for u, v in ((0.6, -1.8), (-0.2, -0.6),
                                   (-0.2, 0.6), (0.6, 1.8))]
            shape = self.sheet.page.new_shape()
            shape.draw_bezier(*(self.sheet._point(*p) for p in points))
            shape.finish(color=synthetic._rgb(self.body), closePath=False,
                         width=self.sheet._length(self.width))
            shape.commit()
            self.strokes.append((points[0], points[-1]))
        else:
            thick, fill = self.BOXES[plate]
            back += side * thick
            corners = [place(u, v) for u, v in (
                (near, -half), (near, half), (back, half), (back, -half),
                (near, -half),
            )]
            self.line(*corners)
            if fill:
                # The edges of a fill are emitted once more.
                del self.strokes[-4:]
                fill = self.body if fill is True else fill
                if self.altium:
                    xs, ys = zip(*corners)
                    self.sheet.rect(min(xs), min(ys), max(xs), max(ys),
                                    fill=fill)
                else:
                    self.sheet.polygon(corners, None, fill, 0)
        return back

    def convert(self, rcl):
        files, summary = pdf2kicad.convert_pdf_bytes(
            self.document.tobytes(no_new_id=True), "capacitors.pdf",
            flavor=self.flavor, paper="A4", use_kicad_rcl=rcl,
        )
        (page,) = summary["pages"]
        return synthetic_checks.read_sheet(
            page["sheet_file"], files[page["sheet_file"]]
        )


class PolarizedCapacitorTests(unittest.TestCase):
    """--kicad-rcl leaves a capacitor that shows its polarity as drawn."""

    FLAVORS = ("orcad", "altium")
    REFERENCES = ["C1", "C2", "C3", "C4"]
    # Above the positive plate, on either side of the lead and so near that
    # a stroke touches the body; beside the pin, and where it meets its
    # wire; beside the plate's end.
    MARKS = ((1.4, 1.1), (1.4, -1.1), (1.0, 1.0), (3.5, 1.0), (4.5, 0.9),
             (0.5, 2.6))

    @staticmethod
    def drawn_strokes(sheet):
        """The ends of every stroke of the sheet and of the symbols on it."""
        root = synthetic_checks.parse_sexpr(sheet.text)
        children, child = synthetic_checks.children, synthetic_checks.child

        def ends(stroke, x=0.0, y=0.0, up=1):
            points = children(child(stroke, "pts"), "xy")
            return [
                (x + float(px), y + up * float(py))
                for _xy, px, py in (points[0], points[-1])
            ]

        strokes = [ends(stroke) for stroke in children(root, "polyline")]
        bodies = {
            symbol[1]: [stroke for unit in children(symbol, "symbol")
                        for stroke in children(unit, "polyline")]
            for symbol in children(child(root, "lib_symbols"), "symbol")
        }
        for symbol in children(root, "symbol"):
            x, y, _angle = synthetic_checks._at(symbol)
            strokes += [ends(stroke, x, y, -1)
                        for stroke in bodies[child(symbol, "lib_id")[1]]]
        return strokes

    def assert_drawn_once(self, drawing, sheet):
        """Every stroke of the drawing is on the sheet, at its place."""
        def same(drawn, emitted):
            # The sheet is moved by a step of the grid, and coordinates from
            # an Altium page are rounded to 0.05 mm.
            return all(
                abs(a - 2.54 - b) <= 0.06 for a, b in zip(drawn, emitted)
            )

        emitted = self.drawn_strokes(sheet)
        for start, end in drawing.strokes:
            places = [
                first for first, second in emitted
                if same(start, first) and same(end, second)
                or same(start, second) and same(end, first)
            ]
            self.assertEqual(len(places), 1, (start, end))

    def assert_kept(self, drawing, kept, replaced=()):
        """With --kicad-rcl only ``replaced`` get a stock symbol, no pin
        number and no net changes, and the rest looks as drawn."""
        sheets = [drawing.convert(rcl) for rcl in (False, True)]
        for sheet in sheets:
            self.assertEqual(kicad_connections(sheet), drawing.nets)
        symbols = [
            {symbol["reference"]: symbol for symbol in sheet.symbols}
            for sheet in sheets
        ]
        self.assertEqual(
            {reference for reference, symbol in symbols[1].items()
             if symbol["lib_id"].startswith("Device:")},
            set(replaced),
        )
        for reference in kept:
            self.assertEqual(symbols[0][reference]["pins"],
                             symbols[1][reference]["pins"])
        for sheet in sheets[:1] if replaced else sheets:
            self.assert_drawn_once(drawing, sheet)
        return sheets

    def four_ways(self, flavor, plates=("line", "line")):
        """A drawing of a capacitor each way, and their places."""
        drawing = CapacitorDrawing(flavor)
        return drawing, [
            drawing.capacitor(
                reference, (12.7 * (4 + 5 * index), 63.5), way, plates
            )
            for index, (reference, way) in enumerate(
                zip(self.REFERENCES, drawing.WAYS)
            )
        ]

    def test_plus_of_strokes_keeps_the_capacitor(self):
        for flavor, mark in itertools.product(self.FLAVORS, self.MARKS):
            with self.subTest(flavor=flavor, mark=mark):
                drawing, places = self.four_ways(flavor)
                for place in places:
                    drawing.plus(*place(*mark))
                self.assert_kept(drawing, self.REFERENCES)

    def test_strokes_of_a_plus_need_not_cross_in_their_middles(self):
        for flavor in self.FLAVORS:
            with self.subTest(flavor=flavor):
                drawing, places = self.four_ways(flavor)
                for place in places:
                    x, y = place(1.5, 1.2)
                    drawing.line((x - 0.4, y), (x + 0.4, y))
                    drawing.line((x + 0.1, y - 0.5), (x + 0.1, y + 0.3))
                self.assert_kept(drawing, self.REFERENCES)

    def test_plus_beside_a_rail_keeps_the_capacitor(self):
        # A wire on the pin's end is nearer than the pin.
        for flavor, kind in itertools.product(
            self.FLAVORS, ("strokes", "text")
        ):
            with self.subTest(flavor=flavor, kind=kind):
                drawing, places = self.four_ways(flavor)
                for place in places:
                    for side in (-6.0, 6.0):
                        drawing.line(place(5.0, side), place(5.0),
                                     color=drawing.wire)
                    if kind == "text":
                        drawing.text("+", *place(4.4, 1.0))
                    else:
                        drawing.plus(*place(4.4, 1.0))
                self.assert_kept(drawing, self.REFERENCES)

    def test_plus_beside_what_recovery_leaves_of_a_plate(self):
        # The ends of such a plate are no strokes of the symbol.
        drawing, places = self.four_ways("altium", ("solid", "solid"))
        for place in places:
            drawing.plus(*place(0.6, 2.6))
        self.assert_kept(drawing, self.REFERENCES)

    def test_plus_of_another_color_keeps_the_capacitor(self):
        # Black strokes of a millimetre or more are taken for Altium pins.
        for flavor, arm, color in itertools.product(
            self.FLAVORS, (0.4, 0.6), ("#000000", "#ff0000")
        ):
            with self.subTest(flavor=flavor, arm=arm, color=color):
                drawing, places = self.four_ways(flavor)
                for place in places:
                    drawing.plus(*place(2.3, 1.2), arm, color)
                self.assert_kept(drawing, self.REFERENCES)

    def test_plus_text_keeps_the_capacitor(self):
        # It names no net, not even where it stands on a wire.
        for flavor, mark, color in itertools.product(
            self.FLAVORS, self.MARKS, (None, "#800000")
        ):
            with self.subTest(flavor=flavor, mark=mark, color=color):
                drawing, places = self.four_ways(flavor)
                for place in places:
                    drawing.text("+", *place(*mark), color)
                for sheet in self.assert_kept(drawing, self.REFERENCES):
                    root = synthetic_checks.parse_sexpr(sheet.text)
                    drawn = [
                        synthetic_checks._at(text)[:2]
                        for text in synthetic_checks.children(root, "text")
                        if text[1] == "+"
                    ]
                    self.assertEqual(len(drawn), len(places))
                    for x, y in (place(*mark) for place in places):
                        self.assertLess(
                            min(math.dist((x - 2.54, y - 2.54), at)
                                for at in drawn),
                            1.5,
                        )

    def test_plus_text_is_no_value_of_another_part(self):
        for flavor in self.FLAVORS:
            with self.subTest(flavor=flavor):
                drawing = CapacitorDrawing(flavor)
                place = drawing.capacitor("C1", (63.5, 63.5), "up")
                drawing.text("+", *place(1.4, -1.1))
                (synthetic._altium_box if drawing.altium
                 else synthetic._orcad_box)(
                    drawing.sheet, "U1", "", (55.5, 62.5, 60.0, 72.5),
                    [("1", "OUT", (50.5, 67.0))],
                )
                for rcl in (False, True):
                    sheet = drawing.convert(rcl)
                    self.assertIn(("U1", "U"), {
                        (symbol["reference"], symbol["value"])
                        for symbol in sheet.symbols
                    })

    def test_plus_beside_another_passive_keeps_none(self):
        for flavor in self.FLAVORS:
            with self.subTest(flavor=flavor):
                drawing = CapacitorDrawing(flavor)
                place = drawing.capacitor("R1", (63.5, 63.5))
                drawing.plus(*place(1.4, 1.1))
                self.assert_kept(drawing, (), ("R1",))

    def test_curved_plate_keeps_the_capacitor(self):
        for flavor, curved in (
            ("orcad", "bent"), ("altium", "bent"), ("altium", "curved")
        ):
            for plates in (("line", curved), (curved, "line")):
                with self.subTest(flavor=flavor, plates=plates):
                    drawing, _places = self.four_ways(flavor, plates)
                    self.assert_kept(drawing, self.REFERENCES)

    def test_filled_plate_beside_a_hollow_one_keeps_the_capacitor(self):
        for flavor, plates in itertools.product(
            self.FLAVORS, (("hollow", "filled"), ("filled", "hollow"))
        ):
            with self.subTest(flavor=flavor, plates=plates):
                drawing, _places = self.four_ways(flavor, plates)
                self.assert_kept(drawing, self.REFERENCES)

    def test_capacitor_whose_plates_are_alike_is_replaced(self):
        for flavor, plate in itertools.product(self.FLAVORS, (
            "line", "bent", "curved", "hollow", "filled", "solid",
        )):
            if (flavor, plate) == ("orcad", "curved"):
                # It would have a single pin.
                continue
            with self.subTest(flavor=flavor, plate=plate):
                drawing, _places = self.four_ways(flavor, (plate, plate))
                self.assert_kept(drawing, (), self.REFERENCES)

    def test_capacitor_whose_plates_look_alike_is_replaced(self):
        for flavor, plates in (
            ("orcad", ("hollow", "white")), ("orcad", ("white", "hollow")),
            # The strokes of the hollow plate cover it.
            ("altium", ("slim", "solid")), ("altium", ("solid", "slim")),
            ("altium", ("line", "solid")), ("altium", ("solid", "line")),
        ):
            with self.subTest(flavor=flavor, plates=plates):
                drawing, _places = self.four_ways(flavor, plates)
                self.assert_kept(drawing, (), self.REFERENCES)

    def test_sloped_strokes_that_are_no_plate_keep_no_capacitor(self):
        # The arrow of a variable capacitor, and what touches a plate's end.
        for flavor, shape in itertools.product(self.FLAVORS, (
            [(-1.4, -1.6), (1.4, 1.6), (0.9, 1.5), (1.4, 1.6), (1.3, 1.1)],
            [(0.6, 1.8), (1.1, 1.2), (1.2, 0.4)],
        )):
            with self.subTest(flavor=flavor, shape=shape):
                drawing, places = self.four_ways(flavor)
                for place in places:
                    for start, end in zip(shape, shape[1:]):
                        drawing.sheet.line(drawing.body, *place(*start),
                                           *place(*end), drawing.width)
                self.assert_kept(drawing, (), self.REFERENCES)

    def check_neighbor(self, flavor, draw, kept=()):
        """Draw C1, whose upper plate ends at (65.3, 63.0), and what stands
        beside it; C1 is replaced."""
        drawing = CapacitorDrawing(flavor)
        drawing.capacitor("C1", (63.5, 63.5), "up", beside=-5.5, wires=False)
        draw(drawing)
        sheets = [drawing.convert(rcl) for rcl in (False, True)]
        self.assertEqual(*map(kicad_connections, sheets))
        self.assertEqual(
            {symbol["reference"] for symbol in sheets[1].symbols
             if symbol["lib_id"] == "Device:C"},
            {"C1"},
        )
        self.assertLessEqual(
            set(kept), {symbol["reference"] for symbol in sheets[1].symbols}
        )

    def test_plus_sign_of_a_neighbor_keeps_no_capacitor(self):
        def battery(drawing):
            place = drawing.capacitor("BT1", (67.6, 63.5), "up",
                                      ("line", "short"), wires=False)
            return place(1.3, -1.2)

        def capacitor(drawing):
            place = drawing.capacitor("C2", (67.6, 63.5), "up", wires=False)
            return place(1.3, -1.2)

        def box(drawing):
            (synthetic._altium_box if drawing.altium
             else synthetic._orcad_box)(
                drawing.sheet, "U1", "SYN", (66.0, 58.0, 76.0, 70.0),
                [("1", "OUT", (80.0, 64.0))],
            )
            return 66.7, 63.0

        def amplifier(drawing):
            # C1's lower pin is on the input.
            drawing.sheet.line(drawing.pin, 63.5, 68.5, 63.5, 69.7,
                               drawing.width)
            drawing.line((60.0, 69.7), (67.0, 69.7), (63.5, 76.0),
                         (60.0, 69.7))
            drawing.text("U1", 70.0, 72.0)
            return 64.0, 70.4

        def meter(drawing):
            drawing.sheet.circle(67.6, 63.0, 1.8, drawing.body,
                                 width=drawing.width)
            return 66.6, 63.0

        def wire(drawing):
            drawing.line((67.1, 50.0), (67.1, 76.0), color=drawing.wire)
            return 66.5, 63.0

        for flavor, (neighbor, kept), kind in itertools.product(
            self.FLAVORS,
            ((battery, ()), (capacitor, ("C2",)), (box, ("U1",)),
             (amplifier, ()), (meter, ()), (wire, ())),
            ("strokes", "text"),
        ):
            def draw(drawing):
                x, y = neighbor(drawing)
                if kind == "text":
                    drawing.text("+", x, y)
                else:
                    drawing.plus(x, y, 0.3)

            with self.subTest(flavor=flavor, kind=kind,
                              neighbor=neighbor.__name__):
                self.check_neighbor(flavor, draw, kept)

    def test_other_crossing_strokes_keep_no_capacitor(self):
        def junction(drawing):
            drawing.line((66.5, 50.0), (66.5, 63.0), (66.5, 76.0),
                         color=drawing.wire)
            drawing.line((66.5, 63.0), (80.0, 63.0), color=drawing.wire)
            drawing.plus(66.5, 63.0, color="#ff0000")

        def junction_on_pin(drawing):
            drawing.plus(63.5, 58.5, color="#ff0000")

        def no_connect(drawing):
            (synthetic._altium_no_erc if drawing.altium
             else synthetic._orcad_no_connect)(drawing.sheet, 66.5, 62.6)

        def crossing_wires(drawing):
            drawing.plus(64.7, 61.6, 0.6, color=drawing.wire)

        def far_plus(drawing):
            drawing.plus(66.7, 61.6)

        def large_plus(drawing):
            drawing.plus(66.3, 62.2, 2.2, color="#ff0000")

        def unlike_strokes(drawing):
            drawing.line((65.9, 62.6), (67.1, 62.6))
            drawing.line((66.5, 62.3), (66.5, 62.9))

        def tee(drawing):
            drawing.line((66.1, 62.6), (66.9, 62.6))
            drawing.line((66.5, 62.6), (66.5, 63.4))

        def small_tee(drawing):
            drawing.line((66.35, 62.6), (66.65, 62.6))
            drawing.line((66.5, 62.6), (66.5, 62.9))

        def tilted_plus(drawing):
            drawing.line((66.1, 62.5), (66.9, 62.7))
            drawing.line((66.6, 62.2), (66.4, 63.0))

        def two_colors(drawing):
            drawing.line((66.1, 62.6), (66.9, 62.6), color="#ff0000")
            drawing.line((66.5, 62.2), (66.5, 63.0), color="#008000")

        def minus(drawing):
            drawing.text("-", 66.5, 62.6)

        for flavor, draw in itertools.product(self.FLAVORS, (
            junction, junction_on_pin, no_connect, crossing_wires, far_plus,
            large_plus, unlike_strokes, tee, small_tee, tilted_plus,
            two_colors, minus,
        )):
            with self.subTest(flavor=flavor, drawn=draw.__name__):
                self.check_neighbor(flavor, draw)


class LengthenedPinConnectionTests(unittest.TestCase):
    """A pin drawn out to fit its number must connect as it was drawn."""

    # The pins of these parts are 2.54 mm long and have two-digit numbers,
    # for which they are drawn out by 1.27 mm.
    ADDED = 1.27
    WAYS = ((-1, 0), (1, 0), (0, -1), (0, 1))

    label = staticmethod(StandardPassiveConnectionTests.label)
    power = staticmethod(StandardPassiveConnectionTests.power)

    @staticmethod
    def ic(reference, pins, length=2.54):
        """An example IC; ``pins`` gives the free end of each pin and the way
        it points, by pin number."""
        inner = {
            number: (x - dx * length, y - dy * length)
            for number, (x, y, dx, dy) in pins.items()
        }
        xs, ys = zip(*inner.values())
        return {
            "reference": reference,
            "value": f"EXAMPLE-{reference}",
            "bbox": {
                "x0": min(xs) - 5, "y0": min(ys) - 5,
                "x1": max(xs) + 5, "y1": max(ys) + 5,
            },
            "body_lines": [],
            "pins": [
                {
                    "number": number,
                    "name": f"IO{number}",
                    "hot": {"x": x, "y": y},
                    "other": {"x": inner[number][0], "y": inner[number][1]},
                    "length": length,
                }
                for number, (x, y, _dx, _dy) in pins.items()
            ],
        }

    @staticmethod
    def along(way, distance, across=0.0):
        """A point that far from the end of pin 11 of ``two_pins``."""
        dx, dy = way
        return (
            round(80.0 + dx * distance - dy * across, 3),
            round(60.0 + dy * distance + dx * across, 3),
        )

    def pins(self, way, distance, numbers, back=False, apart=10.0):
        """The pins of an IC in a row, the first one at ``distance``."""
        dx, dy = (-way[0], -way[1]) if back else way
        return {
            number: (*self.along(way, distance, apart * index), dx, dy)
            for index, number in enumerate(numbers)
        }

    def two_pins(self, way):
        """An IC whose pins 11 and 12, 10 mm apart, point ``way``."""
        return self.ic("U3", self.pins(way, 0, ("11", "12")))

    def facing_pins(self, way, distance, length=2.54):
        """An IC whose pin 21 faces pin 11 of the other one."""
        return self.ic(
            "U4", self.pins(way, distance, ("21", "22"), True, 30.0), length
        )

    def two_wires(self, way):
        return [
            wire(*self.along(way, 0, across), *self.along(way, 12, across))
            for across in (0.0, 10.0)
        ]

    @staticmethod
    def connections(sheet):
        """As ``kicad_connections``, but with the pins of a part told apart
        by number, and with no-connects."""
        return kicad_connections(dataclasses.replace(
            sheet,
            symbols=[
                {**symbol, "reference": f"{symbol['reference']}.{number}",
                 "pins": {number: point}}
                for symbol in sheet.symbols
                for number, point in symbol["pins"].items()
            ],
            power=sheet.power + [
                (f"no-connect {index}", "", point)
                for index, point in enumerate(sheet.no_connects)
            ],
        ))

    def assert_connects_as_drawn(self, parts, wires, kept=(), **options):
        """Compare with the same page with no pin drawn out; return the sheet.

        ``kept`` names the pins of the ICs that must stay as long as drawn.
        """
        emit = StandardPassiveConnectionTests.emit
        for rcl in (True, False):
            with mock.patch.object(
                pdf2kicad, "_minimum_pin_length", return_value=0.0
            ):
                drawn = emit(parts, wires, rcl=rcl, **options)
            sheet = emit(parts, wires, rcl=rcl, **options)

            self.assertEqual(self.connections(sheet), self.connections(drawn))
            ends = {pin[:2]: pin[2] for pin in drawn.pins}
            self.assertEqual(
                {
                    f"{reference}.{number}"
                    for reference, number, end in sheet.pins
                    if reference.startswith("U")
                    and end == ends[reference, number]
                },
                set(kept),
            )
            for start, end in set(sheet.wires) - set(drawn.wires):
                self.assertIn(
                    0, (end[0] - start[0], end[1] - start[1]), "tilted wire"
                )
        return sheet

    def test_label_closer_than_the_added_length_stays_on_the_pins_net(self):
        transform = pdf2kicad.coordinate_transform("A4")
        for way in self.WAYS:
            for kind in ("global_labels", "local_labels"):
                with self.subTest(way=way, kind=kind):
                    points = [
                        self.along(way, 1.17), self.along(way, 0.4, 10),
                        self.along(way, 12, 10),
                    ]
                    sheet = self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        self.two_wires(way),
                        kept=["U3.11", "U3.12"],
                        **{kind: [
                            self.label(name, *point)
                            for name, point in zip(
                                ("NET_A", "NET_B", "NET_C"), points
                            )
                        ]},
                    )
                    self.assertEqual(
                        [point for _kind, _name, point in sheet.labels],
                        [
                            pdf2kicad._emitted_point(transform, point)
                            for point in points
                        ],
                    )

    def test_only_the_pin_with_a_close_label_stays_as_drawn(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.assert_connects_as_drawn(
                    [self.two_pins(way)],
                    self.two_wires(way),
                    kept=["U3.11"],
                    global_labels=[
                        self.label("NET_A", *self.along(way, 0.8)),
                        self.label("NET_B", *self.along(way, 2.0, 10)),
                    ],
                )

    def test_several_labels_on_one_wire_are_all_kept(self):
        for way in self.WAYS:
            for first, second, kept in (
                (0.4, 0.9, ["U3.11"]), (0.9, 6.0, ["U3.11"]),
                (6.0, 0.9, ["U3.11"]), (1.4, 6.0, []),
            ):
                with self.subTest(way=way, first=first, second=second):
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        self.two_wires(way),
                        kept=kept,
                        global_labels=[
                            self.label("NET_A", *self.along(way, first)),
                            self.label("NET_B", *self.along(way, second)),
                        ],
                    )

    def test_label_at_either_end_of_the_added_length_is_kept(self):
        for way in self.WAYS:
            for distance in (0.0, self.ADDED):
                with self.subTest(way=way, distance=distance):
                    sheet = self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        self.two_wires(way),
                        global_labels=[
                            self.label("NET_A", *self.along(way, distance)),
                        ],
                    )
                    self.assertIn(
                        sheet.labels[0][2], sheet.symbols[0]["pins"].values()
                    )

    def test_objects_at_the_end_of_a_pin_without_a_wire_follow_it(self):
        # OrCAD coordinates are not snapped: what KiCad finds at one point
        # can lie some microns apart in the PDF.
        for way in self.WAYS:
            for off in (0.0, 0.003):
                with self.subTest(way=way, off=off):
                    ends = [self.along(way, off), self.along(way, off, 10)]
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        [],
                        global_labels=[self.label("NET_A", *ends[0])],
                        power_ports=[self.power("VDD", *ends[1])],
                    )
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)], [], no_connects=ends
                    )

    def test_wire_emitted_at_the_pin_follows_it(self):
        for way in self.WAYS:
            for off, beside in ((0.003, 0.0), (-0.003, 0.0), (0.0, 0.003)):
                with self.subTest(way=way, off=off, beside=beside):
                    end = self.along(way, 12, beside)
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        [wire(*self.along(way, off, beside), *end)],
                        global_labels=[self.label("NET_A", *end)],
                    )

    def test_wire_square_to_the_pin_is_not_tilted(self):
        for way in self.WAYS:
            for distance in (0.5, 4.0, 6.0):
                with self.subTest(way=way, distance=distance):
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        [wire(*self.along(way, 0), *self.along(way, 0, -6)),
                         self.two_wires(way)[1]],
                        kept=["U3.11"],
                        global_labels=[
                            self.label("NET_A", *self.along(way, 0, -distance)),
                            self.label("NET_B", *self.along(way, 12, 10)),
                        ],
                    )

    def test_wire_square_to_pins_that_go_together_goes_with_them(self):
        for way in self.WAYS:
            rows = [self.along(way, 0, across) for across in (0, 10, 20, 30)]
            ends = [self.along(way, 9, across) for across in (0, 10, 20, 30)]
            wires = [
                wire(*rows[0], *rows[1]), wire(*rows[2], *rows[1]),
                wire(*rows[2], *ends[2]), wire(*rows[3], *ends[3]),
            ]
            for name, label, longer, kept in (
                ("", ends[2], 0, []),
                ("a label on a wire", self.along(way, 0, 4), 0,
                 ["U3.11", "U3.12", "U3.13"]),
                ("a label close to the last pin", self.along(way, 0.9, 20), 0,
                 ["U3.11", "U3.12", "U3.13"]),
                ("a longer pin", ends[2], 1, ["U3.11", "U3.12", "U3.13"]),
            ):
                with self.subTest(way=way, name=name):
                    pins = self.pins(way, 0, ("11", "12", "13", "14"))
                    part = self.ic("U3", pins)
                    last = part["pins"][2]
                    last["length"] += longer
                    last["other"]["x"] -= longer * way[0]
                    last["other"]["y"] -= longer * way[1]
                    self.assert_connects_as_drawn(
                        [part],
                        wires,
                        kept=kept,
                        junctions=[rows[2]],
                        global_labels=[self.label("NET_A", *label),
                                       self.label("NET_B", *ends[3])],
                    )

    def test_pin_where_two_wires_meet_is_kept(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                corner = self.along(way, 0)
                ends = [self.along(way, 9), self.along(way, 0, -6)]
                self.assert_connects_as_drawn(
                    [self.two_pins(way)],
                    [wire(*corner, *ends[0]), wire(*ends[1], *corner)],
                    kept=["U3.11"],
                    junctions=[corner],
                    global_labels=[
                        self.label("NET_A", *ends[0]),
                        self.label("NET_B", *ends[1]),
                    ],
                )

    def test_pin_that_ends_on_a_wire_is_kept(self):
        # Without a junction KiCad does not connect it, but it must not pass
        # the wire either.
        for way in self.WAYS:
            for junctions in ([self.along(way, 0)], []):
                with self.subTest(way=way, junctions=junctions):
                    end = self.along(way, 0, -6)
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        [wire(*end, *self.along(way, 0, 4))],
                        kept=["U3.11"],
                        junctions=junctions,
                        global_labels=[self.label("NET_A", *end)],
                    )

    def test_junction_at_the_pin_is_kept_though_a_pin_bypasses_it(self):
        # The pin's wire leads around to the end of another pin, which is on
        # the middle of the wire that the junction joins.
        for way in self.WAYS:
            with self.subTest(way=way):
                corners = [
                    self.along(way, 0), self.along(way, 5),
                    self.along(way, 5, -4), self.along(way, 0, -4),
                ]
                end = self.along(way, 0, -6)
                self.assert_connects_as_drawn(
                    [self.two_pins(way), self.ic("U4", {
                        "1": (*corners[-1], *way),
                        "2": (*self.along(way, 0, -20), *way),
                    })],
                    [wire(*end, *self.along(way, 0, 4))] + [
                        wire(*start, *stop)
                        for start, stop in zip(corners, corners[1:])
                    ],
                    kept=["U3.11", "U4.1", "U4.2"],
                    junctions=corners[:1],
                    global_labels=[self.label("NET_A", *end)],
                )

    def test_pin_drawn_out_to_the_end_of_the_wire_it_lies_on(self):
        # The wire starts on the pin, so that KiCad would not connect the
        # pin as drawn; drawn out, it ends where the wire does.
        for way in self.WAYS:
            with self.subTest(way=way):
                corner = self.along(way, self.ADDED)
                end = self.along(way, self.ADDED, -6)
                sheet = StandardPassiveConnectionTests.emit(
                    [self.two_pins(way)],
                    [wire(*self.along(way, -0.5), *corner),
                     wire(*corner, *end)],
                    rcl=False,
                    global_labels=[self.label("NET_A", *end)],
                )
                self.assertIn(
                    frozenset({("U3.11", 1, 0), ("name", "NET_A")}),
                    self.connections(sheet),
                )

    def test_branch_closer_than_the_added_length_is_kept(self):
        for way in self.WAYS:
            for distance, kept in (
                (0.9, ["U3.11"]), (self.ADDED, []), (1.9, []),
            ):
                with self.subTest(way=way, distance=distance):
                    branch = self.along(way, distance)
                    end = self.along(way, distance, -6)
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        [*self.two_wires(way), wire(*branch, *end)],
                        kept=kept,
                        junctions=[branch],
                        global_labels=[self.label("NET_A", *end)],
                    )

    def test_wire_shorter_than_the_added_length_stays_connected(self):
        # It goes on after a split, with a label the pin will pass, or
        # around a corner, or ends at a power port.
        for way in self.WAYS:
            end = self.along(way, 0.6)
            cases = {
                "split": ([wire(*end, *self.along(way, 9))], {
                    "global_labels": [
                        self.label("NET_A", *self.along(way, 1.0)),
                        self.label("NET_B", *self.along(way, 9.0)),
                    ],
                }),
                "corner": ([wire(*end, *self.along(way, 0.6, -5))], {
                    "global_labels": [
                        self.label("NET_A", *self.along(way, 0.6, -3)),
                    ],
                }),
                "port": ([], {"power_ports": [self.power("VDD", *end)]}),
            }
            for name, (wires, objects) in cases.items():
                with self.subTest(way=way, name=name):
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)],
                        [wire(*self.along(way, 0), *end), *wires],
                        **objects,
                    )

    def test_pin_is_kept_where_its_short_wire_would_cover_another_net(self):
        # Drawn out past the corner, the pin would take its wire back over
        # the end of another one.
        for way in self.WAYS:
            with self.subTest(way=way):
                end, other = self.along(way, 0.6), self.along(way, 1.0)
                self.assert_connects_as_drawn(
                    [self.two_pins(way)],
                    [wire(*self.along(way, 0), *end),
                     wire(*end, *self.along(way, 0.6, -5)),
                     wire(*other, *self.along(way, 1.0, 5))],
                    kept=["U3.11"],
                    global_labels=[
                        self.label("NET_A", *self.along(way, 0.6, -5)),
                        self.label("NET_B", *other),
                    ],
                )

    def test_pin_is_not_drawn_out_to_another_net(self):
        for way in self.WAYS:
            end = self.along(way, self.ADDED)
            passing = wire(*self.along(way, self.ADDED, -4),
                           *self.along(way, self.ADDED, 4))
            cases = {
                "wire end": ([wire(*end, *self.along(way, 9))], {}),
                "wire": ([passing], {}),
                "slanted wire": ([wire(*self.along(way, self.ADDED - 3, -3),
                                       *self.along(way, self.ADDED + 3, 3))],
                                 {}),
                "junction": ([passing], {"junctions": [end]}),
                "label": ([], {"global_labels": [self.label("NET_A", *end)]}),
                "port": ([], {"power_ports": [self.power("GND", *end)]}),
                "no-connect": ([], {"no_connects": [end]}),
            }
            for name, (wires, objects) in cases.items():
                with self.subTest(way=way, name=name):
                    self.assert_connects_as_drawn(
                        [self.two_pins(way)], wires, kept=["U3.11"], **objects
                    )

    def test_pin_is_not_drawn_out_to_a_pin(self):
        for way in self.WAYS:
            for distance, length, kept in (
                # Drawn out, both would end half-way.
                (2 * self.ADDED, 2.54, ["U4.21"]),
                # The other pin is long enough as it is.
                (self.ADDED, 5.08, ["U3.11", "U4.21", "U4.22"]),
            ):
                with self.subTest(way=way, distance=distance):
                    self.assert_connects_as_drawn(
                        [self.two_pins(way),
                         self.facing_pins(way, distance, length)],
                        [],
                        kept=kept,
                    )

    def test_pins_end_to_end_stay_connected(self):
        for way in self.WAYS:
            end = self.along(way, 0, -6)
            for wires, labels, kept in (
                ([], [], []),
                ([wire(*self.along(way, 0), *end)],
                 [self.label("NET_A", *end)], ["U3.11", "U4.21"]),
            ):
                with self.subTest(way=way, wires=len(wires)):
                    self.assert_connects_as_drawn(
                        [self.two_pins(way), self.facing_pins(way, 0)],
                        wires,
                        kept=kept,
                        global_labels=labels,
                    )

    def test_pins_that_meet_at_a_right_angle_are_kept(self):
        # A wire between their ends would lie slanted.
        for way in self.WAYS:
            across = (-way[1], way[0])
            with self.subTest(way=way):
                self.assert_connects_as_drawn(
                    [self.two_pins(way), self.ic("U4", {
                        "21": (*self.along(way, 0), *across),
                        "22": (*self.along(way, 30), *across),
                    })],
                    [],
                    kept=["U3.11", "U4.21"],
                )

    def test_pin_is_drawn_out_from_a_pin_that_stays(self):
        # What is at that pin stays, and a wire joins the two pins' ends.
        for way in self.WAYS:
            with self.subTest(way=way):
                end = self.along(way, 0, -6)
                self.assert_connects_as_drawn(
                    [self.two_pins(way), self.facing_pins(way, 0, 5.08)],
                    [wire(*end, *self.along(way, 0, 4))],
                    kept=["U4.21", "U4.22"],
                    junctions=[self.along(way, 0)],
                    global_labels=[self.label("NET_A", *end)],
                )

    def test_pins_that_face_each_other_on_a_short_wire_stay_connected(self):
        # Drawn out, each reaches past the middle of the wire.
        for way in self.WAYS:
            for distance, kept in (
                (None, []), (0.5, ["U3.11"]), (1.0, ["U3.11", "U4.21"]),
            ):
                with self.subTest(way=way, distance=distance):
                    self.assert_connects_as_drawn(
                        [self.two_pins(way), self.facing_pins(way, 2.0)],
                        [wire(*self.along(way, 0), *self.along(way, 2.0))],
                        kept=kept,
                        global_labels=[] if distance is None else [
                            self.label("NET_A", *self.along(way, distance)),
                        ],
                    )

    def test_pin_wired_to_a_replaced_passive_stays_as_drawn(self):
        self.assert_connects_as_drawn(
            [self.two_pins((-1, 0)),
             StandardPassiveConnectionTests.part(
                 "R5", (74.0, 60.0), (64.0, 60.0)
             )],
            [wire(80.0, 60.0, 74.0, 60.0), wire(64.0, 60.0, 60.0, 60.0)],
            kept=["U3.11"],
            global_labels=[self.label("NET_A", 79.1, 60.0),
                           self.label("NET_B", 60.0, 60.0)],
        )

    def test_passive_with_a_label_close_to_a_short_pin_is_replaced(self):
        # Without the option the pin would be drawn out to fit its number.
        for rcl in (False, True):
            with self.subTest(rcl=rcl):
                sheet = StandardPassiveConnectionTests.emit(
                    [StandardPassiveConnectionTests.part(
                        "L2", (60.0, 50.0), (70.15, 50.0), (1.5, 2.6)
                    )],
                    [wire(60.0, 50.0, 50.0, 50.0),
                     wire(70.15, 50.0, 80.0, 50.0)],
                    rcl=rcl,
                    global_labels=[self.label("NET_A", 59.5, 50.0),
                                   self.label("NET_B", 80.0, 50.0)],
                )
                self.assertEqual(
                    sheet.symbols[0]["lib_id"] == "Device:L", rcl
                )
                self.assertEqual(self.connections(sheet), {
                    frozenset({("L2.1", 1, 0), ("name", "NET_A")}),
                    frozenset({("L2.2", 1, 0), ("name", "NET_B")}),
                })

    def test_passives_left_as_recovered_keep_a_label_close_to_a_pin(self):
        # The stock symbol of R1 would cover another label, and R5 has units.
        # Pins as unequal as these are drawn out.
        part = StandardPassiveConnectionTests.part
        for rcl in (False, True):
            with self.subTest(rcl=rcl):
                sheet = StandardPassiveConnectionTests.emit(
                    [part("R1", (50.0, 50.0), (53.7, 50.0), (0.6, 1.4)),
                     part("R5A", (50.0, 60.0), (60.0, 60.0), (0.6, 2.0)),
                     part("R5B", (50.0, 70.0), (60.0, 70.0), (0.6, 2.0))],
                    [wire(50.0, 50.0, 40.0, 50.0),
                     wire(53.7, 50.0, 53.7, 40.0),
                     wire(54.5, 45.0, 54.5, 50.0),
                     wire(50.0, 60.0, 40.0, 60.0),
                     wire(50.0, 70.0, 40.0, 70.0)],
                    rcl=rcl,
                    global_labels=[
                        self.label("NET_A", 49.0, 50.0),
                        self.label("NET_B", 54.5, 50.0),
                        self.label("NET_C", 49.0, 60.0),
                        self.label("NET_D", 49.0, 70.0),
                    ],
                )
                self.assertFalse([
                    symbol for symbol in sheet.symbols
                    if symbol["lib_id"].startswith("Device:")
                ])
                connections = self.connections(sheet)
                for reference, unit, name in (
                    ("R1.1", 1, "NET_A"), ("R5.1", 1, "NET_C"),
                    ("R5.1", 2, "NET_D"),
                ):
                    self.assertIn(
                        frozenset({(reference, unit, 0), ("name", name)}),
                        connections,
                    )

    def test_drawn_units_have_the_same_pins_on_every_page(self):
        # A library symbol is written whole on every page that has a unit of
        # it, and what is on each page decides how long its unit's pins are.
        unit = 1.27
        # Where the label of a pin's wire starts, in steps from the pin.
        labels = {
            "A": {"11": 0.5, "12": 4, "13": 4},
            "B": {"14": 4, "15": 0.75, "16": 0.5},
        }
        for flavor, draw_box, draw_label, color in (
            ("altium", synthetic._altium_box, synthetic._altium_net_label,
             synthetic.ALTIUM_WIRE),
            ("orcad", synthetic._orcad_box, synthetic._orcad_label,
             synthetic.ORCAD_WIRE),
        ):
            document = fitz.open()
            for suffix, offsets in labels.items():
                sheet = synthetic._Sheet(document)
                ends = {
                    number: (58 * unit, (42 + 6 * row) * unit)
                    for row, number in enumerate(offsets)
                }
                draw_box(
                    sheet, f"U7{suffix}", "SYN-TWIN",
                    (40 * unit, 38 * unit, 56 * unit, 58 * unit),
                    [(number, f"IO{number}", ends[number])
                     for number in offsets],
                )
                for number, (x, y) in ends.items():
                    sheet.line(color, x, y, x + 14 * unit, y)
                    draw_label(sheet, f"SYN_{number}",
                               x + offsets[number] * unit, y)
            for rcl in (False, True):
                with self.subTest(flavor=flavor, rcl=rcl):
                    files, summary = pdf2kicad.convert_pdf_bytes(
                        document.tobytes(no_new_id=True), "units.pdf",
                        flavor=flavor, paper="A4", use_kicad_rcl=rcl,
                    )
                    self.assertEqual(summary["multi_units"], {"U7": 2})
                    definitions = set()
                    for page, (suffix, offsets) in zip(
                        summary["pages"], labels.items()
                    ):
                        text = files[page["sheet_file"]]
                        self.assertEqual(
                            self.connections(
                                synthetic_checks.read_sheet("sheet", text)
                            ),
                            {
                                frozenset({
                                    (f"U7.{number}", "-AB".index(suffix), 0),
                                    ("name", f"SYN_{number}"),
                                })
                                for number in offsets
                            },
                        )
                        definitions.add(text[
                            text.index("\t(lib_symbols\n"):
                            text.index("\t(wire\n")
                        ])
                    (definition,) = definitions
                    self.assertEqual(
                        [
                            length == "3.81" for length in
                            re.findall(r"\(length (.*?)\)", definition)
                        ],
                        [False, True, True, True, False, False],
                    )


class SheetNamingTests(unittest.TestCase):
    @staticmethod
    def heading(value, x=0.0, y=10.0, size=4.0, color="#008000", angle=0):
        return {
            "text": value,
            "color": color,
            "x": x,
            "y": y,
            "size": size,
            "angle": angle,
        }

    @classmethod
    def page(cls, number, *headings, components=None, wires=None):
        return {
            "texts": [
                heading
                if isinstance(heading, dict)
                else cls.heading(heading, x=float(index * 20))
                for index, heading in enumerate(headings)
            ],
            "decoded": {
                "components": components or [],
                "wires": wires or [],
                "worksheet": {
                    "fields": {
                        "sheet": str(number),
                        "sheet_count": "18",
                    },
                },
            },
        }

    def test_visible_headings_become_numbered_sheet_names(self):
        pages = [
            # The first page has no objects, so it is the notes page
            # whatever its heading says.
            self.page(1, "Widget Overview"),
            self.page(2, "Power Input", components=[component("R1")]),
            self.page(11, "Motor Drive", components=[component("R2")]),
        ]
        # The page number is zero-padded to the width of the sheet count.
        for page in pages:
            page["decoded"]["worksheet"]["fields"]["sheet_count"] = "120"

        self.assertEqual(
            pdf2kicad.detect_sheet_names(pages),
            ["001_NOTE", "002_Power_Input", "011_Motor_Drive"],
        )

    def test_heading_punctuation_collapses_to_single_underscores(self):
        page = self.page(
            4,
            "  Fan-Out  /  Level Shift & Mux (v2.1)  ",
            components=[component("R1")],
        )

        self.assertEqual(
            pdf2kicad.detect_sheet_names([page]),
            ["04_Fan-Out_Level_Shift_Mux_v2.1"],
        )

    def test_large_green_headings_join_in_reading_order(self):
        page = self.page(
            3,
            self.heading("Mux", x=60.0, y=10.0),
            self.heading("Level Shift", x=10.0, y=30.0),
            self.heading("Fan Out", x=10.0, y=10.0),
            # A repeated heading on the same page contributes once.
            self.heading("Fan Out", x=60.0, y=30.0),
            # Neither small, black nor rotated text is a heading.
            self.heading("Footnote", x=0.0, y=5.0, size=2.0),
            self.heading("Body Text", x=0.0, y=0.0, color="#000000"),
            self.heading("Margin Tag", x=0.0, y=1.0, angle=90),
            components=[component("R1")],
        )

        self.assertEqual(
            pdf2kicad.detect_sheet_names([page]),
            ["03_Fan_Out_Mux_Level_Shift"],
        )

    def test_repeated_headings_are_numbered_by_occurrence(self):
        pages = [
            self.page(13, "Power Rails", components=[component("R1")]),
            self.page(14, "Power Rails", components=[component("R2")]),
            # Pages without a heading share the generic name unnumbered.
            self.page(15, components=[component("R3")]),
            self.page(16, components=[component("R4")]),
        ]

        self.assertEqual(
            pdf2kicad.detect_sheet_names(pages),
            [
                "13_Power_Rails1",
                "14_Power_Rails2",
                "15_Page",
                "16_Page",
            ],
        )

    def test_source_page_name_is_sanitized_behind_the_page_number(self):
        page = self.page(7, components=[component("R1")])
        page["decoded"]["worksheet"]["fields"]["page_name"] = (
            "07 Motor / Fan Drive"
        )

        self.assertEqual(
            pdf2kicad.detect_sheet_names([page]),
            ["07_Motor_Fan_Drive"],
        )


class WorksheetTests(unittest.TestCase):
    @staticmethod
    def text(value, x, y, x1, y1):
        return {
            "text": value,
            "color": "#000000",
            "x": x,
            "y": y,
            "x1": x1,
            "y1": y1,
            "size": 1.0,
            "angle": 0,
        }

    @staticmethod
    def rectangle(x0, y0, x1, y1):
        return {
            "x0": x0,
            "y0": y0,
            "x1": x1,
            "y1": y1,
            "color": "#000000",
            "fill": None,
            "width": 0.1,
        }

    @staticmethod
    def page_record(paper, frame, title_block):
        return {
            "transform": pdf2kicad.coordinate_transform(paper),
            "semantic": {
                "worksheet": {
                    "frame": frame,
                    "title_block": title_block,
                },
            },
        }

    def test_source_worksheet_generates_default_kicad_style_at_page_edge(self):
        records = [
            self.page_record(
                "A2",
                {"x0": 1.27, "y0": 1.27, "x1": 295.656, "y1": 208.661},
                {
                    "x0": 249.936,
                    "y0": 197.231,
                    "x1": 295.656,
                    "y1": 208.661,
                },
            ),
            self.page_record(
                "A3",
                {"x0": 1.778, "y0": 1.778, "x1": 292.142, "y1": 206.079},
                {
                    "x0": 228.134,
                    "y0": 190.077,
                    "x1": 292.142,
                    "y1": 206.079,
                },
            ),
        ]

        self.assertTrue(pdf2kicad.has_source_worksheet(records))
        worksheet = pdf2kicad.generate_worksheet()
        self.assertIn(
            "(left_margin 0) (right_margin 0) "
            "(top_margin 0) (bottom_margin 0)",
            worksheet,
        )
        self.assertIn(
            "(start 0 0 ltcorner) (end 0 0 rbcorner)",
            worksheet,
        )
        self.assertIn("(start 110 34) (end 2 2)", worksheet)
        self.assertIn("(repeat 100)", worksheet)
        for field in (
            "Date: %D",
            "Rev: %R",
            "Size: %Z",
            "Id: %S/%N",
            "Title: %T",
            "File: %F",
            "Sheet: %P",
            "%Y",
            "%C0",
            "%C3",
        ):
            self.assertIn(field, worksheet)

    def test_pages_without_source_worksheet_do_not_generate_one(self):
        records = [{
            "transform": pdf2kicad.coordinate_transform("A4"),
            "semantic": {"worksheet": None},
        }]
        self.assertFalse(pdf2kicad.has_source_worksheet(records))

    def test_variable_cell_worksheet_is_parsed_and_consumed(self):
        page = {
            "width": 100.0,
            "height": 80.0,
            "lines": [
                line("#000000", 2.0, 2.0, 98.0, 2.0),
                line("#000000", 98.0, 2.0, 98.0, 78.0),
                line("#000000", 98.0, 78.0, 2.0, 78.0),
                line("#000000", 2.0, 78.0, 2.0, 2.0),
            ],
            # Five merged cells deliberately differ from Capture's common
            # seven-cell layout.
            "rectangles": [
                self.rectangle(55.0, 58.0, 98.0, 62.0),
                self.rectangle(55.0, 62.0, 98.0, 68.0),
                self.rectangle(55.0, 68.0, 88.0, 74.0),
                self.rectangle(88.0, 68.0, 98.0, 74.0),
                self.rectangle(55.0, 74.0, 98.0, 78.0),
            ],
            "curves": [],
            "texts": [
                self.text("Example Corporation", 65.0, 59.0, 82.0, 61.0),
                self.text("Title:", 56.0, 63.0, 61.0, 65.0),
                self.text("Example Board", 65.0, 65.0, 78.0, 67.0),
                self.text("Size:", 56.0, 69.0, 60.0, 71.0),
                self.text("A3", 56.0, 71.0, 58.0, 73.0),
                self.text("Document Number:", 64.0, 69.0, 74.0, 71.0),
                self.text("DOC-42", 74.0, 71.0, 81.0, 73.0),
                self.text("Issue", 89.0, 69.0, 93.0, 71.0),
                self.text("2.1", 93.0, 71.0, 96.0, 73.0),
                self.text("Date:", 56.0, 75.0, 60.0, 77.0),
                self.text("April 4, 2026", 61.0, 75.0, 72.0, 77.0),
                self.text("Page:", 75.0, 75.0, 79.0, 77.0),
                self.text("4", 80.0, 75.0, 81.0, 77.0),
                self.text("of", 83.0, 75.0, 85.0, 77.0),
                self.text("9", 87.0, 75.0, 88.0, 77.0),
            ],
        }

        worksheet = pdf2kicad.pdf_dump.decode_worksheet(page)

        self.assertIsNotNone(worksheet)
        self.assertEqual(
            worksheet["fields"],
            {
                "title": "Example Board",
                "size": "A3",
                "document_number": "DOC-42",
                "revision": "2.1",
                "date": "April 4, 2026",
                "company": "Example Corporation",
                "sheet": "4",
                "sheet_count": "9",
            },
        )
        self.assertEqual(worksheet["line_indexes"], [0, 1, 2, 3])
        self.assertEqual(worksheet["rectangle_indexes"], list(range(5)))
        self.assertEqual(worksheet["text_indexes"], list(range(15)))

        header = pdf2kicad._header(
            pdf2kicad.UuidFactory(b"worksheet"),
            "A3",
            "Fallback",
            worksheet["fields"],
        )
        self.assertIn('(title "Example Board")', header)
        self.assertIn('(company "Example Corporation")', header)
        self.assertIn('(rev "2.1")', header)
        self.assertIn('Document Number: DOC-42', header)
        self.assertIn('Source sheet 4 of 9', header)

    def test_frame_only_page_is_removed_without_inventing_fields(self):
        page = {
            "width": 100.0,
            "height": 80.0,
            "lines": [
                line("#000000", 2.0, 2.0, 98.0, 2.0),
                line("#000000", 98.0, 2.0, 98.0, 78.0),
                line("#000000", 98.0, 78.0, 2.0, 78.0),
                line("#000000", 2.0, 78.0, 2.0, 2.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [],
        }

        worksheet = pdf2kicad.pdf_dump.decode_worksheet(page)

        self.assertEqual(worksheet["fields"], {})
        self.assertIsNone(worksheet["title_block"])
        self.assertEqual(worksheet["line_indexes"], [0, 1, 2, 3])

    def test_line_only_title_block_is_not_cell_count_dependent(self):
        page = {
            "width": 100.0,
            "height": 80.0,
            "lines": [
                line("#000000", 2.0, 2.0, 98.0, 2.0),
                line("#000000", 98.0, 2.0, 98.0, 78.0),
                line("#000000", 98.0, 78.0, 2.0, 78.0),
                line("#000000", 2.0, 78.0, 2.0, 2.0),
                line("#000000", 60.0, 60.0, 98.0, 60.0),
                line("#000000", 60.0, 68.0, 98.0, 68.0),
                line("#000000", 60.0, 74.0, 98.0, 74.0),
                line("#000000", 60.0, 60.0, 60.0, 78.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [
                self.text("Title", 61.0, 61.0, 65.0, 63.0),
                self.text("Line Board", 66.0, 64.0, 75.0, 67.0),
                self.text("Date:", 61.0, 69.0, 65.0, 71.0),
                self.text("May 5, 2026", 66.0, 69.0, 76.0, 71.0),
                self.text("PAGE 2 OF 5", 76.0, 75.0, 88.0, 77.0),
                self.text("3.0", 90.0, 75.0, 94.0, 77.0),
            ],
        }

        worksheet = pdf2kicad.pdf_dump.decode_worksheet(page)

        self.assertEqual(
            worksheet["title_block"],
            {"x0": 60.0, "y0": 60.0, "x1": 98.0, "y1": 78.0},
        )
        self.assertEqual(worksheet["fields"]["title"], "Line Board")
        self.assertEqual(worksheet["fields"]["date"], "May 5, 2026")
        self.assertEqual(worksheet["fields"]["sheet"], "2")
        self.assertEqual(worksheet["fields"]["sheet_count"], "5")
        self.assertEqual(worksheet["fields"]["revision"], "3.0")

    def test_page_without_frame_has_no_worksheet(self):
        page = {
            "width": 100.0,
            "height": 80.0,
            "lines": [line("#000000", 10.0, 10.0, 20.0, 10.0)],
            "rectangles": [],
            "curves": [],
            "texts": [],
        }
        self.assertIsNone(pdf2kicad.pdf_dump.decode_worksheet(page))


class SemanticRecoveryTests(unittest.TestCase):
    @staticmethod
    def semantic_text(value, x, y, x1, y1, angle=0):
        return {
            "text": value,
            "color": "#000000",
            "x": x,
            "y": y,
            "x1": x1,
            "y1": y1,
            "size": 1.0,
            "angle": angle,
        }

    def test_disconnected_capacitor_halves_become_one_component(self):
        reference = {
            "text": "C1",
            "color": "#000000",
            "x": 10.0,
            "y": 8.0,
            "x1": 11.0,
            "y1": 9.0,
            "size": 1.0,
            "angle": 0,
        }
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 10.0, 10.0, 11.0),
                line(pdf2kicad.PIN_COLOR, 8.0, 10.0, 10.0, 10.0),
                line(pdf2kicad.BODY_COLOR, 10.5, 10.0, 10.5, 11.0),
                line(pdf2kicad.PIN_COLOR, 10.5, 10.0, 12.5, 10.0),
            ],
            "texts": [reference],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )

        self.assertEqual(len(components), 1)
        self.assertEqual(components[0]["reference"], "C1")
        self.assertEqual(len(components[0]["pins"]), 2)
        self.assertEqual(consumed_lines, {0, 1, 2, 3})
        self.assertIn(pdf2kicad._text_key(reference), consumed_texts)

    def test_body_stub_touching_edge_interior_stays_with_symbol(self):
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 15.0, 20.0, 10.0),
                line(pdf2kicad.BODY_COLOR, 20.0, 10.0, 20.0, 20.0),
                line(pdf2kicad.BODY_COLOR, 20.0, 20.0, 10.0, 15.0),
                # This endpoint lands on the middle of the sloped edge.
                line(pdf2kicad.BODY_COLOR, 16.0, 12.0, 16.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 7.0, 15.0, 10.0, 15.0),
                line(pdf2kicad.PIN_COLOR, 20.0, 15.0, 23.0, 15.0),
                line(pdf2kicad.PIN_COLOR, 16.0, 8.0, 16.0, 10.0),
            ],
            "curves": [],
        }

        clusters = pdf2kicad._geometry_clusters(page, set())

        self.assertEqual(len(clusters), 1)
        self.assertEqual(len(clusters[0]["body_lines"]), 4)
        self.assertEqual(len(clusters[0]["pin_lines"]), 3)

    def test_directly_connected_resistor_and_laser_diode_stay_separate(self):
        r481 = self.semantic_text("R481", 11.0, 10.0, 14.0, 11.0)
        ld4 = self.semantic_text("LD4", 11.0, 17.0, 13.0, 18.0)
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 10.0, 10.0, 12.0),
                line(pdf2kicad.PIN_COLOR, 10.0, 8.0, 10.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 10.0, 12.0, 10.0, 14.0),
                # The two component pins meet directly at (10, 14).
                line(pdf2kicad.PIN_COLOR, 10.0, 14.0, 10.0, 16.0),
                line(pdf2kicad.BODY_COLOR, 10.0, 16.0, 10.0, 17.0),
                line(None, 10.0, 17.0, 10.8, 18.2),
                line(None, 10.8, 18.2, 9.2, 18.2),
                line(None, 9.2, 18.2, 10.0, 17.0),
                line(pdf2kicad.BODY_COLOR, 10.0, 18.2, 10.0, 20.0),
                line(pdf2kicad.PIN_COLOR, 10.0, 20.0, 10.0, 22.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [r481, ld4],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed_texts, _consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        by_reference = {
            component["reference"]: component
            for component in components
        }

        self.assertIsNotNone(pdf2kicad.REF_RE.fullmatch("LD4"))
        self.assertEqual(set(by_reference), {"R481", "LD4"})
        self.assertEqual(len(by_reference["R481"]["pins"]), 2)
        self.assertEqual(len(by_reference["LD4"]["pins"]), 2)
        self.assertTrue(by_reference["R481"]["body_lines"])
        self.assertEqual(len(by_reference["LD4"]["body_lines"]), 5)
        self.assertIn(pdf2kicad._text_key(r481), consumed_texts)
        self.assertIn(pdf2kicad._text_key(ld4), consumed_texts)

    def test_curve_only_inductor_becomes_native_two_pin_symbol(self):
        reference = self.semantic_text("L23", 10.0, 6.0, 12.0, 7.0)
        value = self.semantic_text("4R7", 10.0, 7.0, 12.0, 8.0)
        page = {
            "lines": [
                line(pdf2kicad.PIN_COLOR, 8.0, 10.0, 10.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 14.04, 10.0, 16.0, 10.0),
            ],
            "rectangles": [],
            "curves": [
                {
                    "points": [[10.0, 10.0], [11.0, 9.0], [12.0, 10.0]],
                    "color": pdf2kicad.BODY_COLOR,
                    "fill": None,
                    "width": 0.1,
                },
                {
                    "points": [[12.04, 10.0], [13.0, 9.0], [14.0, 10.0]],
                    "color": pdf2kicad.BODY_COLOR,
                    "fill": None,
                    "width": 0.1,
                },
            ],
            "texts": [reference, value],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        pdf2kicad.assign_values(page, components, consumed_texts)

        self.assertEqual(len(components), 1)
        recovered = components[0]
        self.assertEqual(recovered["reference"], "L23")
        self.assertEqual(recovered["value"], "4R7")
        self.assertEqual(len(recovered["pins"]), 2)
        self.assertEqual(len(recovered["body_curves"]), 2)
        self.assertEqual(recovered["curve_indexes"], {0, 1})
        self.assertEqual(consumed_lines, {0, 1})

    def test_visible_numbers_replace_generated_nonrectangular_pin_numbers(self):
        reference = self.semantic_text("U63", 20.0, 20.0, 22.0, 21.0)
        number_texts = [
            self.semantic_text("4", 8.5, 13.5, 9.5, 14.5),
            self.semantic_text("2", 20.5, 13.5, 21.5, 14.5),
            self.semantic_text("1", 14.5, 7.5, 15.5, 8.5, 90),
            self.semantic_text("5", 16.5, 7.5, 17.5, 8.5, 90),
            self.semantic_text("3", 16.5, 21.5, 17.5, 22.5, 90),
        ]
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 15.0, 20.0, 10.0),
                line(pdf2kicad.BODY_COLOR, 20.0, 10.0, 20.0, 20.0),
                line(pdf2kicad.BODY_COLOR, 20.0, 20.0, 10.0, 15.0),
                line(pdf2kicad.PIN_COLOR, 7.0, 15.0, 10.0, 15.0),
                line(pdf2kicad.PIN_COLOR, 20.0, 15.0, 23.0, 15.0),
                line(pdf2kicad.PIN_COLOR, 16.0, 7.0, 16.0, 12.0),
                line(pdf2kicad.PIN_COLOR, 18.0, 7.0, 18.0, 11.0),
                line(pdf2kicad.PIN_COLOR, 18.0, 23.0, 18.0, 19.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [reference, *number_texts],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed_texts, _consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        recovered = components[0]
        numbers_by_hotpoint = {
            (pin["hot"]["x"], pin["hot"]["y"]): pin["number"]
            for pin in recovered["pins"]
        }

        self.assertEqual(
            numbers_by_hotpoint,
            {
                (7.0, 15.0): "4",
                (23.0, 15.0): "2",
                (16.0, 7.0): "1",
                (18.0, 7.0): "5",
                (18.0, 23.0): "3",
            },
        )
        for number_text in number_texts:
            self.assertIn(pdf2kicad._text_key(number_text), consumed_texts)

    def test_matching_maximizes_cardinality_before_minimizing_cost(self):
        pairs = pdf2kicad._maximum_cardinality_pairs([
            (1.0, 0, 0),
            (2.0, 0, 1),
            (2.0, 1, 0),
            (100.0, 1, 1),
        ])

        self.assertEqual(
            {(cluster, text) for _score, cluster, text in pairs},
            {(0, 1), (1, 0)},
        )

    def test_spacer_pin_stub_connects_to_its_wire(self):
        reference = self.semantic_text("SP1", 10.0, 7.0, 12.0, 8.0)
        number = self.semantic_text("1", 14.0, 11.0, 15.0, 12.0)
        source_component = {
            "reference": "SP1",
            "reference_text": reference,
            "bbox": {
                "x0": 10.0,
                "y0": 10.0,
                "x1": 13.0,
                "y1": 13.0,
            },
            "pins": [],
        }
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 11.5, 13.0, 11.5),
                line(pdf2kicad.PIN_COLOR, 14.0, 11.5, 15.0, 11.5),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [reference, number],
            "decoded": {
                "components": [source_component],
                "wires": [{
                    "start": {"x": 15.0, "y": 11.5},
                    "end": {"x": 18.0, "y": 11.5},
                    "length": 3.0,
                }],
            },
        }

        components, _consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        recovered = components[0]

        self.assertEqual(
            recovered["pins"],
            [{
                "hot": {"x": 15.0, "y": 11.5},
                "other": {"x": 14.0, "y": 11.5},
                "length": 1.0,
                "number": "1",
                "line_index": 1,
            }],
        )
        self.assertEqual(consumed_lines, {0, 1})

    def test_passive_value_can_be_a_rotated_vendor_part_number(self):
        reference = self.semantic_text("R1", 8.0, 9.0, 9.0, 12.0, 90)
        value = self.semantic_text(
            "ZRX0805-FT-R010Q",
            10.0,
            13.5,
            19.0,
            14.5,
        )
        source_component = component("R1")
        source_component["reference_text"] = reference
        source_component["bbox"] = {
            "x0": 10.0,
            "y0": 10.0,
            "x1": 12.0,
            "y1": 12.0,
        }
        consumed_texts = {pdf2kicad._text_key(reference)}
        page = {
            "texts": [reference, value],
            "decoded": {"wires": []},
        }

        pdf2kicad.assign_values(
            page,
            [source_component],
            consumed_texts,
        )

        self.assertEqual(source_component["value"], value["text"])
        self.assertIs(source_component["value_text"], value)
        self.assertIn(pdf2kicad._text_key(value), consumed_texts)

    def test_pin_name_overline_becomes_native_negation(self):
        name_text = {
            **self.semantic_text("RDY", 10.5, 11.5, 13.0, 12.5),
            "color": pdf2kicad.PIN_NAME_COLOR,
        }
        source_component = component("U1")
        source_component["pins"][0]["name"] = "RDY"
        source_component["pins"][0]["name_text"] = name_text
        source_component["line_indexes"] = set()
        page = {
            "lines": [
                line(
                    pdf2kicad.PIN_NAME_COLOR,
                    10.5,
                    11.43,
                    13.0,
                    11.43,
                ),
            ],
        }

        consumed = pdf2kicad._recover_negated_pin_names(
            page,
            source_component,
        )
        rendered = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"negated-pin-name"),
            pdf2kicad.coordinate_transform("A4"),
            source_component,
            "pdf2kicad:U1",
        )

        self.assertEqual(source_component["pins"][0]["name"], "~{RDY}")
        self.assertEqual(consumed, {0})
        self.assertEqual(source_component["line_indexes"], {0})
        self.assertIn('(name "~{RDY}"', rendered)

    def test_bubbled_overlined_pin_becomes_native_inverted_pin(self):
        reference = self.semantic_text("U46", 10.45, 7.0, 12.5, 8.0)
        number = self.semantic_text("15", 9.0, 14.0, 10.2, 15.0)
        name = {
            **self.semantic_text("2EN", 11.0, 14.5, 13.5, 15.5),
            "color": pdf2kicad.PIN_NAME_COLOR,
        }
        page = {
            "width": 100.0,
            "height": 80.0,
            "lines": [
                line(pdf2kicad.PIN_COLOR, 7.0, 15.0, 9.6, 15.0),
                line(
                    pdf2kicad.PIN_NAME_COLOR,
                    11.0,
                    14.43,
                    13.5,
                    14.43,
                ),
            ],
            "rectangles": [{
                "x0": 10.45,
                "y0": 10.0,
                "x1": 20.0,
                "y1": 20.0,
                "color": pdf2kicad.BODY_COLOR,
                "fill": None,
                "width": 0.1,
            }],
            "curves": [
                {
                    "points": points,
                    "color": pdf2kicad.PIN_COLOR,
                    "fill": "#ffffff",
                    "width": 0.1,
                }
                for points in (
                    [[9.6, 15.0], [10.0, 14.6]],
                    [[10.0, 14.6], [10.4, 15.0]],
                    [[10.4, 15.0], [10.0, 15.4]],
                    [[10.0, 15.4], [9.6, 15.0]],
                )
            ],
            "texts": [reference, number, name],
        }

        components, consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        recovered = components[0]
        pin = recovered["pins"][0]
        recovered["value"] = "Example"
        rendered = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"inverted-pin"),
            pdf2kicad.coordinate_transform("A4"),
            recovered,
            "pdf2kicad:U46",
        )

        self.assertEqual(pin["number"], "15")
        self.assertEqual(pin["name"], "~{2EN}")
        self.assertEqual(pin["graphic_style"], "inverted")
        self.assertEqual(pin["hot"], {"x": 7.0, "y": 15.0})
        self.assertEqual(pin["other"], {"x": 10.45, "y": 15.0})
        self.assertEqual(recovered["curve_indexes"], {0, 1, 2, 3})
        self.assertEqual(consumed_lines, {0, 1})
        self.assertIn(pdf2kicad._text_key(number), consumed_texts)
        self.assertIn(pdf2kicad._text_key(name), consumed_texts)
        self.assertIn("(pin passive inverted", rendered)
        self.assertIn('(name "~{2EN}"', rendered)

    def test_rotated_reference_bank_prefers_body_after_own_text(self):
        references = [
            self.semantic_text(value, x, 10.0, x + 1.0, 13.0, 90)
            for value, x in (
                ("R611", 6.3),
                ("R612", 11.3),
                ("C613", 16.3),
                ("C614", 21.3),
            )
        ]
        page_lines = []
        for x in (10.0, 15.0, 20.0, 25.0):
            page_lines.extend([
                line(pdf2kicad.BODY_COLOR, x, 10.0, x, 12.0),
                line(pdf2kicad.PIN_COLOR, x, 8.0, x, 10.0),
                line(pdf2kicad.PIN_COLOR, x, 12.0, x, 14.0),
            ])
        page = {
            "lines": page_lines,
            "rectangles": [],
            "curves": [],
            "texts": references,
            "decoded": {"components": [], "wires": []},
        }

        components, _consumed_texts, _consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        centers = {
            item["reference"]: round(
                (item["bbox"]["x0"] + item["bbox"]["x1"]) / 2,
                1,
            )
            for item in components
        }

        self.assertEqual(
            centers,
            {
                "R611": 10.0,
                "R612": 15.0,
                "C613": 20.0,
                "C614": 25.0,
            },
        )

    def test_jsw_reference_and_value_use_switch_body(self):
        reference = self.semantic_text("JSW2", 10.0, 15.5, 13.0, 16.5)
        duplicate_reference = self.semantic_text(
            "JSW2",
            2.0,
            25.0,
            5.0,
            26.0,
        )
        value = self.semantic_text(
            "SLX-3P-A2",
            10.0,
            17.0,
            16.0,
            18.0,
        )
        decoy_reference = self.semantic_text(
            "DSW5",
            25.0,
            10.0,
            28.0,
            11.0,
        )
        page = {
            "width": 100.0,
            "height": 80.0,
            "lines": [
                line(pdf2kicad.PIN_COLOR, 8.0, 11.0, 10.0, 11.0),
                line(pdf2kicad.PIN_COLOR, 8.0, 14.0, 10.0, 14.0),
                line(pdf2kicad.PIN_COLOR, 15.0, 12.5, 17.0, 12.5),
                line(pdf2kicad.WIRE_COLOR, 40.0, 40.0, 50.0, 40.0),
            ],
            "rectangles": [{
                "x0": 10.0,
                "y0": 10.0,
                "x1": 15.0,
                "y1": 15.0,
                "color": pdf2kicad.BODY_COLOR,
                "fill": None,
                "width": 0.1,
            }],
            "curves": [],
            "texts": [
                duplicate_reference,
                decoy_reference,
                value,
                reference,
            ],
        }

        components, consumed_texts, _consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        pdf2kicad.assign_values(page, components, consumed_texts)
        switches = [
            item for item in components if item["reference"] == "JSW2"
        ]

        self.assertIsNotNone(pdf2kicad.REF_RE.fullmatch("JSW2"))
        self.assertIsNotNone(pdf2kicad.REF_RE.fullmatch("PCIE1"))
        self.assertEqual(len(switches), 1)
        self.assertEqual(len(switches[0]["pins"]), 3)
        self.assertEqual(switches[0]["value"], "SLX-3P-A2")
        self.assertIs(switches[0]["value_text"], value)

    def test_black_reference_wins_over_blue_pin_name(self):
        body = {"x0": 10.0, "y0": 10.0, "x1": 25.0, "y1": 20.0}
        pin_name = {
            **self.semantic_text("D1", 23.0, 12.0, 24.0, 13.0),
            "color": pdf2kicad.PIN_NAME_COLOR,
        }
        reference = self.semantic_text("Q5", 18.0, 18.0, 20.0, 19.0)

        recovered = pdf2kicad.pdf_dump._nearest_reference(
            body,
            [pin_name, reference],
        )

        self.assertEqual(recovered["text"], "Q5")

    def test_capacitor_plates_are_consumed_into_symbol_body(self):
        reference = {
            "text": "C6",
            "color": "#000000",
            "x": 11.0,
            "y": 13.0,
            "x1": 12.0,
            "y1": 14.0,
            "size": 1.0,
            "angle": 90,
        }
        pins = [
            {
                "hot": {"x": 10.0, "y": 8.0},
                "other": {"x": 10.0, "y": 9.0},
                "length": 1.0,
                "number": "1",
            },
            {
                "hot": {"x": 10.0, "y": 12.0},
                "other": {"x": 10.0, "y": 11.0},
                "length": 1.0,
                "number": "2",
            },
        ]
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 9.0, 9.5, 11.0, 9.5),
                line(pdf2kicad.BODY_COLOR, 9.0, 10.5, 11.0, 10.5),
                line(pdf2kicad.BODY_COLOR, 10.0, 9.0, 10.0, 9.5),
                line(pdf2kicad.BODY_COLOR, 10.0, 10.5, 10.0, 11.0),
                line(pdf2kicad.PIN_COLOR, 10.0, 8.0, 10.0, 9.0),
                line(pdf2kicad.PIN_COLOR, 10.0, 11.0, 10.0, 12.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [reference],
            "decoded": {
                "components": [{
                    "reference": "C6",
                    "reference_text": reference,
                    "bbox": {
                        "x0": 10.0,
                        "y0": 9.0,
                        "x1": 10.0,
                        "y1": 11.0,
                    },
                    "pins": pins,
                }],
                "wires": [],
            },
        }

        components, _consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )

        self.assertEqual(len(components[0]["body_lines"]), 4)
        self.assertEqual(consumed_lines, set(range(6)))
        self.assertEqual(
            components[0]["bbox"],
            {"x0": 9.0, "y0": 9.0, "x1": 11.0, "y1": 11.0},
        )

    def test_transistor_gate_fragment_and_third_pin_are_recovered(self):
        reference = self.semantic_text("Q1", 13.0, 11.0, 15.0, 12.0)
        pin_numbers = [
            self.semantic_text("1", 7.0, 13.0, 8.0, 14.0),
            self.semantic_text("3", 11.0, 7.5, 12.0, 8.5, 90),
            self.semantic_text("2", 11.0, 15.5, 12.0, 16.5, 90),
        ]
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 12.0, 10.0, 12.0, 14.0),
                line(pdf2kicad.PIN_COLOR, 12.0, 8.0, 12.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 12.0, 14.0, 12.0, 16.0),
                line(pdf2kicad.BODY_COLOR, 11.5, 10.0, 11.5, 14.0),
                line(pdf2kicad.BODY_COLOR, 10.0, 14.0, 11.5, 14.0),
                line(pdf2kicad.PIN_COLOR, 8.0, 14.0, 10.0, 14.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [reference, *pin_numbers],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        recovered = components[0]

        self.assertEqual(recovered["reference"], "Q1")
        self.assertEqual(len(recovered["pins"]), 3)
        self.assertEqual(
            {
                (pin["hot"]["x"], pin["hot"]["y"]): pin["number"]
                for pin in recovered["pins"]
            },
            {(8.0, 14.0): "1", (12.0, 8.0): "3", (12.0, 16.0): "2"},
        )
        self.assertEqual(consumed_lines, set(range(6)))
        for number in pin_numbers:
            self.assertIn(pdf2kicad._text_key(number), consumed_texts)

    def test_diode_kink_strokes_are_recovered_through_main_bar(self):
        reference = self.semantic_text("D1", 13.0, 11.0, 15.0, 12.0)
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 12.0, 10.0, 12.0, 14.0),
                line(pdf2kicad.PIN_COLOR, 12.0, 8.0, 12.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 12.0, 14.0, 12.0, 16.0),
                line(pdf2kicad.BODY_COLOR, 11.0, 12.0, 13.0, 12.0),
                line(pdf2kicad.BODY_COLOR, 10.5, 12.5, 11.0, 12.0),
                line(pdf2kicad.BODY_COLOR, 13.0, 12.0, 13.5, 11.5),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [reference],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, _consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )

        self.assertEqual(components[0]["reference"], "D1")
        self.assertEqual(len(components[0]["body_lines"]), 4)
        self.assertEqual(consumed_lines, set(range(6)))

    def test_ferrite_curves_and_second_pin_are_part_of_symbol(self):
        reference = {
            "text": "FB1",
            "color": "#000000",
            "x": 10.0,
            "y": 7.0,
            "x1": 12.0,
            "y1": 8.0,
            "size": 1.0,
            "angle": 0,
        }
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 10.0, 10.5, 10.0),
                line(pdf2kicad.BODY_COLOR, 13.5, 10.0, 14.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 8.0, 10.0, 10.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 14.0, 10.0, 16.0, 10.0),
            ],
            "rectangles": [{
                "x0": 10.0,
                "y0": 9.0,
                "x1": 14.0,
                "y1": 11.0,
                "color": pdf2kicad.BODY_COLOR,
                "fill": None,
                "width": 0.1,
            }],
            "curves": [{
                "points": [[10.5, 10.0], [12.0, 9.2], [13.5, 10.0]],
                "color": pdf2kicad.BODY_COLOR,
                "fill": None,
                "width": 0.1,
            }],
            "texts": [reference],
            "decoded": {
                "components": [{
                    "reference": "FB1",
                    "reference_text": reference,
                    "bbox": {
                        "x0": 10.0,
                        "y0": 10.0,
                        "x1": 10.5,
                        "y1": 10.0,
                    },
                    "pins": [{
                        "hot": {"x": 8.0, "y": 10.0},
                        "other": {"x": 10.0, "y": 10.0},
                        "length": 2.0,
                        "number": "1",
                    }],
                }],
                "wires": [],
            },
        }

        components, _consumed_texts, consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        recovered = components[0]

        self.assertEqual(len(recovered["pins"]), 2)
        self.assertEqual(len(recovered["body_rectangles"]), 1)
        self.assertEqual(len(recovered["body_curves"]), 1)
        self.assertEqual(consumed_lines, {0, 1, 2, 3})
        rendered = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"ferrite"),
            pdf2kicad.coordinate_transform("A4"),
            {**recovered, "value": "600R"},
            "pdf2kicad:FB1",
        )
        self.assertIn("(rectangle", rendered)
        self.assertIn("(pts (xy", rendered)

    def test_noise_filter_reference_recovers_rectangular_body(self):
        self.assertIsNotNone(pdf2kicad.REF_RE.fullmatch("FL1"))
        reference = {
            "text": "NF1",
            "color": "#000000",
            "x": 10.0,
            "y": 7.0,
            "x1": 12.0,
            "y1": 8.0,
            "size": 1.0,
            "angle": 0,
        }
        page = {
            "width": 100.0,
            "height": 80.0,
            "lines": [
                line(pdf2kicad.PIN_COLOR, 8.0, 10.0, 10.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 8.0, 12.0, 10.0, 12.0),
                line(pdf2kicad.PIN_COLOR, 14.0, 10.0, 16.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 14.0, 12.0, 16.0, 12.0),
            ],
            "rectangles": [{
                "x0": 10.0,
                "y0": 9.0,
                "x1": 14.0,
                "y1": 13.0,
                "color": pdf2kicad.BODY_COLOR,
                "fill": None,
                "width": 0.1,
            }],
            "curves": [],
            "texts": [reference],
        }

        decoded = pdf2kicad.pdf_dump.decode_page(page)

        self.assertEqual(len(decoded["components"]), 1)
        self.assertEqual(decoded["components"][0]["reference"], "NF1")
        self.assertEqual(len(decoded["components"][0]["pins"]), 4)

    def test_coalesced_passive_reference_and_value_are_split(self):
        merged = {
            "text": "R24710K/0603",
            "color": "#000000",
            "x": 9.0,
            "y": 7.0,
            "x1": 16.0,
            "y1": 8.0,
            "size": 1.0,
            "angle": 0,
        }
        page = {
            "lines": [
                line(pdf2kicad.PIN_COLOR, 7.0, 10.0, 10.0, 10.0),
                line(pdf2kicad.BODY_COLOR, 10.0, 10.0, 14.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 14.0, 10.0, 17.0, 10.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [
                merged,
                {
                    **merged,
                    "text": "R249",
                    "x": 30.0,
                    "x1": 33.0,
                },
            ],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed, _lines = pdf2kicad.decode_components(page)
        pdf2kicad.assign_values(page, components, consumed)

        self.assertEqual(len(components), 1)
        self.assertEqual(components[0]["reference"], "R247")
        self.assertEqual(components[0]["value"], "10K/0603")
        self.assertNotIn(
            "R24710K/0603",
            [text["text"] for text in page["texts"]],
        )

    def _split_merged(self, value, flavor, *others):
        page = {
            "flavor": flavor,
            "lines": [],
            "texts": [
                {
                    "text": text, "color": "#000000", "x": 10.0, "x1": 30.0,
                    "y": 10.0 + 5.0 * row, "y1": 11.0 + 5.0 * row,
                    "size": 1.0, "angle": 0,
                }
                for row, text in enumerate([value, *others])
            ],
        }
        pdf2kicad._split_merged_reference_values(page)
        values = [text["text"] for text in page["texts"]]
        return [values[0], *values[1 + len(others):]]

    def test_notes_that_begin_with_a_designator_are_not_split(self):
        # What follows the first digits is no value (Pdf2KiCad-85o).
        for note in (
            "R34, 1% R35", "R34,1% R35", "R34-R37 0R", "R34 - R37 0R",
            "R34/R35", "R34/R35B 4K7", "R34+R35 1%", "R34 (R35 10K)",
            "C62-C65 1u/16V", "L21/L22 10%", "FB11,FB12 220R",
            "C62=C63+1/10W", "R34 and R35 1%",
            "R34: 10K 1%", "R34; 10K", "R34, 10K/0603", "C62:1u/16V",
        ):
            for flavor in ("capture", "altium"):
                # An Altium text is split at a space after a designator.
                if flavor == "altium" and note.startswith("R34 "):
                    continue
                for others in ((), ("R3", "C6"), ("R34", "C62", "L21")):
                    with self.subTest(
                        note=note, flavor=flavor, others=others
                    ):
                        self.assertEqual(
                            self._split_merged(note, flavor, *others), [note]
                        )

    def test_merged_values_are_split_beside_texts_of_a_notes_shape(self):
        for merged, parts in (
            ("R3410K/0603", ["R34", "10K/0603"]),
            ("R3410K, 1%", ["R34", "10K, 1%"]),
            ("R344,7K/0603", ["R34", "4,7K/0603"]),
            ("R341R5/0603", ["R34", "1R5/0603"]),
            ("R3410K/R0603", ["R34", "10K/R0603"]),
            ("C621u/C1206", ["C62", "1u/C1206"]),
            ("C621u/16V/X7R", ["C62", "1u/16V/X7R"]),
            ("C6210p/C0G", ["C62", "10p/C0G"]),
            ("L2110u/L1210", ["L21", "10u/L1210"]),
            ("FB11220R/25%", ["FB11", "220R/25%"]),
        ):
            for flavor in ("capture", "altium"):
                with self.subTest(merged=merged, flavor=flavor):
                    self.assertEqual(
                        self._split_merged(
                            merged, flavor, "R35", "C63", "L22", "FB12"
                        ),
                        parts,
                    )

    def test_human_passive_value_wins_over_manufacturer_ordering_code(self):
        capacitor_reference = self.semantic_text(
            "C417", 10.0, 10.0, 11.0, 14.0, 90
        )
        resistor_reference = self.semantic_text(
            "R352", 50.0, 10.0, 54.0, 11.0
        )
        capacitor_ordering_code = self.semantic_text(
            "XCAP-221M-ALU", 11.0, 8.0, 12.0, 14.0, 90
        )
        capacitor_value = self.semantic_text(
            "330u/25V/ELEC", 12.0, 8.0, 13.0, 14.0, 90
        )
        resistor_ordering_code = self.semantic_text(
            "XRES-R022-F1W", 50.0, 11.0, 60.0, 12.0
        )
        resistor_value = self.semantic_text(
            "22mohm/3216/1%/0.5W", 50.0, 12.0, 62.0, 13.0
        )
        components = [
            {
                "reference": "C417",
                "reference_text": capacitor_reference,
                "bbox": {"x0": 8.0, "y0": 10.0, "x1": 9.0, "y1": 14.0},
            },
            {
                "reference": "R352",
                "reference_text": resistor_reference,
                "bbox": {"x0": 50.0, "y0": 8.0, "x1": 54.0, "y1": 9.0},
            },
        ]
        consumed = {
            pdf2kicad._text_key(capacitor_reference),
            pdf2kicad._text_key(resistor_reference),
        }

        pdf2kicad.assign_values(
            {
                "texts": [
                    capacitor_reference,
                    capacitor_ordering_code,
                    capacitor_value,
                    resistor_reference,
                    resistor_ordering_code,
                    resistor_value,
                ],
            },
            components,
            consumed,
        )

        self.assertEqual(
            [part["value"] for part in components],
            ["330u/25V/ELEC", "22mohm/3216/1%/0.5W"],
        )

    def test_coalesced_testpoint_reference_and_value_are_split(self):
        merged = self.semantic_text(
            "TP36TP_PAD", 13.5, 8.0, 20.5, 9.0
        )
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 12.0, 12.0, 12.0, 13.0),
                line(pdf2kicad.PIN_COLOR, 12.0, 13.0, 12.0, 15.0),
            ],
            "rectangles": [],
            "curves": [
                {
                    "points": points,
                    "color": pdf2kicad.BODY_COLOR,
                    "fill": pdf2kicad.BODY_COLOR,
                    "width": 0.1,
                }
                for points in (
                    [[12.0, 10.0], [13.0, 11.0]],
                    [[13.0, 11.0], [12.0, 12.0]],
                    [[12.0, 12.0], [11.0, 11.0]],
                    [[11.0, 11.0], [12.0, 10.0]],
                )
            ],
            "texts": [merged],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed, consumed_lines = pdf2kicad.decode_components(page)
        pdf2kicad.assign_values(page, components, consumed)

        self.assertEqual(len(components), 1)
        self.assertEqual(components[0]["reference"], "TP36")
        self.assertEqual(components[0]["value"], "TP_PAD")
        self.assertEqual(len(components[0]["pins"]), 1)
        self.assertEqual(components[0]["curve_indexes"], {0, 1, 2, 3})
        self.assertEqual(consumed_lines, {0, 1})
        split_reference, split_value = page["texts"]
        self.assertEqual(split_reference["text"], "TP36")
        self.assertEqual(split_value["text"], "TP_PAD")
        self.assertEqual(split_reference["x1"], split_value["x"])

    def test_connector_designator_like_pin_labels_stay_on_body(self):
        def text(value, x, y, x1, y1, angle=0):
            return {
                "text": value,
                "color": "#000000",
                "x": x,
                "y": y,
                "x1": x1,
                "y1": y1,
                "size": 1.0,
                "angle": angle,
            }

        numbers = [
            text(str(number), 7.0, 10.5 + number, 8.0, 11.5 + number)
            for number in range(1, 6)
        ]
        fields = {
            "F1": text("F1", 12.2, 21.5, 13.0, 23.0, 90),
            "F2": text("F2", 12.2, 7.0, 13.0, 8.5, 90),
            "F3": text("F3", 15.2, 21.5, 16.0, 23.0, 90),
            "F4": text("F4", 15.2, 7.0, 16.0, 8.5, 90),
        }
        pins = [
            {
                "number": str(number),
                "number_text": numbers[number - 1],
                "hot": {"x": 8.0, "y": 11.0 + number},
                "other": {"x": 10.0, "y": 11.0 + number},
                "length": 2.0,
            }
            for number in range(1, 6)
        ] + [
            {
                "number": str(number),
                "hot": {"x": x, "y": hot_y},
                "other": {"x": x, "y": other_y},
                "length": 2.0,
            }
            for number, x, hot_y, other_y in (
                (6, 13.0, 22.0, 20.0),
                (7, 13.0, 8.0, 10.0),
                (8, 16.0, 22.0, 20.0),
                (9, 16.0, 8.0, 10.0),
            )
        ]
        pin_lines = [
            line(
                pdf2kicad.PIN_COLOR,
                pin["hot"]["x"],
                pin["hot"]["y"],
                pin["other"]["x"],
                pin["other"]["y"],
            )
            for pin in pins
        ]
        cn2 = text("CN2", 20.5, 11.0, 23.0, 12.0)
        page = {
            "lines": pin_lines,
            "rectangles": [],
            "curves": [],
            "texts": [cn2, *numbers, *fields.values()],
            "decoded": {
                "components": [{
                    "reference": "F2",
                    "reference_text": fields["F2"],
                    "bbox": {
                        "x0": 10.0,
                        "y0": 10.0,
                        "x1": 20.0,
                        "y1": 20.0,
                    },
                    "pins": pins,
                }],
                "wires": [{
                    "start": {"x": 0.0, "y": 30.0},
                    "end": {"x": 30.0, "y": 30.0},
                }],
            },
        }

        components, consumed, _lines = pdf2kicad.decode_components(page)

        self.assertEqual([item["reference"] for item in components], ["CN2"])
        recovered = {
            pin["number"]: pin.get("name")
            for pin in components[0]["pins"]
        }
        self.assertEqual(
            recovered,
            {label: label for label in ("1", "2", "3", "4", "5",
                                        "F1", "F2", "F3", "F4")},
        )
        for pin_text in fields.values():
            self.assertIn(pdf2kicad._text_key(pin_text), consumed)

    def test_values_directly_below_rectangular_bodies_are_paired(self):
        def text(value, x, y, x1, y1):
            return {
                "text": value,
                "color": "#000000",
                "x": x,
                "y": y,
                "x1": x1,
                "y1": y1,
                "size": 1.0,
                "angle": 0,
            }

        references = [
            text("CN8", 10.0, 7.0, 12.0, 8.0),
            text("U34", 50.0, 7.0, 52.0, 8.0),
            text("FB17", 87.0, 9.0, 90.0, 10.0),
            text("SP2", 110.0, 7.0, 112.0, 8.0),
        ]
        values = [
            text("MJK-8P8C-A", 10.0, 40.1, 18.0, 41.1),
            text("EXPHY-48Q", 50.0, 40.1, 58.0, 41.1),
            text("FBQ10A121T", 87.0, 12.5, 97.0, 13.5),
            text("3SPC-2.5", 109.0, 14.5, 115.0, 15.5),
        ]
        inside_body_label = text("A2.5V", 50.0, 39.8, 54.0, 40.8)
        components = [
            {
                "reference": reference["text"],
                "reference_text": reference,
                "bbox": bbox,
            }
            for reference, bbox in zip(
                references,
                (
                    {"x0": 10.0, "y0": 10.0, "x1": 30.0, "y1": 40.0},
                    {"x0": 50.0, "y0": 10.0, "x1": 70.0, "y1": 40.0},
                    {"x0": 90.0, "y0": 10.0, "x1": 94.0, "y1": 12.0},
                    {
                        "x0": 110.0,
                        "y0": 10.0,
                        "x1": 114.0,
                        "y1": 14.0,
                    },
                ),
            )
        ]
        consumed = {
            pdf2kicad._text_key(reference)
            for reference in references
        }

        pdf2kicad.assign_values(
            {"texts": [*references, inside_body_label, *values]},
            components,
            consumed,
        )

        self.assertEqual(
            [component["value"] for component in components],
            [value["text"] for value in values],
        )
        self.assertNotIn(
            pdf2kicad._text_key(inside_body_label),
            consumed,
        )

    def test_passive_value_is_not_claimed_by_nearby_connector(self):
        def text(value, x, y, x1, y1):
            return {
                "text": value,
                "color": "#000000",
                "x": x,
                "y": y,
                "x1": x1,
                "y1": y1,
                "size": 1.15,
                "angle": 0,
            }

        c214 = text("C214", 10.0, 10.0, 12.8, 11.3)
        cn27 = text("CN27", 23.3, 12.0, 26.2, 13.3)
        capacitor_value = text(
            "0.22u/16V/0603/X5R",
            10.0,
            11.3,
            20.0,
            12.6,
        )
        connector_value = text(
            "BTB-30P-0.4(H4.0)",
            20.2,
            36.7,
            34.9,
            38.0,
        )
        components = [
            {
                "reference": "C214",
                "reference_text": c214,
                "bbox": {
                    "x0": 8.0,
                    "y0": 10.0,
                    "x1": 9.3,
                    "y1": 11.3,
                },
            },
            {
                "reference": "CN27",
                "reference_text": cn27,
                "bbox": {
                    "x0": 24.0,
                    "y0": 13.8,
                    "x1": 30.4,
                    "y1": 34.1,
                },
            },
        ]
        consumed = {
            pdf2kicad._text_key(c214),
            pdf2kicad._text_key(cn27),
        }

        pdf2kicad.assign_values(
            {
                "texts": [
                    c214,
                    cn27,
                    capacitor_value,
                    connector_value,
                ],
            },
            components,
            consumed,
        )

        self.assertEqual(
            [component["value"] for component in components],
            [
                "0.22u/16V/0603/X5R",
                "BTB-30P-0.4(H4.0)",
            ],
        )

    def test_j_connector_numeric_pdf_names_are_suppressed(self):
        def text(value, x, y, x1, y1, color="#000000"):
            return {
                "text": value,
                "color": color,
                "x": x,
                "y": y,
                "x1": x1,
                "y1": y1,
                "size": 1.0,
                "angle": 0,
            }

        reference = text("J9", 10.0, 7.0, 12.0, 8.0)
        value = text("BH-16R-2.54-V", 8.0, 20.5, 16.0, 21.5)
        merged_name = text("1112", 10.5, 14.0, 12.5, 15.0, "#0000cc")
        pins = [
            {
                "number": "11",
                "name": "1112",
                "name_text": merged_name,
                "hot": {"x": 8.0, "y": 14.0},
                "other": {"x": 10.0, "y": 14.0},
                "length": 2.0,
            },
            {
                "number": "12",
                "hot": {"x": 16.0, "y": 14.0},
                "other": {"x": 14.0, "y": 14.0},
                "length": 2.0,
            },
        ]
        page = {
            "lines": [],
            "rectangles": [{
                "x0": 10.0,
                "y0": 10.0,
                "x1": 14.0,
                "y1": 20.0,
                "color": pdf2kicad.BODY_COLOR,
                "fill": None,
                "width": 0.1,
            }],
            "curves": [],
            "texts": [reference, value, merged_name],
            "decoded": {
                "components": [{
                    "reference": "J9",
                    "reference_text": reference,
                    "bbox": {
                        "x0": 10.0,
                        "y0": 10.0,
                        "x1": 14.0,
                        "y1": 20.0,
                    },
                    "pins": pins,
                }],
                "wires": [],
            },
        }

        components, consumed, _lines = pdf2kicad.decode_components(page)
        pdf2kicad.assign_values(page, components, consumed)

        recovered = components[0]
        self.assertEqual(recovered["value"], "BH-16R-2.54-V")
        self.assertTrue(all(not pin.get("name") for pin in recovered["pins"]))
        rendered = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"j-connector"),
            pdf2kicad.coordinate_transform("A4"),
            recovered,
            "pdf2kicad:J9",
        )
        self.assertIn("(pin_names (offset 1.016) hide)", rendered)
        self.assertNotIn('(name "1112"', rendered)

    def test_gp_reference_and_segmented_circle_become_one_symbol(self):
        reference = {
            "text": "GP3",
            "color": "#000000",
            "x": 9.0,
            "y": 7.0,
            "x1": 11.0,
            "y1": 8.0,
            "size": 1.0,
            "angle": 0,
        }
        value = {
            **reference,
            "text": "GPX-2-S",
            "y": 8.2,
            "y1": 9.2,
        }
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 10.0, 12.0, 10.0, 13.0),
                line(pdf2kicad.PIN_COLOR, 10.0, 13.0, 10.0, 15.0),
            ],
            "rectangles": [],
            "curves": [
                {
                    "points": points,
                    "color": pdf2kicad.BODY_COLOR,
                    "fill": None,
                    "width": 0.1,
                }
                for points in (
                    [[10.0, 10.0], [11.0, 11.0]],
                    [[11.0, 11.0], [10.0, 12.0]],
                    [[10.0, 12.0], [9.0, 11.0]],
                    [[9.0, 11.0], [10.0, 10.0]],
                )
            ],
            "texts": [reference, value],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, consumed, _lines = pdf2kicad.decode_components(page)
        pdf2kicad.assign_values(page, components, consumed)

        self.assertIsNotNone(pdf2kicad.REF_RE.fullmatch("GP3"))
        self.assertEqual(len(components), 1)
        self.assertEqual(components[0]["reference"], "GP3")
        self.assertEqual(components[0]["value"], "GPX-2-S")
        self.assertEqual(len(components[0]["body_curves"]), 4)
        self.assertEqual(components[0]["curve_indexes"], {0, 1, 2, 3})

    def test_testpoint_segmented_circle_is_absorbed_without_neighbour(self):
        reference = {
            "text": "TP1",
            "color": "#000000",
            "x": 13.5,
            "y": 8.0,
            "x1": 15.5,
            "y1": 9.0,
            "size": 1.0,
            "angle": 0,
        }
        circle = [
            [[12.0, 9.0], [13.0, 10.0]],
            [[13.0, 10.0], [12.0, 11.0]],
            [[12.0, 11.0], [11.0, 10.0]],
            [[11.0, 10.0], [12.0, 9.0]],
        ]
        curves = [
            {
                "points": points,
                "color": pdf2kicad.BODY_COLOR,
                "fill": None,
                "width": 0.1,
            }
            for points in circle
        ]
        curves.append({
            "points": [[11.0, 11.17], [12.0, 12.17]],
            "color": pdf2kicad.BODY_COLOR,
            "fill": None,
            "width": 0.1,
        })
        page = {
            "lines": [
                line(pdf2kicad.PIN_COLOR, 8.0, 10.0, 10.0, 10.0),
                line(pdf2kicad.BODY_COLOR, 10.0, 10.0, 11.0, 10.0),
            ],
            "rectangles": [],
            "curves": curves,
            "texts": [reference],
            "decoded": {
                "components": [],
                "wires": [],
            },
        }

        components, _consumed, _lines = pdf2kicad.decode_components(page)

        self.assertEqual(len(components), 1)
        self.assertEqual(components[0]["reference"], "TP1")
        self.assertEqual(len(components[0]["body_curves"]), 4)
        self.assertEqual(components[0]["curve_indexes"], {0, 1, 2, 3})

    def test_passive_reference_is_reassigned_from_multi_pin_body(self):
        r527 = {
            "text": "R527",
            "color": "#000000",
            "x": 20.0,
            "y": 11.0,
            "x1": 22.0,
            "y1": 12.0,
            "size": 1.0,
            "angle": 0,
        }
        u7 = {
            "text": "U7",
            "color": "#000000",
            "x": 10.0,
            "y": 3.0,
            "x1": 12.0,
            "y1": 4.0,
            "size": 1.0,
            "angle": 0,
        }
        wrong_component = component("R527")
        wrong_component["reference_text"] = r527
        wrong_component["pins"] = [
            {
                "number": str(number),
                "hot": {"x": 8.0, "y": 10.0 + number},
                "other": {"x": 10.0, "y": 10.0 + number},
                "length": 2.0,
            }
            for number in range(1, 4)
        ]
        page = {
            "lines": [
                line(pdf2kicad.BODY_COLOR, 20.0, 10.0, 22.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 18.0, 10.0, 20.0, 10.0),
                line(pdf2kicad.PIN_COLOR, 22.0, 10.0, 24.0, 10.0),
            ],
            "rectangles": [],
            "curves": [],
            "texts": [r527, u7],
            "decoded": {
                "components": [wrong_component],
                "wires": [],
            },
        }

        components, _consumed_texts, _consumed_lines = (
            pdf2kicad.decode_components(page)
        )
        by_reference = {item["reference"]: item for item in components}

        self.assertEqual(len(by_reference["U7"]["pins"]), 3)
        self.assertEqual(len(by_reference["R527"]["pins"]), 2)

    def test_dense_rotated_capacitor_values_are_paired_globally(self):
        def text(value, x, y, x1, y1):
            return {
                "text": value,
                "color": "#000000",
                "x": x,
                "y": y,
                "x1": x1,
                "y1": y1,
                "size": 1.15,
                "angle": 90,
            }

        c41_reference = text("C41", 10.0, 10.0, 11.3, 12.1)
        c42_reference = text("C42", 13.8, 10.0, 15.1, 12.1)
        c41_value = text(
            "0.22u/16V/0603/X5R",
            11.3,
            5.0,
            12.6,
            15.0,
        )
        c42_value = text(
            "1u/6.3V/0603",
            15.1,
            5.5,
            16.4,
            14.5,
        )
        components = [
            {"reference": "C41", "reference_text": c41_reference},
            {"reference": "C42", "reference_text": c42_reference},
        ]
        consumed = {
            pdf2kicad._text_key(c41_reference),
            pdf2kicad._text_key(c42_reference),
        }

        pdf2kicad.assign_values(
            {
                "texts": [
                    c42_value,
                    c41_reference,
                    c41_value,
                    c42_reference,
                ],
            },
            components,
            consumed,
        )

        self.assertEqual(components[0]["value"], c41_value["text"])
        self.assertEqual(components[1]["value"], c42_value["text"])
        self.assertIn(pdf2kicad._text_key(c41_value), consumed)
        self.assertIn(pdf2kicad._text_key(c42_value), consumed)

    def test_adjacent_capacitor_does_not_steal_previous_value(self):
        def text(value, x, y, x1, y1):
            return {
                "text": value,
                "color": "#000000",
                "x": x,
                "y": y,
                "x1": x1,
                "y1": y1,
                "size": 1.15,
                "angle": 90,
            }

        c58_reference = text("C58", 10.0, 10.0, 11.3, 11.5)
        c58_value = text(
            "0.22u/16V/0603/X5R",
            11.3,
            6.3,
            12.6,
            16.3,
        )
        c59_reference = text("C59", 11.3, 20.2, 12.6, 21.7)
        c59_value = text(
            "0.22u/16V/0603/X5R",
            12.6,
            17.7,
            13.9,
            27.7,
        )
        components = [
            {
                "reference": "C58",
                "reference_text": c58_reference,
                "bbox": {
                    "x0": 9.3,
                    "y0": 8.7,
                    "x1": 10.6,
                    "y1": 10.0,
                },
            },
            {
                "reference": "C59",
                "reference_text": c59_reference,
                "bbox": {
                    "x0": 9.3,
                    "y0": 20.1,
                    "x1": 10.6,
                    "y1": 21.4,
                },
            },
        ]
        consumed = {
            pdf2kicad._text_key(c58_reference),
            pdf2kicad._text_key(c59_reference),
        }

        pdf2kicad.assign_values(
            {
                "texts": [
                    c59_reference,
                    c58_value,
                    c58_reference,
                    c59_value,
                ],
            },
            components,
            consumed,
        )

        self.assertIs(components[0]["value_text"], c58_value)
        self.assertIs(components[1]["value_text"], c59_value)

    def test_stacked_capacitors_prefer_value_after_own_reference(self):
        c471_reference = self.semantic_text(
            "C471", 10.0, 12.5, 12.8, 13.8
        )
        c471_value = self.semantic_text(
            "47u/6.3V/1608 *DNP",
            10.0,
            13.8,
            20.3,
            15.1,
        )
        c475_reference = self.semantic_text(
            "C475", 10.0, 10.0, 12.8, 11.3
        )
        c475_value = self.semantic_text(
            "47u/6.3V/1608 *DNP",
            10.0,
            11.3,
            20.3,
            12.5,
        )
        components = [
            {
                "reference": "C471",
                "reference_text": c471_reference,
                "bbox": {
                    "x0": 8.1,
                    "y0": 12.5,
                    "x1": 9.4,
                    "y1": 13.7,
                },
            },
            {
                "reference": "C475",
                "reference_text": c475_reference,
                "bbox": {
                    "x0": 5.6,
                    "y0": 11.2,
                    "x1": 6.8,
                    "y1": 12.5,
                },
            },
        ]
        consumed = {
            pdf2kicad._text_key(c471_reference),
            pdf2kicad._text_key(c475_reference),
        }

        pdf2kicad.assign_values(
            {
                "texts": [
                    c471_reference,
                    c475_value,
                    c475_reference,
                    c471_value,
                ],
                "decoded": {"wires": []},
            },
            components,
            consumed,
        )

        self.assertIs(components[0]["value_text"], c471_value)
        self.assertIs(components[1]["value_text"], c475_value)

    def test_passive_value_does_not_consume_nearby_net_label(self):
        reference = {
            "text": "R23",
            "color": "#000000",
            "x": 20.0,
            "y": 10.0,
            "x1": 22.0,
            "y1": 11.0,
            "size": 1.0,
            "angle": 0,
        }
        net_label = {
            "text": "AUX3_SEL1_N",
            "color": "#000000",
            "x": 20.0,
            "y": 11.0,
            "x1": 28.0,
            "y1": 12.0,
            "size": 1.0,
            "angle": 0,
        }
        value = {
            "text": "10K/0603",
            "color": "#000000",
            "x": 24.0,
            "y": 10.0,
            "x1": 29.0,
            "y1": 11.0,
            "size": 1.0,
            "angle": 0,
        }
        component_data = {
            "reference": "R23",
            "reference_text": reference,
            "bbox": {"x0": 21.0, "y0": 9.5, "x1": 24.0, "y1": 10.5},
        }
        consumed = {pdf2kicad._text_key(reference)}
        page = {
            "texts": [reference, net_label, value],
            "decoded": {
                "wires": [{
                    "start": {"x": 18.0, "y": 12.16},
                    "end": {"x": 30.0, "y": 12.16},
                }],
            },
        }

        pdf2kicad.assign_values(page, [component_data], consumed)

        self.assertEqual(component_data["value"], "10K/0603")
        self.assertNotIn(pdf2kicad._text_key(net_label), consumed)

    def test_symmetric_two_pin_parts_hide_pin_numbers(self):
        symmetric = {
            "reference": "R1",
            "value": "10k",
            "bbox": {"x0": 10.0, "y0": 9.0, "x1": 12.0, "y1": 11.0},
            "body_lines": [],
            "pins": [
                {
                    "number": "1",
                    "hot": {"x": 8.0, "y": 10.0},
                    "other": {"x": 10.0, "y": 10.0},
                    "length": 2.0,
                },
                {
                    "number": "2",
                    "hot": {"x": 14.0, "y": 10.0},
                    "other": {"x": 12.0, "y": 10.0},
                    "length": 2.0,
                },
            ],
        }
        asymmetric = copy.deepcopy(symmetric)
        asymmetric["reference"] = "SW1"
        asymmetric["pins"][1]["hot"]["y"] = 12.0
        asymmetric["pins"][1]["other"]["y"] = 12.0

        for reference in ("R1", "C1", "L1"):
            with self.subTest(reference=reference):
                symmetric["reference"] = reference
                hidden = pdf2kicad._symbol_definition(
                    pdf2kicad.UuidFactory(reference.encode()),
                    pdf2kicad.coordinate_transform("A4"),
                    symmetric,
                    f"pdf2kicad:{reference}",
                )
                self.assertIn("(pin_numbers hide)", hidden)
        visible = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"asymmetric"),
            pdf2kicad.coordinate_transform("A4"),
            asymmetric,
            "pdf2kicad:SW1",
        )

        self.assertNotIn("(pin_numbers hide)", visible)

    def test_one_pin_part_hides_pin_number(self):
        one_pin = component("TP1")
        rendered = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"one-pin"),
            pdf2kicad.coordinate_transform("A4"),
            one_pin,
            "pdf2kicad:TP1",
        )

        self.assertIn("(pin_numbers hide)", rendered)

    def test_uuid_factory_is_deterministic(self):
        first = pdf2kicad.UuidFactory(b"fixture")
        second = pdf2kicad.UuidFactory(b"fixture")
        self.assertEqual(
            [first.new("wire"), first.new("symbol")],
            [second.new("wire"), second.new("symbol")],
        )

    def test_project_file_is_valid_json(self):
        project = json.loads(pdf2kicad.project_file("example"))
        self.assertEqual(project["meta"]["filename"], "example.kicad_pro")
        self.assertEqual(project["meta"]["version"], 3)
        self.assertNotIn(
            "page_layout_descr_file",
            project["schematic"],
        )

    def test_project_file_references_generated_worksheet(self):
        project = json.loads(
            pdf2kicad.project_file("example", "example.kicad_wks")
        )
        self.assertEqual(
            project["schematic"]["page_layout_descr_file"],
            "example.kicad_wks",
        )

    def test_root_sheets_have_complete_project_instances(self):
        root = pdf2kicad.render_root(
            pdf2kicad.UuidFactory(b"root"),
            "example",
            ["01_A.kicad_sch", "02_B.kicad_sch"],
            ["01_A", "02_B"],
            "root-uuid",
            ["sheet-a", "sheet-b"],
        )

        self.assertIn('(uuid "root-uuid")', root)
        self.assertIn('(uuid "sheet-a")', root)
        self.assertIn('(uuid "sheet-b")', root)
        self.assertEqual(root.count('(project "example"'), 2)
        self.assertEqual(root.count('(path "/root-uuid"'), 2)
        self.assertIn('(page "2")', root)
        self.assertIn('(page "3")', root)


class MultiUnitTests(unittest.TestCase):
    def test_sequential_suffixes_across_pages_become_units(self):
        unit_a = component("U12A", "1")
        unit_b = component("U12B", "2")
        unit_c = component("U12C", "3")
        groups = pdf2kicad.detect_multi_units(
            [
                {"components": [unit_a]},
                {"components": [unit_b, unit_c]},
            ]
        )

        self.assertEqual(list(groups), ["U12"])
        self.assertEqual([item["reference"] for item in groups["U12"]], ["U12"] * 3)
        self.assertEqual(
            [item["source_reference"] for item in groups["U12"]],
            ["U12A", "U12B", "U12C"],
        )
        self.assertEqual([item["unit"] for item in groups["U12"]], [1, 2, 3])

    def test_gaps_duplicates_and_bare_references_are_not_merged(self):
        components = [
            component("U1A"),
            component("U1C"),
            component("U2A"),
            component("U2B"),
            component("U2B"),
            component("U3"),
            component("U3A"),
            component("U3B"),
            component("U4A"),
        ]
        groups = pdf2kicad.detect_multi_units([{"components": components}])
        self.assertEqual(groups, {})
        self.assertEqual([item["reference"] for item in components], [
            "U1A", "U1C", "U2A", "U2B", "U2B",
            "U3", "U3A", "U3B", "U4A",
        ])

    def test_multi_unit_library_and_placements_use_base_reference(self):
        transform = pdf2kicad.coordinate_transform("A2")
        unit_a = component("U7A", "1")
        unit_b = component("U7B", "2")
        groups = pdf2kicad.detect_multi_units(
            [{"components": [unit_a, unit_b]}]
        )
        for member in groups["U7"]:
            member["_transform"] = transform
        units = [
            (member["unit"], member["_transform"], member)
            for member in groups["U7"]
        ]

        definition = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"multi-unit"),
            transform,
            unit_a,
            "pdf2kicad:U7_multi",
            units=units,
        )
        placement_a = pdf2kicad._component_instance(
            pdf2kicad.UuidFactory(b"unit-a"),
            transform,
            unit_a,
            "pdf2kicad:U7_multi",
            "example",
            "/root/sheet",
        )
        placement_b = pdf2kicad._component_instance(
            pdf2kicad.UuidFactory(b"unit-b"),
            transform,
            unit_b,
            "pdf2kicad:U7_multi",
        )

        self.assertIn('(symbol "U7_multi_1_0"', definition)
        self.assertIn('(symbol "U7_multi_1_1"', definition)
        self.assertIn('(symbol "U7_multi_2_0"', definition)
        self.assertIn('(symbol "U7_multi_2_1"', definition)
        self.assertIn('(property "Reference" "U7"', placement_a)
        self.assertIn("\t\t(unit 1)\n", placement_a)
        self.assertIn('(project "example"', placement_a)
        self.assertIn('(path "/root/sheet"', placement_a)
        self.assertIn('(property "Reference" "U7"', placement_b)
        self.assertIn("\t\t(unit 2)\n", placement_b)


class CustomSymbolNamingTests(unittest.TestCase):
    @staticmethod
    def render(*parts):
        return pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"value-based-symbol-names"),
            {"lines": [], "rectangles": [], "curves": [], "texts": []},
            {
                "components": list(parts),
                "wires": [],
                "power_ports": [],
                "global_labels": [],
                "local_labels": [],
                "consumed_texts": set(),
                "semantic_lines": set(),
                "semantic_rectangles": set(),
                "semantic_curves": set(),
                "worksheet": None,
            },
            pdf2kicad.coordinate_transform("A4"),
            "Value-based symbol names",
            False,
        )

    def test_custom_library_entry_uses_component_value(self):
        part = component("U53")
        part["value"] = "EXU2041S"

        rendered = self.render(part)

        self.assertIn('(symbol "pdf2kicad:EXU2041S"', rendered)
        self.assertIn('(lib_id "pdf2kicad:EXU2041S")', rendered)
        self.assertNotIn("pdf2kicad:U53_1", rendered)

    def test_repeated_and_unsafe_values_get_deterministic_suffixes(self):
        first = component("U1")
        first["value"] = "Sensor/ADC bridge"
        second = component("U2")
        second["value"] = "Sensor/ADC bridge"
        colliding_suffix = component("U3")
        colliding_suffix["value"] = "Sensor_ADC_bridge_2"

        rendered = self.render(first, second, colliding_suffix)

        self.assertIn('(lib_id "pdf2kicad:Sensor_ADC_bridge")', rendered)
        self.assertIn('(lib_id "pdf2kicad:Sensor_ADC_bridge_2")', rendered)
        self.assertIn('(lib_id "pdf2kicad:Sensor_ADC_bridge_2_2")', rendered)

    def test_multi_unit_members_share_the_value_based_name(self):
        unit_a = component("U7A")
        unit_a["value"] = "Controller"
        unit_b = component("U7B")
        unit_b["value"] = "Controller"
        pdf2kicad.detect_multi_units(
            [{"components": [unit_a, unit_b]}]
        )

        self.assertEqual(
            pdf2kicad._component_lib_ids([unit_a, unit_b]),
            ["pdf2kicad:Controller", "pdf2kicad:Controller"],
        )


def power_symbol_points(definition):
    """The points of a power symbol's body, Y up."""
    return [
        (float(x), float(y))
        for unit in synthetic_checks.children(definition, "symbol")
        for body in synthetic_checks.children(unit, "polyline")
        for _xy, x, y in synthetic_checks.children(
            synthetic_checks.child(body, "pts"), "xy"
        )
    ]


def drawn_power_ways(ports):
    """The way that the symbol of each port points on a sheet of them.

    It is that of the points of the symbol's body on the sheet, turned by the
    symbol's angle there.
    """
    sheet = synthetic_checks.parse_sexpr(pdf2kicad.render_page(
        pdf2kicad.UuidFactory(b"power-ways"),
        {"lines": [], "rectangles": [], "curves": [], "texts": []},
        {
            "components": [],
            "wires": [],
            "power_ports": ports,
            "global_labels": [],
            "local_labels": [],
            "consumed_texts": set(),
            "semantic_lines": set(),
            "semantic_rectangles": set(),
            "semantic_curves": set(),
            "worksheet": None,
        },
        pdf2kicad.coordinate_transform("A4"),
        "Power ways",
        False,
    ))
    definitions = {
        definition[1]: definition
        for definition in synthetic_checks.children(
            synthetic_checks.child(sheet, "lib_symbols"), "symbol"
        )
    }
    ways = []
    for symbol in synthetic_checks.children(sheet, "symbol"):
        _x, _y, angle = synthetic_checks._at(symbol)
        lib_id = synthetic_checks.child(symbol, "lib_id")[1]
        placed = [
            synthetic_checks._place((0.0, 0.0, angle), point)
            for point in power_symbol_points(definitions[lib_id])
        ]
        x, y = (sum(values) for values in zip(*placed))
        ways.append({
            (0, -1): "up", (0, 1): "down", (-1, 0): "left", (1, 0): "right",
        }[(x > 0) - (x < 0), (y > 0) - (y < 0)])
    return ways


class PowerSymbolTests(unittest.TestCase):
    def test_supply_bar_is_consumed_and_becomes_native_power_symbol(self):
        power_text = {
            "text": "VRAIL_A",
            "color": "#000000",
            "x": 7.0,
            "y": 6.0,
            "x1": 13.0,
            "y1": 7.2,
            "size": 1.15,
            "angle": 0,
        }
        page = {
            "lines": [
                line("#000000", 10.0, 8.73, 10.0, 10.0),
                line("#000000", 9.365, 8.73, 10.635, 8.73),
            ],
            "texts": [power_text],
            "decoded": {
                "components": [{}],
                "worksheet": None,
            },
        }
        consumed_texts = set()
        consumed_lines = set()

        ports = pdf2kicad.decode_power_ports(
            page,
            [],
            consumed_texts,
            consumed_lines,
        )

        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0]["name"], "VRAIL_A")
        self.assertEqual(ports[0]["glyph"], "supply")
        self.assertEqual(ports[0]["angle"], 0)
        self.assertEqual(consumed_lines, {0, 1})
        self.assertEqual(
            consumed_texts,
            {pdf2kicad._text_key(power_text)},
        )

        ports[0]["reference"] = "#PWR0001"
        definition = pdf2kicad._power_symbol_definition(ports[0])
        placement = pdf2kicad._power_symbol_instance(
            pdf2kicad.UuidFactory(b"supply"),
            pdf2kicad.coordinate_transform("A4"),
            ports[0],
            "example",
            "/root/sheet",
        )
        self.assertIn('(symbol "power:VCC"', definition)
        self.assertIn("(power global)", definition)
        self.assertIn("(pin power_in line", definition)
        self.assertIn('(lib_id "power:VCC")', placement)
        self.assertIn('(property "Value" "VRAIL_A"', placement)
        self.assertIn('(reference "#PWR0001")', placement)
        self.assertIn('(project "example"', placement)
        self.assertIn('(path "/root/sheet"', placement)
        self.assertNotIn("(global_label", placement)

        rendered = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"supply-page"),
            {
                **page,
                "rectangles": [],
                "curves": [],
            },
            {
                "components": [],
                "wires": [],
                "power_ports": ports,
                "global_labels": [],
                "local_labels": [],
                "consumed_texts": consumed_texts,
                "semantic_lines": consumed_lines,
                "semantic_rectangles": set(),
                "semantic_curves": set(),
                "worksheet": None,
            },
            pdf2kicad.coordinate_transform("A4"),
            "Power symbol",
            True,
        )
        self.assertNotIn("(global_label", rendered)
        self.assertNotIn('(text "VRAIL_A"', rendered)
        self.assertNotIn("(color 0 0 0 1)", rendered)

    # The ways a supply port points, and its angles in KiCad.
    SUPPLY_WAYS = {"up": 0, "left": 90, "down": 180, "right": 270}

    @staticmethod
    def printed(value, x, y, angle=0, size=1.15):
        """A black text in the middle of which is (x, y)."""
        half = len(value) * size * 0.28, size * 0.52
        if angle in (90, 270):
            half = half[::-1]
        return {
            "text": value, "color": "#000000", "size": size, "angle": angle,
            "x": x - half[0], "y": y - half[1],
            "x1": x + half[0], "y1": y + half[1],
        }

    @classmethod
    def supply(cls, name, x, y, way="up", angle=0):
        """The stem, the bar and the name of a supply port at (x, y)."""
        dx, dy = {
            "up": (0, -1), "left": (-1, 0), "down": (0, 1), "right": (1, 0),
        }[way]
        bar_x, bar_y = x + 1.27 * dx, y + 1.27 * dy
        text = cls.printed(name, 0.0, 0.0, angle)
        gap = 0.7 + (text["x1"] if dx else text["y1"])
        return [
            line("#000000", x, y, bar_x, bar_y),
            line("#000000", bar_x - 0.635 * dy, bar_y - 0.635 * dx,
                 bar_x + 0.635 * dy, bar_y + 0.635 * dx),
        ], cls.printed(name, bar_x + gap * dx, bar_y + gap * dy, angle)

    @staticmethod
    def supply_ports(*supplies, texts=(), taken=(), **shapes):
        """The names of the ports by hot point, and the texts they take.

        The texts in ``taken`` were taken before, by a part.
        """
        page = {
            "lines": [item for lines, _text in supplies for item in lines],
            "texts": [text for _lines, text in supplies] + [*texts, *taken],
            "decoded": {"components": [{}], "worksheet": None},
            **shapes,
        }
        consumed_texts = set(map(pdf2kicad._text_key, taken))
        ports = pdf2kicad.decode_power_ports(page, [], consumed_texts, set())
        return (
            {
                (round(port["point"][0], 2), round(port["point"][1], 2)):
                    port["name"]
                for port in ports
            },
            {text["text"] for text in page["texts"]
             if pdf2kicad._text_key(text) in consumed_texts
             and text not in taken},
        )

    def test_supply_name_may_begin_with_a_minus_sign(self):
        for name in ("-12V", "-5V_A", "-3.3V", "-BATT", "-VSW", "-15"):
            for way, expected in self.SUPPLY_WAYS.items():
                for angle in (0, 90):
                    lines, text = self.supply(name, 30.0, 20.0, way, angle)
                    end = lines[0]["x2"] - 30.0, lines[0]["y2"] - 20.0
                    net = wire(
                        30.0, 20.0, 30.0 - 4 * end[0], 20.0 - 4 * end[1]
                    )
                    consumed_texts, consumed_lines = set(), set()
                    with self.subTest(name=name, way=way, angle=angle):
                        ports = pdf2kicad.decode_power_ports(
                            {"lines": lines, "texts": [text]},
                            [net],
                            consumed_texts,
                            consumed_lines,
                        )
                        self.assertEqual(
                            [(port["name"], port["glyph"], port["angle"],
                              port["point"]) for port in ports],
                            [(name, "supply", expected, (30.0, 20.0))],
                        )
                        self.assertEqual(
                            consumed_texts, {pdf2kicad._text_key(text)}
                        )
                        self.assertEqual(consumed_lines, {0, 1})

    def test_text_that_only_begins_with_a_minus_sign_is_no_supply_name(self):
        # Marks of pins and capacitors, a tolerance, dashes and notes.
        for value in ("-", "--", "-+", "->", "-5%", "-12V 2A", "- 12V"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.supply_ports(self.supply(value, 30.0, 20.0)),
                    ({}, set()),
                )

    def test_minus_text_of_another_color_is_no_supply_name(self):
        lines, text = self.supply("-INV", 30.0, 20.0)
        text["color"] = pdf_dump.PIN_NAME_COLOR
        self.assertEqual(self.supply_ports((lines, text)), ({}, set()))

    def test_minus_text_beside_the_name_of_a_supply_is_left(self):
        for name in ("VRAIL_A", "+5V"):
            for x, y in ((30.0, 14.0), (33.5, 17.0), (27.0, 11.0)):
                with self.subTest(name=name, x=x, y=y):
                    self.assertEqual(
                        self.supply_ports(
                            self.supply(name, 30.0, 20.0),
                            texts=[self.printed("-12V", x, y)],
                        ),
                        ({(30.0, 20.0): name}, {name}),
                    )

    def test_minus_text_beside_a_name_that_is_not_read_is_left(self):
        # The port's own name is of no shape that is read.  The other text is
        # a value, a note, or the name of a port that is not drawn as a bar.
        for value in ("-12V", "-5V_A", "-40C", "-DNP"):
            for x, y in ((30.0, 14.0), (33.5, 17.0), (27.0, 11.0)):
                with self.subTest(value=value, x=x, y=y):
                    self.assertEqual(
                        self.supply_ports(
                            self.supply("12V (S)", 30.0, 20.0),
                            texts=[self.printed(value, x, y)],
                        ),
                        ({}, set()),
                    )

    def test_supply_name_may_begin_with_a_digit(self):
        for name in (
            "12V", "5V", "3V3", "3.3V", "0V", "1P8V", "3D3V_S0", "12V_RTN",
            "5VSB", "24V-IN", "48V+", "12VDC", "1.5KV",
        ):
            for way, expected in self.SUPPLY_WAYS.items():
                for angle in (0, 90):
                    lines, text = self.supply(name, 30.0, 20.0, way, angle)
                    end = lines[0]["x2"] - 30.0, lines[0]["y2"] - 20.0
                    net = wire(
                        30.0, 20.0, 30.0 - 4 * end[0], 20.0 - 4 * end[1]
                    )
                    consumed_texts, consumed_lines = set(), set()
                    with self.subTest(name=name, way=way, angle=angle):
                        ports = pdf2kicad.decode_power_ports(
                            {"lines": lines, "texts": [text]},
                            [net],
                            consumed_texts,
                            consumed_lines,
                        )
                        self.assertEqual(
                            [(port["name"], port["glyph"], port["angle"],
                              port["point"]) for port in ports],
                            [(name, "supply", expected, (30.0, 20.0))],
                        )
                        self.assertEqual(
                            consumed_texts, {pdf2kicad._text_key(text)}
                        )
                        self.assertEqual(consumed_lines, {0, 1})

    # Values, ratings with more to them, part numbers, pin numbers, a page
    # reference, notes, and names that run together.
    DIGIT_TEXTS = (
        "10K", "4K7", "100nF", "2.2uF", "2.2uF/6.3V", "10uF-16V", "0603",
        "1%", "16V/X7R", "16V10%", "10mV", "7", "42", "1X5819", "74XY14",
        "<2>", "100MHz", "9V-36V", "12V/2A", "12V 2A", "12 V", "3.3", "0R",
        "12V5V", "3V312V_RTN", "12V_RTN5V",
    )

    def test_text_that_only_begins_with_a_digit_is_no_supply_name(self):
        for value in self.DIGIT_TEXTS:
            with self.subTest(value=value):
                self.assertEqual(
                    self.supply_ports(self.supply(value, 30.0, 20.0)),
                    ({}, set()),
                )
            for name in ("+5V", "VRAIL_A"):
                for x, y in ((30.0, 15.0), (33.5, 17.0), (27.0, 11.0)):
                    with self.subTest(value=value, name=name, x=x, y=y):
                        self.assertEqual(
                            self.supply_ports(
                                self.supply(value, 30.0, 20.0),
                                texts=[self.printed(name, x, y)],
                            ),
                            ({(30.0, 20.0): name}, {name}),
                        )

    def test_digit_text_of_another_color_is_no_supply_name(self):
        lines, text = self.supply("3V3", 30.0, 20.0)
        text["color"] = pdf_dump.PIN_NAME_COLOR
        self.assertEqual(self.supply_ports((lines, text)), ({}, set()))

    def test_voltage_beside_the_name_of_a_supply_is_left(self):
        for name in ("VRAIL_A", "+5V", "-5V", "3V3"):
            for value in ("12V", "16V", "12V_RTN"):
                for x, y in ((30.0, 14.0), (33.5, 17.0), (27.0, 11.0)):
                    with self.subTest(name=name, value=value, x=x, y=y):
                        self.assertEqual(
                            self.supply_ports(
                                self.supply(name, 30.0, 20.0),
                                texts=[self.printed(value, x, y)],
                            ),
                            ({(30.0, 20.0): name}, {name}),
                        )

    @staticmethod
    def capacitor(x, y, across=False):
        """The strokes of a capacitor in the middle of which is (x, y)."""
        strokes = [
            (pdf_dump.BODY_COLOR, -0.5, -1.27, -0.5, 1.27),
            (pdf_dump.BODY_COLOR, 0.5, -1.27, 0.5, 1.27),
            (pdf_dump.PIN_COLOR, -3.0, 0.0, -0.5, 0.0),
            (pdf_dump.PIN_COLOR, 0.5, 0.0, 3.0, 0.0),
        ]
        if not across:
            strokes = [(color, y1, x1, y2, x2)
                       for color, x1, y1, x2, y2 in strokes]
        return [
            line(color, x + x1, y + y1, x + x2, y + y2)
            for color, x1, y1, x2, y2 in strokes
        ]

    def test_rating_of_a_part_is_no_supply_name(self):
        # A bar without a name, and the rating or the value of a part 0.73
        # beyond it, nearer to the part or to another text of the part.
        printed = self.printed
        unnamed = self.supply(" ", 30.0, 20.0)
        body, pin = pdf_dump.BODY_COLOR, pdf_dump.PIN_COLOR
        box = {"x0": 25.0, "y0": 10.0, "x1": 35.0, "y1": 18.3}
        beside = {
            "value": {"texts": [printed("10uF", 30.0, 16.0)]},
            "package": {"texts": [printed("0603", 30.0, 16.0)]},
            "tolerance": {"texts": [printed("5%", 30.0, 16.0)]},
            "current": {"texts": [printed("500mA", 30.0, 16.0)]},
            "designator": {"taken": [printed("C7", 30.0, 16.0)]},
            "pin name": {"taken": [printed("CH_A", 30.0, 16.0)]},
            "capacitor": {"strokes": self.capacitor(27.3, 17.4)},
            "pin": {"strokes": [line(pin, 25.0, 16.5, 35.0, 16.5)]},
            "box": {"rectangles": [{**box, "color": body}]},
            "circle": {"curves": [{
                "points": [[25.0, 15.5], [30.0, 16.5], [35.0, 15.5]],
                "color": body,
            }]},
        }
        for part, given in beside.items():
            given = {"strokes": [], "texts": [], **given}
            strokes, texts = given.pop("strokes"), given.pop("texts")
            for value in ("16V", "6.3V", "5V1", "50VDC"):
                rating = printed(value, 30.0, 17.4)
                with self.subTest(part=part, value=value):
                    self.assertEqual(
                        self.supply_ports(
                            unnamed, (strokes, rating), texts=texts, **given
                        ),
                        ({}, set()),
                    )
                    self.assertEqual(
                        self.supply_ports(
                            unnamed, (strokes, rating),
                            texts=[*texts, printed("+5V", 33.0, 16.0)],
                            **given,
                        ),
                        ({(30.0, 20.0): "+5V"}, {"+5V"}),
                    )

        # A rating that is printed over the bar.
        self.assertEqual(
            self.supply_ports(
                unnamed, ([], printed("16V", 30.0, 18.5)),
                texts=[printed("10uF", 30.0, 17.4)],
            ),
            ({}, set()),
        )
        # A designator that no part has taken is read as a name, as before.
        _ports, texts = self.supply_ports(
            unnamed, ([], printed("16V", 30.0, 17.4)),
            texts=[printed("C7", 30.0, 16.0)],
        )
        self.assertNotIn("16V", texts)

    def test_voltage_is_a_supply_name_beside_farther_parts(self):
        # The name is 0.7 from the bar, and farther from the parts.
        printed = self.printed
        body = pdf_dump.BODY_COLOR
        frame = {"x0": 20.0, "y0": 10.0, "x1": 40.0, "y1": 30.0}
        for strokes, texts, shapes in (
            (self.capacitor(30.0, 12.0, across=True),
             [printed("10uF", 30.0, 14.8), printed("16V", 30.0, 10.0)], {}),
            (self.capacitor(27.0, 17.4), [printed("16V", 26.0, 14.0)], {}),
            (self.capacitor(30.0, 23.0), [printed("10uF", 34.0, 22.5)], {}),
            ([], [], {"rectangles": [{**frame, "color": body}]}),
            ([line("#808080", 25.0, 16.5, 35.0, 16.5)], [], {}),
            ([], [printed("5V", 30.0, 16.0)], {}),
            ([], [printed("P5V", 30.0, 16.0)], {}),
        ):
            for name in ("12V", "3V3"):
                with self.subTest(
                    strokes=strokes, texts=texts, shapes=shapes, name=name
                ):
                    self.assertEqual(
                        self.supply_ports(
                            self.supply(name, 30.0, 20.0),
                            (strokes, printed("0603", 34.0, 24.5)),
                            texts=texts, **shapes,
                        ),
                        ({(30.0, 20.0): name}, {name}),
                    )

    def test_voltage_with_more_to_it_is_no_rating(self):
        for name in ("12V_RTN", "5VSB", "3V3_AUX"):
            with self.subTest(name=name):
                self.assertEqual(
                    self.supply_ports(
                        self.supply(name, 30.0, 20.0),
                        taken=[self.printed("R12", 30.0, 16.0)],
                    ),
                    ({(30.0, 20.0): name}, {name}),
                )

    def test_texts_of_a_part_may_be_nearer_than_the_supply_name(self):
        # The last line of a part's texts ends beside the port.
        for value in ("X5R", "0603", "10uF", "1%"):
            text = self.printed(value, 30.4 + 0.322 * len(value), 21.2)
            with self.subTest(value=value):
                self.assertEqual(
                    self.supply_ports(
                        self.supply("12V_RTN", 30.0, 20.0, "down"),
                        texts=[text],
                    ),
                    ({(30.0, 20.0): "12V_RTN"}, {"12V_RTN"}),
                )

    def test_voltage_that_is_a_text_of_a_part_is_no_supply_name(self):
        lines, text = self.supply("12V_RTN", 30.0, 20.0)
        self.assertEqual(
            self.supply_ports(
                (lines, self.printed("+5V", 33.0, 16.0)), taken=[text]
            ),
            ({(30.0, 20.0): "+5V"}, {"+5V"}),
        )

    def test_supplies_on_adjacent_pins_keep_their_names(self):
        for names in (
            ("12V", "-12V", "+12V", "-5V_A", "+5V", "-5V"),
            ("+5V", "5V", "-5V", "3V3", "12V", "+12V", "12V_RTN"),
            ("5V", "+5V"),
            ("VDD1", "VCC3", "P3V3", "V5", "VBAT2", "N12V", "P5V"),
            ("+5V", "+5V", "VDD1", "+5V", "-5V", "-5V"),
        ):
            for way in self.SUPPLY_WAYS:
                dx, dy = (0.0, 2.54) if way in ("left", "right") else (
                    5.08, 0.0
                )
                points = [
                    (round(30.0 + dx * number, 2),
                     round(20.0 + dy * number, 2))
                    for number in range(len(names))
                ]
                supplies = [
                    self.supply(name, *point, way)
                    for name, point in zip(names, points)
                ]
                for step in (1, -1):
                    with self.subTest(names=names, way=way, step=step):
                        self.assertEqual(
                            self.supply_ports(*supplies[::step]),
                            (dict(zip(points, names)), {*names}),
                        )

    def test_supply_drawn_twice_does_not_take_the_next_name(self):
        positive = self.supply("+12V", 30.0, 22.54, "right")
        for name in ("-12V", "12V", "12V_RTN", "+5V", "VDD1"):
            first = self.supply(name, 30.0, 20.0, "right")
            with self.subTest(name=name):
                self.assertEqual(
                    self.supply_ports(first, first, positive),
                    ({(30.0, 20.0): name, (30.0, 22.54): "+12V"},
                     {name, "+12V"}),
                )

    def test_supply_drawn_twice_takes_one_text(self):
        # Nor does it take a net label or a part's value.
        loose = [
            self.printed("SYN_OUT", x, y)
            for x in (27.0, 33.0) for y in (17.0, 23.0)
        ]
        for name in ("+5V", "-5V", "5V", "VRAIL_A"):
            for way in self.SUPPLY_WAYS:
                supply = self.supply(name, 30.0, 20.0, way)
                for shift in (0.0, 0.05, -0.05):
                    point = (30.0 + shift, 20.0 + shift)
                    again = self.supply(" ", *point, way)
                    with self.subTest(name=name, way=way, shift=shift):
                        self.assertEqual(
                            self.supply_ports(supply, again, texts=loose),
                            ({(30.0, 20.0): name}, {name}),
                        )
                        self.assertEqual(
                            self.supply_ports(again, supply, texts=loose),
                            ({point: name}, {name}),
                        )

    def test_supplies_whose_bars_coincide_keep_their_names(self):
        # One points up and the other down, and the names are beside them.
        upper, _text = self.supply(" ", 30.0, 20.0, "up")
        lower, _text = self.supply(" ", 30.0, 17.46, "down")
        supplies = [
            (upper, self.printed("+5V", 32.5, 18.1)),
            (lower, self.printed("VDD1", 32.5, 19.4)),
        ]
        for step in (1, -1):
            with self.subTest(step=step):
                self.assertEqual(
                    self.supply_ports(*supplies[::step]),
                    ({(30.0, 20.0): "+5V", (30.0, 17.46): "VDD1"},
                     {"+5V", "VDD1"}),
                )

    def test_supply_without_a_name_does_not_take_a_voltage_next_to_it(self):
        for way in self.SUPPLY_WAYS:
            dx, dy = (0.0, 2.54) if way in ("left", "right") else (2.54, 0.0)
            supplies = [
                self.supply("12V", 30.0, 20.0, way),
                self.supply(" ", 30.0 + dx, 20.0 + dy, way),
                self.supply("5V", 30.0 + 2 * dx, 20.0 + 2 * dy, way),
            ]
            for step in (1, -1):
                with self.subTest(way=way, step=step):
                    self.assertEqual(
                        self.supply_ports(*supplies[::step]),
                        ({(30.0, 20.0): "12V",
                          (30.0 + 2 * dx, 20.0 + 2 * dy): "5V"},
                         {"12V", "5V"}),
                    )

    def test_supply_next_to_a_voltage_does_not_take_the_name_after_it(self):
        # Neither the voltage nor the name is the one of the middle bar.
        supplies = [
            self.supply("12V", 30.0, 20.0, "right"),
            self.supply(" ", 30.0, 22.54, "right"),
            self.supply("+5V", 30.0, 25.5, "right"),
        ]
        for order in ((0, 1, 2), (1, 2, 0), (2, 1, 0)):
            with self.subTest(order=order):
                self.assertEqual(
                    self.supply_ports(*(supplies[item] for item in order)),
                    ({(30.0, 20.0): "12V", (30.0, 25.5): "+5V"},
                     {"12V", "+5V"}),
                )

    def test_name_over_a_wide_voltage_is_the_one_of_its_own_bar(self):
        # The wide name reaches over the next bar, whose name is above it.
        for name in ("+5V", "5V", "VRAIL_A"):
            lines, _text = self.supply(" ", 32.54, 20.0)
            supplies = [
                self.supply("12V_MOTOR", 30.0, 20.0),
                (lines, self.printed(name, 32.54, 15.8)),
            ]
            for step in (1, -1):
                with self.subTest(name=name, step=step):
                    self.assertEqual(
                        self.supply_ports(*supplies[::step]),
                        ({(30.0, 20.0): "12V_MOTOR", (32.54, 20.0): name},
                         {"12V_MOTOR", name}),
                    )

    def test_voltages_that_are_no_ports_are_read_as_before(self):
        # A text on a wire, and a part's value.
        for value in ("12V", "3V3_AUX"):
            label = {**self.printed(value, 33.0, 20.0), "size": 1.0}
            net = wire(25.0, label["y1"] + 0.16, 45.0, label["y1"] + 0.16)
            consumed_texts = set()
            with self.subTest(value=value):
                self.assertEqual(
                    pdf2kicad.decode_local_labels(
                        {"texts": [label]}, [net], consumed_texts
                    ),
                    [],
                )
                self.assertEqual(consumed_texts, set())

        reference = self.printed("D7", 32.0, 18.0)
        part = {
            "reference": "D7",
            "reference_text": reference,
            "bbox": {"x0": 30.0, "y0": 21.0, "x1": 34.0, "y1": 24.0},
            "body_lines": [],
            "pins": [],
        }
        value = self.printed("5V1", 32.0, 19.4)
        pdf2kicad.assign_values(
            {
                "texts": [reference, value],
                "lines": [],
                "decoded": {"wires": []},
            },
            [part],
            set(),
        )
        self.assertEqual(part["value"], "5V1")

    def test_supply_without_a_name_does_not_take_the_one_of_the_last(self):
        for name in ("+12V", "-12V", "12V"):
            with self.subTest(name=name):
                self.assertEqual(
                    self.supply_ports(
                        self.supply(name, 30.0, 20.0, "right"),
                        self.supply(" ", 30.0, 22.54, "right"),
                    ),
                    ({(30.0, 20.0): name}, {name}),
                )

    def test_supply_without_a_name_does_not_take_the_one_next_to_it(self):
        for name in ("+5V", "-5V", "5V", "VDD1", "P3V3", "V5", "VRAIL_A"):
            for way in self.SUPPLY_WAYS:
                dx, dy = (0.0, 2.54) if way in ("left", "right") else (
                    2.54, 0.0
                )
                for side in (1, -1):
                    supplies = [
                        self.supply(name, 30.0, 20.0, way),
                        self.supply(
                            " ", 30.0 + side * dx, 20.0 + side * dy, way
                        ),
                    ]
                    for step in (1, -1):
                        with self.subTest(
                            name=name, way=way, side=side, step=step
                        ):
                            self.assertEqual(
                                self.supply_ports(*supplies[::step]),
                                ({(30.0, 20.0): name}, {name}),
                            )

    def test_supply_without_a_name_between_two_takes_neither(self):
        for names in (("+5V", "VDD1"), ("VCC3", "VCC3"), ("12V", "-12V")):
            for way in self.SUPPLY_WAYS:
                dx, dy = (0.0, 2.54) if way in ("left", "right") else (
                    5.08, 0.0
                )
                last = (30.0 + 2 * dx, 20.0 + 2 * dy)
                supplies = [
                    self.supply(names[0], 30.0, 20.0, way),
                    self.supply(" ", 30.0 + dx, 20.0 + dy, way),
                    self.supply(names[1], *last, way),
                ]
                for order in ((0, 1, 2), (1, 2, 0), (2, 1, 0)):
                    with self.subTest(names=names, way=way, order=order):
                        self.assertEqual(
                            self.supply_ports(
                                *(supplies[item] for item in order)
                            ),
                            ({(30.0, 20.0): names[0], last: names[1]},
                             {*names}),
                        )

    def test_supply_without_a_name_takes_none_of_one_of_another_way(self):
        # The name is beyond both bars, and nearer to its own.
        for x, y, way in (
            (25.0, 17.2, "right"), (35.0, 17.2, "left"), (30.0, 12.0, "down"),
            (28.0, 19.5, "up"),
        ):
            supplies = [
                self.supply("VRAIL_A", 30.0, 20.0),
                self.supply(" ", x, y, way),
            ]
            for step in (1, -1):
                with self.subTest(way=way, step=step):
                    self.assertEqual(
                        self.supply_ports(*supplies[::step]),
                        ({(30.0, 20.0): "VRAIL_A"}, {"VRAIL_A"}),
                    )

    def test_supply_without_a_name_stays_graphics(self):
        unnamed, _text = self.supply(" ", 30.0, 20.0)
        lines, text = self.supply("+5V", 32.54, 20.0)
        consumed_texts, consumed_lines = set(), set()
        ports = pdf2kicad.decode_power_ports(
            {
                "lines": [*unnamed, *lines],
                "texts": [text, self.printed("X7R", 27.5, 17.0)],
            },
            [wire(30.0, 20.0, 30.0, 24.0), wire(32.54, 20.0, 32.54, 24.0)],
            consumed_texts,
            consumed_lines,
        )
        self.assertEqual(
            [(port["name"], port["point"]) for port in ports],
            [("+5V", (32.54, 20.0))],
        )
        self.assertEqual(consumed_texts, {pdf2kicad._text_key(text)})
        self.assertEqual(consumed_lines, {2, 3})

    def test_name_printed_twice_is_the_one_of_one_bar(self):
        lines, text = self.supply("VRAIL_A", 30.0, 20.0)
        again = {**text, "x": text["x"] + 0.1, "x1": text["x1"] + 0.1}
        supplies = [(lines, text), self.supply(" ", 32.54, 20.0)]
        for step in (1, -1):
            with self.subTest(step=step):
                self.assertEqual(
                    self.supply_ports(*supplies[::step], texts=[again]),
                    ({(30.0, 20.0): "VRAIL_A"}, {"VRAIL_A"}),
                )

    def test_parameter_of_a_part_is_no_supply_name(self):
        # A dielectric, and the mark of a capacitor's positive pin.
        for value in ("X5R", "X7R", "C0G", "NP0", "Y5V", "x7r", "+"):
            for x, y in ((30.0, 17.4), (32.5, 16.0), (26.0, 18.0)):
                with self.subTest(value=value, x=x, y=y):
                    self.assertEqual(
                        self.supply_ports(
                            self.supply(" ", 30.0, 20.0),
                            texts=[self.printed(value, x, y)],
                        ),
                        ({}, set()),
                    )
            # A name is farther from the bar.
            lines, _text = self.supply(" ", 30.0, 20.0)
            for name in ("+5V", "VDD1", "V5"):
                with self.subTest(value=value, name=name):
                    self.assertEqual(
                        self.supply_ports(
                            (lines, self.printed(name, 30.0, 15.5)),
                            texts=[self.printed(value, 31.2, 18.6)],
                        ),
                        ({(30.0, 20.0): name}, {name}),
                    )

    def test_long_name_with_a_minus_sign_is_nearer_than_the_next_name(self):
        # The middle of the long name is farther away than the short name's.
        name = "-12V_MOTOR_DRIVER"
        self.assertEqual(
            self.supply_ports(
                self.supply(name, 30.0, 20.0, "right"),
                self.supply("+5V", 30.0, 22.0, "right"),
            ),
            ({(30.0, 20.0): name, (30.0, 22.0): "+5V"}, {name, "+5V"}),
        )

    def test_minus_texts_that_are_no_ports_are_read_as_before(self):
        # A text on a wire, and a part's value that a wire runs under.
        label = {**self.printed("-12V", 33.0, 20.0), "size": 1.0}
        net = wire(25.0, label["y1"] + 0.16, 45.0, label["y1"] + 0.16)
        consumed_texts = set()
        self.assertEqual(
            pdf2kicad.decode_local_labels(
                {"texts": [label]}, [net], consumed_texts
            ),
            [],
        )
        self.assertEqual(consumed_texts, set())

        reference = self.printed("U7", 32.0, 18.0)
        part = {
            "reference": "U7",
            "reference_text": reference,
            "bbox": {"x0": 30.0, "y0": 21.0, "x1": 40.0, "y1": 30.0},
            "body_lines": [],
            "pins": [],
        }
        value = {**label, "text": "-12V_REG", "size": reference["size"]}
        pdf2kicad.assign_values(
            {
                "texts": [reference, value],
                "lines": [],
                "decoded": {"wires": [net]},
            },
            [part],
            set(),
        )
        self.assertEqual(part["value"], "-12V_REG")

    def test_supplies_that_differ_in_the_sign_have_their_own_symbols(self):
        rendered = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"signed-supplies"),
            {"lines": [], "rectangles": [], "curves": [], "texts": []},
            {
                "components": [],
                "wires": [],
                "power_ports": [
                    {
                        "name": name,
                        "glyph": "supply",
                        "point": (10.0 + index, 10.0),
                        "reference": f"#PWR{index + 1:04d}",
                    }
                    for index, name in enumerate(
                        ("+12V", "-12V", "12V", "-5V_A")
                    )
                ],
                "global_labels": [],
                "local_labels": [],
                "consumed_texts": set(),
                "semantic_lines": set(),
                "semantic_rectangles": set(),
                "semantic_curves": set(),
                "worksheet": None,
            },
            pdf2kicad.coordinate_transform("A4"),
            "Signed supplies",
            False,
        )

        sheet = synthetic_checks.read_sheet("sheet", rendered)
        self.assertEqual(
            [(name, lib_id) for name, lib_id, _point in sheet.power],
            [
                ("+12V", "power:+12V"),
                ("-12V", "power:-12V"),
                ("12V", "power:VCC"),
                ("-5V_A", "power:VCC"),
            ],
        )
        self.assertEqual(
            sorted(sheet.lib_pins), ["power:+12V", "power:-12V", "power:VCC"]
        )

    def test_drawn_sheet_is_connected_by_its_supplies(self):
        # U1 has a port turned sideways on each pin, U2 has ports of the same
        # names above and below it, and U2's input is on the net 12V.  Over
        # U2's first port is a note.
        grid = synthetic.G
        document = fitz.open()
        document.set_metadata({"creator": "OrCAD Capture style"})
        sheet = synthetic._Sheet(document)

        def supply(name, x, y, dx, dy):
            bar_x, bar_y = x + grid * dx, y + grid * dy
            sheet.line(synthetic.BLACK, x, y, bar_x, bar_y)
            sheet.line(
                synthetic.BLACK,
                bar_x - grid / 2 * dy, bar_y - grid / 2 * dx,
                bar_x + grid / 2 * dy, bar_y + grid / 2 * dx,
            )
            sheet.text_at(
                name, bar_x + 0.6 * dx, bar_y + 0.6 * dy, 1.5,
                align={-1: "right", 0: "center", 1: "left"}[dx],
                valign={-1: "bottom", 0: "middle", 1: "top"}[dy],
            )

        names = ("12V", "-12V", "+12V", "-5V_A", "5V", "+5V", "3V3")
        count = len(names)
        synthetic._orcad_box(
            sheet, "U1", "SYN-SIDES",
            (20 * grid, 18 * grid, 26 * grid, 28 * grid),
            [(str(pin), f"L{pin}", (18 * grid, (19 + pin) * grid))
             for pin in range(1, count + 1)]
            + [(str(pin + count), f"R{pin}", (28 * grid, (19 + pin) * grid))
               for pin in range(1, count + 1)],
        )
        synthetic._orcad_box(
            sheet, "U2", "SYN-ENDS",
            (40 * grid, 18 * grid, 79 * grid, 25 * grid),
            [(str(pin), f"T{pin}", ((37 + 5 * pin) * grid, 16 * grid))
             for pin in range(1, count + 1)]
            + [(str(pin + count), f"B{pin}",
                ((37 + 5 * pin) * grid, 27 * grid))
               for pin in range(1, count + 1)]
            + [("15", "IN", (81 * grid, 21 * grid))],
        )
        for pin, name in enumerate(names, 1):
            y = (19 + pin) * grid
            supply(name, 18 * grid, y, -1, 0)
            synthetic._wire(
                sheet, synthetic.ORCAD_WIRE, [(28 * grid, y), (30 * grid, y)]
            )
            supply(name, 30 * grid, y, 1, 0)
            supply(name, (37 + 5 * pin) * grid, 16 * grid, 0, -1)
            supply(name, (37 + 5 * pin) * grid, 27 * grid, 0, 1)
        synthetic._wire(
            sheet, synthetic.ORCAD_WIRE,
            [(81 * grid, 21 * grid), (85 * grid, 21 * grid)],
        )
        synthetic._orcad_off_page(
            sheet, "12V", "<2>", 85 * grid, 21 * grid, "right"
        )
        sheet.text_at("-40C", 42 * grid, 13.5 * grid, 1.5, align="center")

        files, summary = pdf2kicad.convert_pdf_bytes(
            document.tobytes(no_new_id=True), "supplies.pdf"
        )
        (page,) = summary["pages"]
        recovered = synthetic_checks.read_sheet(
            page["sheet_file"], files[page["sheet_file"]]
        )
        self.assertIn('(text "-40C"', recovered.text)
        nets = synthetic_checks.netlist([recovered])
        for pin, name in enumerate(names, 1):
            pins = {
                (reference, str(number))
                for reference in ("U1", "U2")
                for number in (pin, pin + count)
            }
            if name == "12V":
                pins.add(("U2", "15"))
            with self.subTest(name=name):
                self.assertNotIn(f'(text "{name}"', recovered.text)
                self.assertEqual(nets.get(frozenset(pins)), {name})

    def test_symbol_points_as_that_of_its_name_in_kicad(self):
        # In KiCad 10's power library.
        down = {
            "Earth", "Earth_Clean", "Earth_Protective", "GND", "GND1", "GND2",
            "GND3", "GNDA", "GNDD", "GNDPWR", "GNDREF", "GNDS",
        }
        self.assertLess(down, set(pdf2kicad.STANDARD_POWER_NAMES))
        for name in pdf2kicad.STANDARD_POWER_NAMES:
            for glyph in ("supply", "ground"):
                with self.subTest(name=name, glyph=glyph):
                    definition = synthetic_checks.parse_sexpr(
                        pdf2kicad._power_symbol_definition(
                            {"name": name, "glyph": glyph}
                        )
                    )
                    self.assertEqual(definition[1], f"power:{name}")
                    heights = [y for _x, y in power_symbol_points(definition)]
                    self.assertEqual(
                        (min(heights), max(heights)),
                        (-2.54, 0.0) if name in down else (0.0, 2.54),
                    )

    # Supplies, negative ones, grounds, and names that KiCad has no symbol of.
    PORT_NAMES = (
        "+5V", "VCC", "-12V", "VEE", "VSS", "VSSA", "GND", "GNDA", "EARTH",
        "VRAIL_A", "VSS_SNS", "-5V_A", "12V_RTN",
    )

    def test_symbol_of_any_name_points_away_from_the_wire(self):
        for glyph, draw in (
            ("supply", self.supply), ("ground", self.triangle),
        ):
            for way, (dx, dy, _angle) in self.TRIANGLE_WAYS.items():
                net = wire(30.0, 20.0, 30.0 - 4.0 * dx, 20.0 - 4.0 * dy)
                for name in self.PORT_NAMES:
                    lines, text = draw(name, 30.0, 20.0, way)
                    with self.subTest(glyph=glyph, way=way, name=name):
                        (port,) = pdf2kicad.decode_power_ports(
                            {"lines": lines, "texts": [text]}, [net],
                            set(), set(),
                        )
                        self.assertEqual(
                            (port["name"], port["glyph"], port["point"]),
                            (name, glyph, (30.0, 20.0)),
                        )
                        self.assertEqual(drawn_power_ways([port]), [way])

    def test_ports_of_one_symbol_point_away_from_their_wires(self):
        ports, ways = [], []
        for way, (dx, dy, _angle) in self.TRIANGLE_WAYS.items():
            for draw in (self.supply, self.triangle):
                x = 30.0 + 20.0 * len(ports)
                lines, text = draw("VEE", x, 20.0, way)
                ports += pdf2kicad.decode_power_ports(
                    {"lines": lines, "texts": [text]},
                    [wire(x, 20.0, x - 4.0 * dx, 20.0 - 4.0 * dy)],
                    set(), set(),
                )
                ways.append(way)
        self.assertEqual(drawn_power_ways(ports), ways)

    def test_port_name_is_drawn_as_printed(self):
        # KiCad 10 turns the fields of a symbol at 90 or 270 degrees by 90
        # degrees, and draws a field at 180 degrees upside down otherwise.
        value_angles = {
            0: {0: 0, 90: 90, 180: 0, 270: 90},
            90: {0: 90, 90: 0, 180: 90, 270: 0},
            180: {0: 0, 90: 90, 180: 0, 270: 90},
            270: {0: 90, 90: 0, 180: 90, 270: 0},
        }
        transform = pdf2kicad.coordinate_transform("A4")
        x, y = transform.xy(30.0, 20.0)
        value_x, value_y = transform.xy(34.0, 26.0)
        for name, glyph, turn in (
            ("+5V", "supply", 0),
            ("QRAIL_6", "supply", 0),
            ("VEE", "supply", 0),
            ("GND", "ground", 0),
            ("QGND_6", "ground", 0),
            # The symbol of the name points the other way than the glyph.
            ("GND", "supply", 180),
            ("+5V", "ground", 180),
            ("VEE", "ground", 180),
        ):
            for angle, expected in value_angles.items():
                for printed, value_angle in expected.items():
                    half_width, half_height = (
                        (4.0, 1.0) if printed in (0, 180) else (1.0, 4.0)
                    )
                    power = {
                        "name": name,
                        "glyph": glyph,
                        "point": (30.0, 20.0),
                        "angle": angle,
                        "text": {
                            "text": name,
                            "x": 34.0 - half_width,
                            "y": 26.0 - half_height,
                            "x1": 34.0 + half_width,
                            "y1": 26.0 + half_height,
                            "angle": float(printed),
                        },
                    }
                    with self.subTest(
                        name=name, glyph=glyph, angle=angle, printed=printed
                    ):
                        placement = pdf2kicad._power_symbol_instance(
                            pdf2kicad.UuidFactory(b"port-name"),
                            transform,
                            power,
                        )
                        self.assertIn(
                            f"\t\t(at {x:.2f} {y:.2f} "
                            f"{(angle + turn) % 360})\n"
                            "\t\t(unit 1)\n",
                            placement,
                        )
                        self.assertIn(
                            f'\t\t(property "Value" "{name}"\n'
                            f"\t\t\t(at {value_x:.2f} {value_y:.2f} "
                            f"{value_angle})\n"
                            "\t\t\t(effects (font (size 1.27 1.27)))\n",
                            placement,
                        )

    def test_port_without_printed_name_hides_its_value(self):
        transform = pdf2kicad.coordinate_transform("A4")
        x, y = transform.xy(30.0, 20.0)
        for angle in (0, 90, 180, 270):
            with self.subTest(angle=angle):
                placement = pdf2kicad._power_symbol_instance(
                    pdf2kicad.UuidFactory(b"hidden-port-name"),
                    transform,
                    {
                        "name": "GND",
                        "glyph": "ground",
                        "point": (30.0, 20.0),
                        "angle": angle,
                    },
                )
                self.assertIn(
                    '\t\t(property "Value" "GND"\n'
                    f"\t\t\t(at {x:.2f} {y:.2f} {angle})\n"
                    "\t\t\t(effects (font (size 1.27 1.27)) (hide yes))\n",
                    placement,
                )

    def test_existing_power_name_is_used_case_insensitively(self):
        power = {
            "name": "vdd",
            "glyph": "supply",
            "point": (10.0, 10.0),
        }

        self.assertEqual(pdf2kicad._power_lib_name(power), "VDD")
        self.assertIn(
            '(lib_id "power:VDD")',
            pdf2kicad._power_symbol_instance(
                pdf2kicad.UuidFactory(b"known-power-name"),
                pdf2kicad.coordinate_transform("A4"),
                power,
            ),
        )

    def test_unknown_ground_defaults_to_existing_gnd_symbol(self):
        power = {
            "name": "VSS_SNS",
            "glyph": "ground",
            "point": (10.0, 10.0),
        }

        self.assertEqual(pdf2kicad._power_lib_name(power), "GND")

    def test_unknown_supplies_share_one_stock_vcc_definition(self):
        powers = [
            {
                "name": name,
                "glyph": "supply",
                "point": (10.0 + index, 10.0),
                "reference": f"#PWR{index + 1:04d}",
            }
            for index, name in enumerate(("VRAIL_A", "VRAIL_B"))
        ]
        rendered = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"shared-vcc"),
            {"lines": [], "rectangles": [], "curves": [], "texts": []},
            {
                "components": [],
                "wires": [],
                "power_ports": powers,
                "global_labels": [],
                "local_labels": [],
                "consumed_texts": set(),
                "semantic_lines": set(),
                "semantic_rectangles": set(),
                "semantic_curves": set(),
                "worksheet": None,
            },
            pdf2kicad.coordinate_transform("A4"),
            "Shared VCC",
            False,
        )

        self.assertEqual(rendered.count('(symbol "power:VCC"\n'), 1)
        self.assertEqual(rendered.count('(lib_id "power:VCC")'), 2)
        self.assertIn('(property "Value" "VRAIL_A"', rendered)
        self.assertIn('(property "Value" "VRAIL_B"', rendered)
        self.assertNotIn('power:VRAIL_A', rendered)
        self.assertNotIn('power:VRAIL_B', rendered)

    def test_ground_triangle_is_consumed_without_a_wire(self):
        page = {
            "lines": [
                line("#000000", 9.0, 10.0, 11.0, 10.0),
                line("#000000", 11.0, 10.0, 10.0, 11.0),
                line("#000000", 10.0, 11.0, 9.0, 10.0),
            ],
            "texts": [],
            "decoded": {
                "components": [{}],
                "worksheet": None,
            },
        }
        consumed_lines = set()

        ports = pdf2kicad.decode_power_ports(
            page,
            [],
            set(),
            consumed_lines,
        )

        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0]["name"], "GND")
        self.assertEqual(ports[0]["glyph"], "ground")
        self.assertEqual(ports[0]["point"], (10.0, 10.0))
        self.assertEqual(ports[0]["angle"], 0)
        self.assertEqual(consumed_lines, {0, 1, 2})

    def test_named_ground_uses_ground_net_text(self):
        ground_text = {
            "text": "VSS_SNS",
            "color": "#000000",
            "x": 7.5,
            "y": 11.1,
            "x1": 12.5,
            "y1": 12.1,
            "size": 1.15,
            "angle": 0,
        }
        page = {
            "lines": [
                line("#000000", 9.0, 10.0, 11.0, 10.0),
                line("#000000", 11.0, 10.0, 10.0, 11.0),
                line("#000000", 10.0, 11.0, 9.0, 10.0),
            ],
            "texts": [ground_text],
            "decoded": {
                "components": [{}],
                "worksheet": None,
            },
        }
        consumed_texts = set()

        ports = pdf2kicad.decode_power_ports(
            page,
            [],
            consumed_texts,
            set(),
        )

        self.assertEqual(ports[0]["name"], "VSS_SNS")
        self.assertEqual(ports[0]["glyph"], "ground")
        self.assertEqual(
            consumed_texts,
            {pdf2kicad._text_key(ground_text)},
        )

    def test_worksheet_coordinate_triangle_is_not_ground(self):
        page = {
            "lines": [
                line("#000000", 9.0, 10.0, 11.0, 10.0),
                line("#000000", 11.0, 10.0, 10.0, 11.0),
                line("#000000", 10.0, 11.0, 9.0, 10.0),
            ],
            "texts": [],
            "decoded": {
                "components": [{}],
                "worksheet": {"line_indexes": [0, 1, 2]},
            },
        }

        self.assertEqual(
            pdf2kicad.decode_power_ports(page, [], set(), set()),
            [],
        )

    # The ways a triangle's apex points, and its angles in KiCad.
    TRIANGLE_WAYS = {
        "down": (0, 1, 0), "right": (1, 0, 90),
        "up": (0, -1, 180), "left": (-1, 0, 270),
    }

    @classmethod
    def triangle(cls, name, x, y, way="down", angle=0, gap=0.5, aside=0.0):
        """A triangle on (x, y), and its name that far from its apex."""
        dx, dy, _angle = cls.TRIANGLE_WAYS[way]
        apex = (x + 1.27 * dx, y + 1.27 * dy)
        base = [(x - 1.27 * dy, y - 1.27 * dx), (x + 1.27 * dy, y + 1.27 * dx)]
        text = cls.printed(name, 0.0, 0.0, angle)
        gap += text["x1"] if dx else text["y1"]
        return [
            line("#000000", *base[0], *base[1]),
            line("#000000", *base[1], *apex),
            line("#000000", *apex, *base[0]),
        ], cls.printed(
            name, apex[0] + gap * dx + aside * abs(dy),
            apex[1] + gap * dy + aside * abs(dx), angle,
        )

    def test_triangle_is_named_by_the_text_below_it(self):
        for name in (
            "VEE", "-12V", "-VSS_A", "12V_RTN", "COM", "0V", "N12V", "P5V",
            "-GND", "12V_GND", "V-", "GND_MOTOR_DRIVER",
        ):
            for way, (dx, dy, expected) in self.TRIANGLE_WAYS.items():
                for angle in (0, 90):
                    lines, text = self.triangle(name, 30.0, 20.0, way, angle)
                    net = wire(
                        30.0, 20.0, 30.0 - 4.0 * dx, 20.0 - 4.0 * dy
                    )
                    consumed_texts, consumed_lines = set(), set()
                    with self.subTest(name=name, way=way, angle=angle):
                        ports = pdf2kicad.decode_power_ports(
                            {"lines": lines, "texts": [text]},
                            [net],
                            consumed_texts,
                            consumed_lines,
                        )
                        self.assertEqual(
                            [(port["name"], port["glyph"], port["angle"],
                              port["point"], port.get("text"))
                             for port in ports],
                            [(name, "ground", expected, (30.0, 20.0), text)],
                        )
                        self.assertEqual(
                            consumed_texts, {pdf2kicad._text_key(text)}
                        )
                        self.assertEqual(consumed_lines, {0, 1, 2})

    def test_triangle_without_a_name_is_gnd(self):
        for way in self.TRIANGLE_WAYS:
            for texts in (
                [], [self.printed("VEE", 36.0, 20.0)],
                [self.printed("-12V", 30.0, 14.0)],
            ):
                with self.subTest(way=way, texts=texts):
                    self.assertEqual(
                        self.supply_ports(
                            self.triangle(" ", 30.0, 20.0, way), texts=texts
                        ),
                        ({(30.0, 20.0): "GND"}, set()),
                    )

    def test_triangle_is_not_named_by_a_text_that_is_no_name(self):
        # Designators, with and without a prefix that is read, values, part
        # numbers, notes and marks.
        for value in (
            "R12", "C7", "U3A", "BT1", "RN4B", "QX358", "SYN54C", "X5R",
            *self.DIGIT_TEXTS, "Note", "Vee", "VEE OUT", "+", "-",
            "-5%",
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    self.supply_ports(self.triangle(value, 30.0, 20.0)),
                    ({(30.0, 20.0): "GND"}, set()),
                )

    def test_triangle_is_not_named_by_a_text_that_is_taken_or_colored(self):
        lines, text = self.triangle("VEE", 30.0, 20.0)
        self.assertEqual(
            self.supply_ports((lines, self.printed(" ", 0, 0)), taken=[text]),
            ({(30.0, 20.0): "GND"}, set()),
        )
        for color in (pdf_dump.PIN_NAME_COLOR, "#ff0000", "#008000"):
            with self.subTest(color=color):
                self.assertEqual(
                    self.supply_ports((lines, {**text, "color": color})),
                    ({(30.0, 20.0): "GND"}, set()),
                )

    def test_triangle_is_not_named_by_a_text_that_is_not_below_it(self):
        wide = "VEE_ANALOG_SUPPLY"
        for way, (dx, dy, _angle) in self.TRIANGLE_WAYS.items():
            for name, gap, aside in (
                ("VEE", 2.7, 0.0), ("VEE", -0.8, 0.0), ("VEE", -4.0, 0.0),
                ("VEE", 0.5, 1.5), ("VEE", 0.5, -1.5),
                *(((wide, 0.5, 3.0), (wide, 0.5, -3.0)) if dy else ()),
            ):
                with self.subTest(way=way, name=name, gap=gap, aside=aside):
                    self.assertEqual(
                        self.supply_ports(self.triangle(
                            name, 30.0, 20.0, way, gap=gap, aside=aside
                        )),
                        ({(30.0, 20.0): "GND"}, set()),
                    )
            for name, gap, aside in (
                ("VEE", 2.4, 0.0), ("VEE", 0.1, 0.0), ("VEE", 0.5, 0.4),
                (wide, 0.5, 0.0), *(((wide, 0.5, 2.0),) if dy else ()),
            ):
                with self.subTest(way=way, name=name, gap=gap, aside=aside):
                    self.assertEqual(
                        self.supply_ports(self.triangle(
                            name, 30.0, 20.0, way, gap=gap, aside=aside
                        )),
                        ({(30.0, 20.0): name}, {name}),
                    )

    def test_triangle_is_not_named_by_one_of_several_texts(self):
        # The name is 0.5 below the apex, and the other text below the name
        # or beside it.
        printed = self.printed
        triangle = self.triangle("VEE", 30.0, 20.0)
        for other in (
            printed("VNEG", 30.0, 23.6), printed("R12", 30.0, 23.6),
            printed("10K", 30.0, 23.6), printed("A note.", 30.0, 23.6),
            printed("OUT", 32.0, 22.4),
            {**printed("QA", 30.0, 23.6), "color": pdf_dump.PIN_NAME_COLOR},
        ):
            with self.subTest(other=other["text"]):
                self.assertEqual(
                    self.supply_ports(triangle, texts=[other]),
                    ({(30.0, 20.0): "GND"}, set()),
                )
            with self.subTest(taken=other["text"]):
                self.assertEqual(
                    self.supply_ports(triangle, taken=[other]),
                    ({(30.0, 20.0): "GND"}, set()),
                )
        # A text that is printed twice is one.
        self.assertEqual(
            self.supply_ports(triangle, texts=[triangle[1]]),
            ({(30.0, 20.0): "VEE"}, {"VEE"}),
        )

    def test_triangle_over_a_supply_leaves_it_its_name(self):
        for name in ("+5V", "-5V", "5V", "12V_RTN", "VRAIL_A"):
            for step in (1, -1):
                with self.subTest(name=name, step=step):
                    self.assertEqual(
                        self.supply_ports(*[
                            self.triangle(" ", 30.0, 10.0),
                            self.supply(name, 30.0, 16.0),
                        ][::step]),
                        ({(30.0, 10.0): "GND", (30.0, 16.0): name}, {name}),
                    )

    def test_triangle_over_another_glyph_leaves_it_its_name(self):
        # A supply drawn with an arrow or a circle, or a box around a name.
        lines, text = self.triangle("VRAIL_A", 30.0, 10.0)
        lower = text["y1"] + 0.6
        stem = line("#000000", 30.0, lower + 1.27, 30.0, lower)
        arrow = [
            stem,
            line("#000000", 29.6, lower + 0.5, 30.0, lower),
            line("#000000", 30.4, lower + 0.5, 30.0, lower),
        ]
        ring = {
            "points": [[30.0, lower], [30.3, lower + 0.3],
                       [30.0, lower + 0.6], [29.7, lower + 0.3]],
            "color": "#000000",
        }
        box = {
            "x0": text["x"] - 0.5, "y0": text["y"] - 0.2,
            "x1": text["x1"] + 0.5, "y1": text["y1"] + 0.5,
            "color": "#000000",
        }
        for glyph, shapes in (
            (arrow, {}), ([], {"curves": [ring]}), ([], {"rectangles": [box]}),
        ):
            with self.subTest(glyph=glyph, shapes=shapes):
                self.assertEqual(
                    self.supply_ports(([*lines, *glyph], text), **shapes),
                    ({(30.0, 10.0): "GND"}, set()),
                )

    def test_triangle_over_a_net_label_leaves_it(self):
        lines, text = self.triangle("VRAIL_A", 30.0, 10.0)
        for way, net in (
            ("below", wire(20.0, text["y1"] + 0.16, 40.0, text["y1"] + 0.16)),
            ("beside", wire(text["x1"] + 0.3, 5.0, text["x1"] + 0.3, 25.0)),
        ):
            for value in ("VRAIL_A", "-12V_A"):
                page = {"lines": lines, "texts": [{**text, "text": value}]}
                consumed_texts = set()
                with self.subTest(way=way, value=value):
                    ports = pdf2kicad.decode_power_ports(
                        page, [net], consumed_texts, set()
                    )
                    self.assertEqual(
                        [port["name"] for port in ports], ["GND"]
                    )
                    self.assertEqual(consumed_texts, set())

    def test_triangle_over_the_text_of_a_part_leaves_it(self):
        # The text is 0.5 below the triangle, and near a part as well.
        printed = self.printed
        body, pin = pdf_dump.BODY_COLOR, pdf_dump.PIN_COLOR
        for value in ("SYN_NF", "DNP", "12V", "-12V_REG"):
            lines, text = self.triangle(value, 30.0, 10.0)
            lower, left = text["y1"], text["x"]
            beside = {
                "body": {"strokes": [
                    line(body, 25.0, lower + 1.4, 35.0, lower + 1.4)]},
                "pin": {"strokes": [
                    line(pin, left - 1.4, 5.0, left - 1.4, 20.0)]},
                "box": {"rectangles": [{
                    "x0": 25.0, "y0": lower + 1.4, "x1": 35.0, "y1": 30.0,
                    "color": body,
                }]},
                "designator": {
                    "taken": [printed("D3", left - 1.8, 12.4)]},
                "loose designator": {
                    "texts": [printed("D3", left - 1.8, 12.4)]},
                "value": {"texts": [printed("10K", left - 2.2, 12.4)]},
                "value on the triangle's side": {
                    "texts": [printed("100n", left - 1.5, 10.9)]},
            }
            for part, given in beside.items():
                given = {"strokes": [], **given}
                strokes = given.pop("strokes")
                with self.subTest(value=value, part=part):
                    self.assertEqual(
                        self.supply_ports(([*lines, *strokes], text), **given),
                        ({(30.0, 10.0): "GND"}, set()),
                    )

    def test_triangle_of_a_part_is_named_beside_it(self):
        # On a pin of a part, and as near to others as a name can be.
        lines, text = self.triangle("VEE", 30.0, 10.0)
        body, pin = pdf_dump.BODY_COLOR, pdf_dump.PIN_COLOR
        for strokes, shapes in (
            ([line(pin, 30.0, 7.5, 30.0, 10.0),
              line(body, 25.0, 7.5, 35.0, 7.5),
              line(pin, 32.54, 7.5, 32.54, 10.0)], {}),
            ([line(body, 25.0, 14.9, 35.0, 14.9)], {}),
            ([line("#808080", 25.0, 13.2, 35.0, 13.2)], {}),
            ([line(pdf_dump.WIRE_COLOR, 25.0, 13.8, 35.0, 13.8)], {}),
            ([], {"curves": [{
                "points": [[29.7, 10.0], [30.0, 10.3], [30.3, 10.0]],
                "color": "#ff0000",
            }]}),
            ([], {"taken": [self.printed("1", 29.4, 9.0)]}),
        ):
            with self.subTest(strokes=strokes, shapes=shapes):
                self.assertEqual(
                    self.supply_ports(([*lines, *strokes], text), **shapes),
                    ({(30.0, 10.0): "VEE"}, {"VEE"}),
                )

    def test_triangles_on_both_sides_of_a_text_are_gnd(self):
        for way, (dx, dy, _angle) in self.TRIANGLE_WAYS.items():
            lines, text = self.triangle("VEE", 30.0, 20.0, way)
            width = text["x1"] - text["x"] if dx else text["y1"] - text["y"]
            far = 2 * 1.27 + 2 * 0.5 + width
            point = (round(30.0 + far * dx, 2), round(20.0 + far * dy, 2))
            facing, _text = self.triangle(
                " ", *point,
                {"down": "up", "up": "down",
                 "left": "right", "right": "left"}[way],
            )
            with self.subTest(way=way):
                self.assertEqual(
                    self.supply_ports(([*lines, *facing], text)),
                    ({(30.0, 20.0): "GND", point: "GND"}, set()),
                )
        # A part is nearer to the text than one of the triangles only.
        lines, text = self.triangle("VEE", 30.0, 20.0)
        facing, _text = self.triangle(" ", 30.0, 25.87, "up")
        near = text["x"] - 2.0
        part = line(pdf_dump.PIN_COLOR, near, 15.0, near, 30.0)
        self.assertEqual(
            self.supply_ports(([*lines, *facing, part], text)),
            ({(30.0, 20.0): "GND", (30.0, 25.87): "GND"}, set()),
        )
        self.assertEqual(
            self.supply_ports(([*lines, part], text)),
            ({(30.0, 20.0): "VEE"}, {"VEE"}),
        )

    def test_ports_on_adjacent_pins_keep_their_names(self):
        ports = (
            ("triangle", "VEE"), ("triangle", " "), ("triangle", "-12V"),
            ("supply", "+5V"), ("triangle", "-VSS_A"), ("supply", "12V"),
            ("triangle", "GND"), ("triangle", "12V_RTN"), ("supply", "-5V"),
            ("triangle", "VSS_A"),
        )
        for way in self.TRIANGLE_WAYS:
            dx, dy = (0.0, 2.54) if way in ("left", "right") else (5.08, 0.0)
            points = [
                (round(30.0 + dx * number, 2), round(20.0 + dy * number, 2))
                for number in range(len(ports))
            ]
            drawn = [
                getattr(self, kind)(name, *point, way)
                for (kind, name), point in zip(ports, points)
            ]
            names = [name if name != " " else "GND" for _kind, name in ports]
            for step in (1, -1):
                with self.subTest(way=way, step=step):
                    self.assertEqual(
                        self.supply_ports(*drawn[::step]),
                        (dict(zip(points, names)),
                         {name for _kind, name in ports} - {" "}),
                    )

    def test_triangle_is_named_beside_an_off_page_connector(self):
        # It and the signal of the next pin leave the part side by side.
        lines, text = self.triangle("VEE", 30.0, 20.0, "right")
        strokes = [
            line("#000000", 31.0 + offset, 22.54 + side, 31.6 + offset, 22.54)
            for offset in (0.0, 0.4) for side in (-0.6, 0.6)
        ]
        page = {
            "lines": [*lines, *strokes],
            "texts": [
                text,
                {**self.printed("SYN_SIGNAL", 36.0, 22.54),
                 "color": pdf_dump.GLOBAL_LABEL_TEXT_COLOR},
            ],
            "decoded": {"components": [{}], "worksheet": None},
        }
        self.assertEqual(
            [label["name"] for label in pdf_dump.decode_global_labels(page)],
            ["SYN_SIGNAL"],
        )
        ports = pdf2kicad.decode_power_ports(page, [], set(), set())
        self.assertEqual([port["name"] for port in ports], ["VEE"])

    def test_triangle_drawn_twice_has_one_name(self):
        lines, text = self.triangle("VEE", 30.0, 20.0)
        self.assertEqual(
            self.supply_ports((lines, text), (lines, self.printed(" ", 0, 0))),
            ({(30.0, 20.0): "VEE"}, {"VEE"}),
        )

    def test_ground_names_are_read_as_before(self):
        # Also with another text there, beside a part, and off the middle.
        printed = self.printed
        for name in ("GND", "VSS", "AGND_B", "VSS_SNS", "GND/PE"):
            lines, text = self.triangle(name, 30.0, 20.0, aside=1.4)
            with self.subTest(name=name):
                self.assertEqual(
                    self.supply_ports(
                        ([*lines, line(pdf_dump.BODY_COLOR, 25.0, 23.2,
                                       35.0, 23.2)], text),
                        texts=[printed("VEE", 30.0, 24.2)],
                    ),
                    ({(30.0, 20.0): name}, {name}),
                )
    def test_drawn_sheet_is_connected_by_its_triangles(self):
        # As for the supplies.  U3 has triangles without a name on its pins,
        # one over a supply's name, one over a value and one over a
        # designator.
        grid = synthetic.G
        document = fitz.open()
        document.set_metadata({"creator": "OrCAD Capture style"})
        sheet = synthetic._Sheet(document)

        def triangle(name, x, y, dx, dy):
            half = grid / 2
            base = (x - half * dy, y - half * dx)
            sheet.lines(synthetic.BLACK, [
                base, (x + half * dy, y + half * dx),
                (x + half * dx, y + half * dy), base,
            ])
            if name:
                sheet.text_at(
                    name, x + (half + 0.5) * dx, y + (half + 0.5) * dy, 1.5,
                    align={-1: "right", 0: "center", 1: "left"}[dx],
                    valign={-1: "bottom", 0: "middle", 1: "top"}[dy],
                )

        names = ("VEE", "", "-12V", "GND", "-VSS_A", "12V_RTN", "VSS_A")
        count = len(names)
        synthetic._orcad_box(
            sheet, "U1", "SYN-SIDES",
            (20 * grid, 18 * grid, 26 * grid, 28 * grid),
            [(str(pin), f"L{pin}", (18 * grid, (19 + pin) * grid))
             for pin in range(1, count + 1)]
            + [(str(pin + count), f"R{pin}", (28 * grid, (19 + pin) * grid))
               for pin in range(1, count + 1)],
        )
        synthetic._orcad_box(
            sheet, "U2", "SYN-ENDS",
            (40 * grid, 18 * grid, 79 * grid, 25 * grid),
            [(str(pin), f"T{pin}", ((37 + 5 * pin) * grid, 16 * grid))
             for pin in range(1, count + 1)]
            + [(str(pin + count), f"B{pin}",
                ((37 + 5 * pin) * grid, 27 * grid))
               for pin in range(1, count + 1)],
        )
        for pin, name in enumerate(names, 1):
            y = (19 + pin) * grid
            triangle(name, 18 * grid, y, -1, 0)
            synthetic._wire(
                sheet, synthetic.ORCAD_WIRE, [(28 * grid, y), (30 * grid, y)]
            )
            triangle(name, 30 * grid, y, 1, 0)
            triangle(name, (37 + 5 * pin) * grid, 16 * grid, 0, -1)
            triangle(name, (37 + 5 * pin) * grid, 27 * grid, 0, 1)

        low = 46 * grid
        synthetic._orcad_box(
            sheet, "U3", "SYN-OVER",
            (40 * grid, 40 * grid, 66 * grid, 44 * grid),
            [(str(pin), f"B{pin}", ((35 + 8 * pin) * grid, low))
             for pin in range(1, 4)],
        )
        for pin in range(1, 4):
            triangle("", (35 + 8 * pin) * grid, low, 0, 1)
        synthetic._orcad_supply(sheet, "+5V", 43 * grid, low + 3 * grid)
        synthetic._orcad_vertical_resistor(
            sheet, "R1", "4K7", 43 * grid, low + 3 * grid
        )
        synthetic._orcad_vertical_resistor(
            sheet, "R2", "SYN_NF", 51 * grid - 5.6, low + 3.2 - 2.6 * grid
        )
        synthetic._orcad_vertical_resistor(
            sheet, "R3", "4K7", 59 * grid - 3.5, low + 3.2 - 1.6 * grid
        )

        files, summary = pdf2kicad.convert_pdf_bytes(
            document.tobytes(no_new_id=True), "triangles.pdf"
        )
        (page,) = summary["pages"]
        recovered = synthetic_checks.read_sheet(
            page["sheet_file"], files[page["sheet_file"]]
        )
        values = {
            symbol["reference"]: symbol["value"]
            for symbol in recovered.symbols
        }
        self.assertEqual(
            [values[reference] for reference in ("R1", "R2", "R3")],
            ["4K7", "SYN_NF", "4K7"],
        )
        nets = synthetic_checks.netlist([recovered])
        expected = {}
        for pin, name in enumerate(names, 1):
            expected.setdefault(name or "GND", set()).update(
                (reference, str(number))
                for reference in ("U1", "U2")
                for number in (pin, pin + count)
            )
        expected["GND"].update(("U3", str(pin)) for pin in range(1, 4))
        expected["+5V"] = {("R1", "1")}
        for name, pins in expected.items():
            with self.subTest(name=name):
                self.assertEqual(nets.get(frozenset(pins)), {name})


class GlobalLabelTests(unittest.TestCase):
    def test_all_orcad_page_references_are_consumed(self):
        page_reference = {
            "text": "<3,8,9,12>",
            "color": "#ff0000",
            "x": 20.0,
            "y": 9.0,
            "x1": 28.0,
            "y1": 11.0,
            "size": 2.0,
            "angle": 0,
        }
        ordinary_red_text = {
            **page_reference,
            "text": "<WAKE>",
            "x": 30.0,
            "x1": 38.0,
        }
        black_bracketed_number = {
            **page_reference,
            "color": "#000000",
            "x": 40.0,
            "x1": 44.0,
        }
        page = {
            "decoded": {},
            "texts": [
                page_reference,
                ordinary_red_text,
                black_bracketed_number,
            ],
        }
        consumed_texts = set()

        labels = pdf2kicad.decode_global_labels(
            page,
            [],
            [],
            [],
            consumed_texts,
            set(),
        )

        self.assertEqual(labels, [])
        self.assertEqual(
            consumed_texts,
            {pdf2kicad._text_key(page_reference)},
        )

    def test_complete_double_chevron_is_consumed(self):
        page = {
            "lines": [
                line("#000000", 8.4, 10.0, 9.0, 9.4),
                line("#000000", 8.4, 10.0, 9.0, 10.6),
                line("#000000", 8.8, 10.0, 9.4, 9.4),
                line("#000000", 8.8, 10.0, 9.4, 10.6),
                line("#000000", 10.0, 9.4, 10.6, 10.0),
                line("#000000", 10.0, 10.6, 10.6, 10.0),
                line("#000000", 10.4, 9.4, 11.0, 10.0),
                line("#000000", 10.4, 10.6, 11.0, 10.0),
            ],
            "texts": [{
                "text": "SYNC_N",
                "color": "#ff0000",
                "x": 11.0,
                "y": 9.0,
                "x1": 19.0,
                "y1": 11.0,
                "size": 2.0,
                "angle": 0,
            }, {
                "text": "<14>",
                "color": "#ff0000",
                "x": 20.0,
                "y": 9.0,
                "x1": 24.0,
                "y1": 11.0,
                "size": 2.0,
                "angle": 0,
            }],
        }

        labels = pdf2kicad.pdf_dump.decode_global_labels(page)

        self.assertEqual(len(labels), 1)
        self.assertEqual(labels[0]["direction"], "right")
        self.assertEqual(labels[0]["line_indexes"], list(range(8)))
        self.assertEqual(labels[0]["hotpoint"], {"x": 8.4, "y": 10.0})
        self.assertEqual(
            [reference["text"] for reference in labels[0]["page_references"]],
            ["<14>"],
        )

        page["decoded"] = {"components": [{}]}
        consumed_texts = set()
        consumed_lines = set()
        pdf2kicad.decode_global_labels(
            page,
            [],
            [],
            [],
            consumed_texts,
            consumed_lines,
        )
        self.assertIn(pdf2kicad._text_key(page["texts"][1]), consumed_texts)

    def test_source_direction_controls_native_label_orientation(self):
        expected_angles = {
            "right": 0,
            "left": 180,
            "up": 90,
            "down": 270,
        }
        for direction, expected_angle in expected_angles.items():
            with self.subTest(direction=direction):
                decoded_label = {
                    "name": "SYNC_N",
                    "direction": direction,
                    "apex": {"x": 9.0, "y": 10.0},
                    "base": {"x": 10.0, "y": 10.0},
                    "line_indexes": [2, 3],
                    "text": {"x": 7.0, "y": 9.0},
                }
                page = {
                    "decoded": {"components": [{}]},
                    "texts": [{
                        "text": "SYNC_N",
                        "x": 7.0,
                        "y": 9.0,
                        "x1": 9.0,
                        "y1": 11.0,
                        "angle": 0,
                    }],
                }
                consumed_texts = set()
                consumed_lines = set()
                with mock.patch.object(
                    pdf2kicad.pdf_dump,
                    "decode_global_labels",
                    return_value=[decoded_label],
                ):
                    labels = pdf2kicad.decode_global_labels(
                        page,
                        [],
                        [],
                        [],
                        consumed_texts,
                        consumed_lines,
                    )

                self.assertEqual(labels[0]["angle"], expected_angle)
                self.assertEqual(labels[0]["direction"], direction)
                self.assertEqual(consumed_lines, {2, 3})
                self.assertEqual(len(consumed_texts), 1)

    def test_text_side_selects_opposite_glyph_extreme_as_hotpoint(self):
        label_text = {
            "text": "HTR_EN",
            "color": "#ff0000",
            "x": 10.0,
            "y": 9.0,
            "x1": 15.0,
            "y1": 11.0,
            "size": 2.0,
            "angle": 0,
        }
        page = {
            "lines": [
                line("#000000", 8.0, 10.0, 9.0, 9.0),
                line("#000000", 8.0, 10.0, 9.0, 11.0),
                line("#000000", 9.0, 9.0, 10.0, 10.0),
                line("#000000", 9.0, 11.0, 10.0, 10.0),
            ],
            "texts": [label_text],
            "decoded": {"components": [{}]},
        }
        wires = [{
            "start": {"x": 5.0, "y": 10.0},
            "end": {"x": 8.0, "y": 10.0},
        }]
        decoded_label = {
            "name": "HTR_EN",
            # The selected chevron points left even though the source text,
            # and therefore the native label body, is on the right.
            "direction": "left",
            "apex": {"x": 9.0, "y": 10.0},
            "base": {"x": 10.0, "y": 10.0},
            "hotpoint": {"x": 10.0, "y": 10.0},
            "line_indexes": [0, 1, 2, 3],
            "text": label_text,
        }

        with mock.patch.object(
            pdf2kicad.pdf_dump,
            "decode_global_labels",
            return_value=[decoded_label],
        ):
            labels = pdf2kicad.decode_global_labels(
                page,
                wires,
                [],
                [],
                set(),
                set(),
            )

        self.assertEqual(labels[0]["point"], (8.0, 10.0))
        self.assertEqual(labels[0]["direction"], "right")
        self.assertEqual(labels[0]["angle"], 0)

    def test_left_facing_label_body_is_away_from_right_hand_wire(self):
        label = {
            "name": "SYNC_N",
            "point": (11.0, 10.0),
            "kind": "global",
            "direction": "left",
            "angle": 180,
        }
        rendered = pdf2kicad._label(
            pdf2kicad.UuidFactory(b"left-global-label"),
            pdf2kicad.coordinate_transform("A4"),
            label,
        )
        self.assertIn("(at 8.46 7.46 180)", rendered)
        self.assertIn("(justify right)", rendered)

    def test_label_is_justified_towards_its_direction(self):
        # KiCad keeps the text upright: it reads 180 degrees as 0 and 270 as
        # 90, and the justification alone then tells the two sides apart.
        for direction, angle, justify in (
            ("right", 0, "left"),
            ("up", 90, "left"),
            ("left", 180, "right"),
            ("down", 270, "right"),
        ):
            with self.subTest(direction=direction):
                rendered = pdf2kicad._label(
                    pdf2kicad.UuidFactory(b"global-label-direction"),
                    pdf2kicad.coordinate_transform("A4"),
                    {
                        "name": "SYNC_N",
                        "point": (11.0, 10.0),
                        "kind": "global",
                        "direction": direction,
                        "angle": angle,
                    },
                )
                self.assertIn(f"(at 8.46 7.46 {angle})", rendered)
                self.assertEqual(
                    re.findall(r"\(justify [^)]*\)", rendered),
                    [f"(justify {justify})"],
                )


class LocalLabelTests(unittest.TestCase):
    def test_label_is_justified_towards_its_direction(self):
        for angle, justify in (
            (0, "left bottom"),
            (90, "left bottom"),
            (180, "right bottom"),
            (270, "right bottom"),
        ):
            with self.subTest(angle=angle):
                rendered = pdf2kicad._label(
                    pdf2kicad.UuidFactory(b"local-label-direction"),
                    pdf2kicad.coordinate_transform("A4"),
                    {
                        "name": "SENS_IRQ#",
                        "point": (11.0, 10.0),
                        "kind": "local",
                        "angle": angle,
                    },
                )
                self.assertIn(f"(at 8.46 7.46 {angle})", rendered)
                self.assertEqual(
                    re.findall(r"\(justify [^)]*\)", rendered),
                    [f"(justify {justify})"],
                )

    def test_hash_suffix_is_valid_in_a_local_label(self):
        label = {
            "text": "SENS_IRQ#",
            "x": 10.0,
            "y": 8.5,
            "x1": 15.0,
            "y1": 9.5,
            "size": 1.0,
            "angle": 0,
            "color": "#000000",
        }
        wire = {
            "start": {"x": 9.0, "y": 9.66},
            "end": {"x": 18.0, "y": 9.66},
        }

        labels = pdf2kicad.decode_local_labels(
            {"texts": [label]},
            [wire],
            set(),
        )

        self.assertEqual(len(labels), 1)
        self.assertEqual(labels[0]["name"], "SENS_IRQ#")

    def test_baseline_wire_wins_over_nearby_diagonal_bus_entry(self):
        # The text box's lower right corner lies closer to the diagonal
        # entry than the baseline anchor lies to the horizontal wire.
        label = {
            "text": "MEM1_DQ12",
            "x": 12.0,
            "y": 18.5,
            "x1": 20.31,
            "y1": 19.7,
            "size": 1.15,
            "angle": 0,
            "color": "#000000",
        }
        horizontal_wire = {
            "start": {"x": 10.0, "y": 20.0},
            "end": {"x": 20.0, "y": 20.0},
        }
        diagonal_entry = {
            "start": {"x": 21.0, "y": 19.0},
            "end": {"x": 20.0, "y": 20.0},
        }

        labels = pdf2kicad.decode_local_labels(
            {"texts": [label]},
            [diagonal_entry, horizontal_wire],
            set(),
        )

        self.assertEqual(len(labels), 1)
        self.assertAlmostEqual(labels[0]["point"][0], 11.7493)
        self.assertEqual(labels[0]["point"][1], 20.0)

    # The direction in which a text at each angle reads, and the one from its
    # baseline away from it.
    READING = {
        0: ((1, 0), (0, 1)),
        90: ((0, -1), (1, 0)),
        180: ((-1, 0), (0, -1)),
        270: ((0, 1), (-1, 0)),
    }
    ROTATED = (90, 180, 270)

    @classmethod
    def placed(cls, angle, along, below, origin=(50.0, 50.0)):
        """A point ``along`` a text's direction and ``below`` its anchor."""
        return tuple(
            origin[axis] + reading * along + across * below
            for axis, (reading, across) in enumerate(zip(*cls.READING[angle]))
        )

    @classmethod
    def alias(cls, name, angle, size=1.6, off=0.0, origin=(50.0, 50.0)):
        """A net alias 6 mm long whose anchor is ``off`` above ``origin``."""
        start, bottom = 0.218 * size, -0.160 * size - off
        xs, ys = (
            sorted(values) for values in zip(
                cls.placed(angle, start, bottom, origin),
                cls.placed(angle, start + 6.0, bottom - 1.374 * size, origin),
            )
        )
        return {
            "text": name, "x": xs[0], "y": ys[0], "x1": xs[1], "y1": ys[1],
            "size": size, "angle": angle, "color": "#000000",
        }

    @classmethod
    def wire_along(cls, angle, below=0.0, start=-4.0, end=12.0,
                   origin=(50.0, 50.0)):
        return wire(*cls.placed(angle, start, below, origin),
                    *cls.placed(angle, end, below, origin))

    @classmethod
    def wire_across(cls, angle, along, start=-9.0, end=9.0):
        return wire(*cls.placed(angle, along, start),
                    *cls.placed(angle, along, end))

    @staticmethod
    def rounded(point):
        return tuple(round(value, 3) for value in point)

    def assert_labels(self, texts, wires, expected, *buses):
        """The labels found, by name, and where; no other text is consumed."""
        consumed = set()
        labels = pdf2kicad.decode_local_labels(
            {"texts": texts}, wires, consumed, *buses
        )
        self.assertEqual(
            {label["name"]: self.rounded(label["point"]) for label in labels},
            {name: self.rounded(point) for name, point in expected.items()},
        )
        self.assertEqual(len(consumed), len(expected))

    def test_labels_side_by_side_take_the_wires_at_their_baselines(self):
        # The far side of each label is nearer to the next wire than its
        # baseline is to its own.
        names = ("LINK_A", "LINK_B", "LINK_C")
        for angle, (_along, below) in self.READING.items():
            for pitch, size in ((2.54, 1.6), (1.27, 0.8), (0.889, 0.56)):
                points = [
                    self.placed(angle, 0.0, row * pitch) for row in range(3)
                ]
                wires = [self.wire_along(angle, row * pitch)
                         for row in range(3)]
                for rows in ((0, 1, 2), (0, 2), (0,), (1,), (2,)):
                    with self.subTest(angle=angle, pitch=pitch, rows=rows):
                        texts = [
                            self.alias(names[row], angle, size,
                                       origin=points[row])
                            for row in rows
                        ]
                        self.assert_labels(
                            texts, wires,
                            {names[row]: points[row] for row in rows},
                        )

    def test_labels_reach_as_far_from_their_anchors_at_every_angle(self):
        # 0.3 times the size, but 0.42 mm for small texts.
        for angle in self.READING:
            for size, off, found in (
                (2.0, 0.59, True), (2.0, 0.61, False),
                (1.0, 0.41, True), (1.0, 0.43, False),
            ):
                with self.subTest(angle=angle, size=size, off=off):
                    self.assert_labels(
                        [self.alias("LINK_A", angle, size, off)],
                        [self.wire_along(angle)],
                        {"LINK_A": (50.0, 50.0)} if found else {},
                    )

    def test_label_stands_on_or_hangs_from_a_wire_across_it(self):
        # The next wire along it touches the far side of the text.
        for angle in self.READING:
            with self.subTest(angle=angle):
                self.assert_labels(
                    [self.alias("LINK_A", angle)],
                    [
                        self.wire_along(angle, -1.534 * 1.6, start=2.0),
                        self.wire_across(angle, 0.0),
                    ],
                    {"LINK_A": (50.0, 50.0)},
                )

    def test_rotated_label_at_the_bus_entries_takes_the_wire_of_its_row(self):
        # The entry of the next row ends at the far corner of the text.
        for angle in self.ROTATED:
            with self.subTest(angle=angle):
                bus = self.wire_across(angle, 8.0)
                drawn = []
                for row in (-2.54, 0.0, 2.54):
                    drawn.append(self.wire_along(angle, row, end=6.73))
                    drawn.append(wire(*self.placed(angle, 6.73, row),
                                      *self.placed(angle, 8.0, row + 1.27)))
                wires, entries = pdf2kicad.decode_bus_entries(drawn, [bus])
                self.assertEqual(len(entries), 3)
                for candidates in (wires, drawn):
                    self.assert_labels(
                        [self.alias("LINK_A", angle)], candidates,
                        {"LINK_A": (50.0, 50.0)}, [bus],
                    )

    def test_rotated_name_of_a_bus_does_not_label_a_wire(self):
        for angle in self.ROTATED:
            bus = self.wire_along(angle)
            name = self.alias("LINK[7..0]", angle, 1.8)
            for where, wires in (
                # The wires of the bus end at its entries.
                ("entries", [self.wire_across(angle, along, end=-2.54)
                             for along in (0.85, 3.39, 5.93)]),
                ("crossing", [self.wire_across(angle, -0.3)]),
            ):
                with self.subTest(angle=angle, where=where):
                    self.assert_labels([name], wires, {}, [bus])
                    # A wire in the place of the bus has that name.
                    self.assert_labels([name], wires + [bus],
                                       {"LINK[7..0]": (50.0, 50.0)}, [])

    def test_rotated_label_off_its_wire_never_takes_the_next_one(self):
        # Its own wire is not at its anchor, but nearer to its baseline than
        # the next one, which touches its far side.
        for angle in self.ROTATED:
            for off, found in ((0.7, False), (-0.6, True)):
                label = self.alias("LINK_A", angle, off=off)
                own = self.wire_along(angle)
                following = self.wire_along(angle, -1.534 * 1.6 - off)
                for wires in ([own], [own, following], [following, own]):
                    with self.subTest(angle=angle, off=off, wires=len(wires)):
                        consumed = set()
                        labels = pdf2kicad.decode_local_labels(
                            {"texts": [label]}, wires, consumed
                        )
                        self.assertEqual(len(labels), found)
                        self.assertEqual(len(consumed), found)
                        for found_label in labels:
                            axis = 1 if angle == 180 else 0
                            self.assertAlmostEqual(
                                found_label["point"][axis], 50.0
                            )

    def test_rotated_label_is_found_on_a_wire_drawn_in_pieces(self):
        # The piece nearest to its baseline is out of reach of its sides'
        # corners and middles; the others are nearer than the next wire.
        for angle in self.ROTATED:
            label = self.alias("LINK_A", angle, off=-0.6)
            with self.subTest(angle=angle):
                (found,) = pdf2kicad.decode_local_labels(
                    {"texts": [label]},
                    [
                        self.wire_along(angle, 0.6 - 1.534 * 1.6),
                        self.wire_along(angle, 0.0, end=1.2),
                        self.wire_along(angle, 0.03, start=1.2, end=2.8),
                        self.wire_along(angle, 0.0, start=2.8),
                    ],
                    set(),
                )
                axis = 1 if angle == 180 else 0
                self.assertAlmostEqual(found["point"][axis], 50.0)

    def test_rotated_label_is_still_found_by_its_other_sides(self):
        # No wire is nearer to its baseline than the first one.
        for angle in self.ROTATED:
            label = self.alias("LINK_A", angle)
            end = 0.218 * 1.6 + 6.0
            for where, wires in (
                ("far side", [self.wire_along(angle, -1.534 * 1.6),
                              self.wire_along(angle, 3.0)]),
                ("end", [self.wire_along(angle, -0.847 * 1.6, start=end),
                         self.wire_along(angle, 3.0)]),
                ("wire across its end", [self.wire_across(angle, end + 0.2),
                                         self.wire_along(angle, 3.0)]),
                ("middle", [self.wire_along(angle, -0.847 * 1.6),
                            self.wire_along(angle, -0.847 * 1.6 - 1.27)]),
            ):
                for order in (wires, wires[::-1]):
                    with self.subTest(angle=angle, where=where):
                        (found,) = pdf2kicad.decode_local_labels(
                            {"texts": [label]}, order, set()
                        )
                        ends = [(wires[0][key]["x"], wires[0][key]["y"])
                                for key in ("start", "end")]
                        self.assertAlmostEqual(
                            pdf2kicad._point_to_segment(
                                found["point"], *ends
                            )[0], 0.0,
                        )

    def test_level_and_slanted_labels_are_found_by_any_side_as_before(self):
        # A wire or bus nearer to the baseline does not matter.
        far = -1.534 * 1.6 - 0.7
        level = self.alias("LINK_A", 0, off=0.7)
        expected = {"LINK_A": self.placed(0, 0.218 * 1.6, far)}
        wires = [self.wire_along(0), self.wire_along(0, far)]
        self.assert_labels([level], wires, expected)
        self.assert_labels([level], wires, expected,
                           [self.wire_along(0, -0.7)])
        self.assert_labels([{**level, "angle": 45.0}], wires, expected)

    def emitted_angle(self, label, wires):
        (found,) = pdf2kicad.decode_local_labels(
            {"texts": [label]}, wires, set()
        )
        return found["angle"]

    def test_label_is_emitted_on_the_side_where_it_is_printed(self):
        # The angle is the side of its point that KiCad draws a label on: 0 is
        # right, 90 up, 180 left and 270 down.
        start, length = 0.218 * 1.6, 6.0
        end = start + length
        across = -0.847 * 1.6
        for angle in self.ROTATED:
            label = self.alias("LINK_A", angle)
            opposite = (angle + 180) % 360
            for where, drawn, expected in (
                ("anchor", self.wire_along(angle), angle),
                ("across its anchor", self.wire_across(angle, 0.0), angle),
                ("before its start",
                 self.wire_along(angle, across, end=start), angle),
                ("past its end",
                 self.wire_along(angle, across, start=end), opposite),
                ("across its end",
                 self.wire_across(angle, end + 0.2), opposite),
                ("corner at its end",
                 self.wire_along(angle, -0.2, start=end - 1.0), opposite),
                ("up to its middle", self.wire_across(
                    angle, start + length / 2, start=across * 2), angle),
            ):
                with self.subTest(angle=angle, where=where):
                    self.assertEqual(
                        self.emitted_angle(label, [drawn]), expected
                    )

    def test_level_label_is_emitted_to_the_right_of_its_point_as_before(self):
        end = 0.218 * 1.6 + 6.0
        for drawn in (
            self.wire_along(0), self.wire_along(0, -1.4, start=end),
        ):
            self.assertEqual(
                self.emitted_angle(self.alias("LINK_A", 0), [drawn]), 0
            )

    def test_anchor_is_that_of_the_text_in_the_pdf(self):
        # Turned about its anchor, the text is printed at each angle.
        mm = 72 / 25.4
        size = 1.6
        start, bottom = 0.218 * size, (0.160 + 0.299) * size
        doc = fitz.open()
        for angle in self.READING:
            page = doc.new_page()
            x, baseline = self.placed(angle, start, -bottom)
            page.insert_text(
                (x * mm, baseline * mm), "LINK_A", fontname="helv",
                fontsize=size * mm, rotate=angle,
            )
            (text,) = pdf_dump.extract_texts(page, raw=False)
            with self.subTest(angle=angle):
                self.assertEqual(text["angle"], angle)
                self.assert_labels(
                    [{**text, "color": "#000000"}],
                    [self.wire_along(angle), self.wire_across(angle, 0.0)],
                    {"LINK_A": (50.0, 50.0)},
                )

    def test_drawn_sheet_is_connected_by_its_rotated_labels(self):
        # U1 and U2 face each other; the labels on U1's wires read up, those
        # on U2's down, in the opposite order.  U3's wires end at a bus whose
        # name is printed along it; their entries are its other ends.
        grid, size = synthetic.G, 1.6
        document = fitz.open()
        document.set_metadata({"creator": "OrCAD Capture style"})
        sheet = synthetic._Sheet(document)

        def alias(name, angle, x, y, size=size):
            at, baseline = self.placed(
                angle, 0.218 * size,
                -(0.160 + synthetic.FONT_BOX["helv"][1]) * size, (x, y),
            )
            sheet.page.insert_text(
                (at * synthetic.MM, baseline * synthetic.MM), name,
                fontname="helv", fontsize=size * synthetic.MM, rotate=angle,
            )

        for reference, body, pin_y, wire_y in (
            ("U1", (20, 12, 26, 16), 18, 24), ("U2", (20, 34, 26, 38), 32, 26),
        ):
            synthetic._orcad_box(
                sheet, reference, "SYN-LINK",
                tuple(value * grid for value in body),
                [(str(pin), f"P{pin}", ((20 + pin) * grid, pin_y * grid))
                 for pin in range(1, 5)],
            )
            for pin in range(1, 5):
                x = (20 + pin) * grid
                synthetic._wire(
                    sheet, synthetic.ORCAD_WIRE,
                    [(x, pin_y * grid), (x, wire_y * grid)],
                )
                if reference == "U1":
                    alias(f"LINK_{pin}", 90, x, wire_y * grid - 1.0)
                else:
                    alias(f"LINK_{5 - pin}", 270, x, wire_y * grid + 1.0)
        bus_x = 50 * grid
        synthetic._wire(
            sheet, synthetic.ORCAD_BUS,
            [(bus_x, 20 * grid), (bus_x, 32 * grid)], width=0.4,
        )
        alias("SPARE[1..4]", 90, bus_x, 30 * grid, size=1.8)
        synthetic._orcad_box(
            sheet, "U3", "SYN-SPARE",
            (40 * grid, 20 * grid, 44 * grid, 31 * grid),
            [(str(pin), f"P{pin}", (46 * grid, (20 + 2 * pin) * grid))
             for pin in range(1, 5)],
        )
        for pin in range(1, 5):
            y = (20 + 2 * pin) * grid
            synthetic._wire(
                sheet, synthetic.ORCAD_WIRE,
                [(46 * grid, y), (49 * grid, y), (bus_x, y + grid)],
            )

        files, summary = pdf2kicad.convert_pdf_bytes(
            document.tobytes(no_new_id=True), "rotated.pdf"
        )
        (page,) = summary["pages"]
        recovered = synthetic_checks.read_sheet(
            page["sheet_file"], files[page["sheet_file"]]
        )
        self.assertEqual(
            synthetic_checks.netlist([recovered]),
            {
                **{
                    frozenset({("U1", str(pin)), ("U2", str(5 - pin))}):
                        frozenset({f"LINK_{pin}"})
                    for pin in range(1, 5)
                },
                **{
                    frozenset({("U3", str(pin))}): frozenset()
                    for pin in range(1, 5)
                },
            },
        )
        self.assertEqual((page["local_labels"], page["bus_entries"]), (8, 4))
        self.assertIn('(text "SPARE[1..4]"', recovered.text)


class JunctionTests(unittest.TestCase):
    @staticmethod
    def quarter(x0, y0, x1, y1):
        return {
            "points": [[x0, y0], [x1, y0], [x1, y1]],
            "color": "#ff0000",
            "fill": "#ff0000",
            "width": 0,
        }

    def test_red_pdf_dot_becomes_native_junction(self):
        page = {
            "curves": [
                self.quarter(9.75, 9.75, 10.0, 10.0),
                self.quarter(10.0, 9.75, 10.25, 10.0),
                self.quarter(9.75, 10.0, 10.0, 10.25),
                self.quarter(10.0, 10.0, 10.25, 10.25),
            ],
        }
        wires = [
            {
                "start": {"x": 5.0, "y": 10.0},
                "end": {"x": 10.0, "y": 10.0},
            },
            {
                "start": {"x": 10.0, "y": 10.0},
                "end": {"x": 15.0, "y": 10.0},
            },
            {
                "start": {"x": 10.0, "y": 10.0},
                "end": {"x": 10.0, "y": 15.0},
            },
        ]
        consumed_curves = set()

        junctions = pdf2kicad.decode_junctions(
            page,
            wires,
            consumed_curves,
        )

        self.assertEqual(junctions, [(10.0, 10.0)])
        self.assertEqual(consumed_curves, {0, 1, 2, 3})
        rendered = pdf2kicad._junction(
            pdf2kicad.UuidFactory(b"junction"),
            pdf2kicad.coordinate_transform("A4"),
            junctions[0],
        )
        self.assertIn("(junction", rendered)
        self.assertIn("(at 7.46 7.46)", rendered)
        self.assertIn("(diameter 0)", rendered)

    def test_red_circle_without_three_wire_branches_stays_graphic(self):
        page = {
            "curves": [
                self.quarter(9.75, 9.75, 10.0, 10.0),
                self.quarter(10.0, 9.75, 10.25, 10.0),
                self.quarter(9.75, 10.0, 10.0, 10.25),
                self.quarter(10.0, 10.0, 10.25, 10.25),
            ],
        }
        wires = [{
            "start": {"x": 5.0, "y": 10.0},
            "end": {"x": 15.0, "y": 10.0},
        }]
        consumed_curves = set()

        self.assertEqual(
            pdf2kicad.decode_junctions(page, wires, consumed_curves),
            [],
        )
        self.assertEqual(consumed_curves, set())


class BusTests(unittest.TestCase):
    def test_blue_capture_segment_becomes_native_bus(self):
        buses = pdf2kicad.decode_buses({
            "lines": [
                line("#0000ff", 5.0, 10.0, 15.0, 10.0),
                line("#4200ff", 5.0, 12.0, 15.0, 12.0),
            ],
        })

        self.assertEqual(
            buses,
            [{
                "start": {"x": 5.0, "y": 10.0},
                "end": {"x": 15.0, "y": 10.0},
            }],
        )
        rendered = pdf2kicad._bus(
            pdf2kicad.UuidFactory(b"bus"),
            pdf2kicad.coordinate_transform("A4"),
            buses[0],
        )
        self.assertIn("(bus", rendered)
        self.assertIn("(xy 2.46 7.46)", rendered)
        self.assertIn("(xy 12.46 7.46)", rendered)

    def test_diagonal_wire_touching_bus_becomes_native_entry(self):
        buses = [{
            "start": {"x": 15.0, "y": 5.0},
            "end": {"x": 15.0, "y": 15.0},
        }]
        diagonal = {
            "start": {"x": 15.0, "y": 10.0},
            "end": {"x": 14.0, "y": 11.0},
        }
        horizontal = {
            "start": {"x": 14.0, "y": 11.0},
            "end": {"x": 8.0, "y": 11.0},
        }

        wires, entries = pdf2kicad.decode_bus_entries(
            [diagonal, horizontal],
            buses,
        )

        self.assertEqual(wires, [horizontal])
        self.assertEqual(
            entries,
            [{
                "start": {"x": 14.0, "y": 11.0},
                "end": {"x": 15.0, "y": 10.0},
            }],
        )
        rendered = pdf2kicad._bus_entry(
            pdf2kicad.UuidFactory(b"bus-entry"),
            pdf2kicad.coordinate_transform("A4"),
            entries[0],
        )
        self.assertIn("(bus_entry", rendered)
        self.assertIn("(at 11.46 8.46)", rendered)
        self.assertIn("(size 1.00 -1.00)", rendered)

    def test_bus_range_text_does_not_become_wire_label(self):
        buses = [{
            "start": {"x": 15.0, "y": 5.0},
            "end": {"x": 15.0, "y": 15.0},
        }]
        diagonal = {
            "start": {"x": 15.0, "y": 10.0},
            "end": {"x": 14.0, "y": 11.0},
        }
        bus_text = {
            "text": "MEM1_ADR[5..0]",
            "x": 14.718,
            "y": 9.34,
            "x1": 17.0,
            "y1": 10.34,
            "size": 1.0,
            "angle": 0,
            "color": "#000000",
        }

        self.assertEqual(
            len(pdf2kicad.decode_local_labels(
                {"texts": [bus_text]},
                [diagonal],
                set(),
            )),
            1,
        )
        wires, _entries = pdf2kicad.decode_bus_entries(
            [diagonal],
            buses,
        )
        labels = pdf2kicad.decode_local_labels(
            {"texts": [bus_text]},
            wires,
            set(),
        )

        self.assertEqual(labels, [])


class NoConnectTests(unittest.TestCase):
    def test_brown_cross_at_pin_becomes_native_no_connect(self):
        page = {
            "lines": [
                line(pdf2kicad.NO_CONNECT_COLOR, 7.6, 9.6, 8.4, 10.4),
                line(pdf2kicad.NO_CONNECT_COLOR, 8.4, 9.6, 7.6, 10.4),
            ],
        }
        part = component("U1")
        part["pins"][0]["hot"] = {"x": 8.0, "y": 10.0}
        part["pins"][0]["name"] = "NC"
        consumed_lines = set()

        no_connects = pdf2kicad.decode_no_connects(
            page,
            [part],
            consumed_lines,
        )

        self.assertEqual(no_connects, [(8.0, 10.0)])
        self.assertEqual(consumed_lines, {0, 1})
        rendered = pdf2kicad._no_connect(
            pdf2kicad.UuidFactory(b"no-connect"),
            pdf2kicad.coordinate_transform("A4"),
            no_connects[0],
        )
        self.assertIn("(no_connect", rendered)
        self.assertIn("(at 5.46 7.46)", rendered)
        symbol = pdf2kicad._symbol_definition(
            pdf2kicad.UuidFactory(b"nc-pin"),
            pdf2kicad.coordinate_transform("A4"),
            part,
            "pdf2kicad:U1",
        )
        self.assertIn("(pin passive line", symbol)
        self.assertNotIn("(pin no_connect line", symbol)


class TextRenderingTests(unittest.TestCase):
    def test_pdf_outline_font_is_scaled_and_style_is_preserved(self):
        rendered = pdf2kicad._graphic_text(
            pdf2kicad.UuidFactory(b"styled-text"),
            pdf2kicad.coordinate_transform("A4"),
            {
                "text": "Heading",
                "x": 10.0,
                "y": 10.0,
                "x1": 30.0,
                "y1": 14.0,
                "size": 2.0,
                "angle": 0,
                "color": "#008000",
                "bold": True,
                "italic": True,
            },
        )

        self.assertIn('(face "Arial")', rendered)
        self.assertIn("(size 1.43 1.43)", rendered)
        self.assertIn("(bold yes)", rendered)
        self.assertIn("(italic yes)", rendered)

    @staticmethod
    def residual_text_at(text):
        rendered = pdf2kicad._graphic_text(
            pdf2kicad.UuidFactory(b"residual-text"),
            pdf2kicad.coordinate_transform("A4"),
            {"text": "Y4", "color": "#000000", **text},
        )
        (x, y, angle), = re.findall(
            r"\(at (\S+) (\S+) (\S+)\)", rendered
        )
        # KiCad starts the text at its point, and stands it on the point.
        assert rendered.count("(justify left bottom)") == 1
        return float(x), float(y), int(angle)

    def test_residual_text_stands_in_its_box_at_every_angle(self):
        # A residual text lies at (10, 20)-(40, 24) or, when vertical, at
        # (10, 20)-(14, 50) on the sheet.  KiCad draws it 0.25 mm farther up.
        lying = {"x": 12.54, "y": 22.54, "x1": 42.54, "y1": 26.54}
        standing = {"x": 12.54, "y": 22.54, "x1": 16.54, "y1": 52.54}
        for angle, box, size, expected in (
            (0, lying, 2.8, (10.0, 24.4, 0)),
            (90, standing, 2.8, (14.15, 50.25, 90)),
            # KiCad draws these two upright.
            (180, lying, 2.8, (10.0, 24.4, 0)),
            (270, standing, 2.8, (14.15, 50.25, 90)),
            (0, lying, 1.4, (10.0, 24.2, 0)),
            (90, standing, 1.4, (13.95, 50.25, 90)),
            (180, lying, 1.4, (10.0, 24.2, 0)),
            (270, standing, 1.4, (13.95, 50.25, 90)),
            # No size is taken as 1, and no text is drawn smaller than 0.5.
            (0, lying, 0.35, (10.0, 24.1, 0)),
            (90, standing, 0.35, (13.85, 50.25, 90)),
            (0, lying, 0.0, (10.0, 24.14, 0)),
            (90, standing, 0.0, (13.89, 50.25, 90)),
            (0.3, lying, 2.8, (10.0, 24.4, 0)),
            (359.8, lying, 2.8, (10.0, 24.4, 0)),
            (89.7, standing, 2.8, (14.15, 50.25, 90)),
            (270.2, standing, 2.8, (14.15, 50.25, 90)),
        ):
            with self.subTest(angle=angle, size=size):
                self.assertEqual(
                    self.residual_text_at(
                        {**box, "size": size, "angle": angle}
                    ),
                    expected,
                )

    def test_slanted_residual_text_starts_at_the_corner_of_its_box(self):
        self.assertEqual(
            self.residual_text_at({
                "x": 12.54, "y": 22.54, "x1": 32.54, "y1": 42.54,
                "size": 2.8, "angle": 45,
            }),
            (10.0, 40.0, 45),
        )

    def test_residual_text_is_drawn_where_the_pdf_has_it(self):
        # As KiCad draws a text in Arial: its baseline this many times the
        # size off its point, and everything this far up the page.
        baseline, lift = 0.397, 0.25
        mm = 72 / 25.4
        transform = pdf2kicad.coordinate_transform("A4")
        offsets = {}
        for size in (1.5, 2.3, 4.2):
            with fitz.open() as doc:
                page = doc.new_page(width=200 * mm, height=200 * mm)
                for angle, point in (
                    (0, (30, 40)), (90, (90, 80)),
                    (180, (150, 40)), (270, (150, 80)),
                ):
                    page.insert_text(
                        fitz.Point(*point) * mm, f"LANE{angle}",
                        fontname="helv", fontsize=size * mm, rotate=angle,
                    )
                texts = pdf_dump.extract_texts(page, raw=False)
            for text in texts:
                printed = int(text["angle"])
                self.assertEqual(text["text"], f"LANE{printed}")
                x, y, angle = self.residual_text_at(text)
                left, top = transform.xy(text["x"], text["y"])
                right, bottom = transform.xy(text["x1"], text["y1"])
                y -= lift
                if angle == 0:
                    foot = bottom - (y - baseline * size / 1.4)
                    start = x - left
                else:
                    foot = right - (x - baseline * size / 1.4)
                    start = bottom - y
                offsets[size, printed] = foot
                with self.subTest(size=size, printed=printed):
                    self.assertEqual(angle, printed % 180)
                    self.assertAlmostEqual(start, 0.0, delta=0.011)
                    # Room for descenders below it, and more for capitals
                    # above.
                    self.assertGreater(foot, 0.0)
                    self.assertLess(foot + 0.72 * size, (
                        bottom - top if angle == 0 else right - left
                    ))
                    self.assertAlmostEqual(
                        foot, offsets[size, 0], delta=0.021
                    )
        self.assertEqual(len(offsets), 12)

    def test_component_fields_use_compensated_outline_font(self):
        source_component = component("R1")
        source_component["reference_text"] = {
            "x": 10.0,
            "y": 7.0,
            "x1": 12.0,
            "y1": 8.15,
            "size": 1.15,
            "angle": 0,
            "bold": True,
        }
        source_component["value_text"] = {
            "x": 10.0,
            "y": 17.0,
            "x1": 17.0,
            "y1": 18.15,
            "size": 1.15,
            "angle": 0,
        }

        rendered = pdf2kicad._component_instance(
            pdf2kicad.UuidFactory(b"component-text"),
            pdf2kicad.coordinate_transform("A2"),
            source_component,
            "pdf2kicad:R",
        )

        self.assertEqual(rendered.count('(face "Arial")'), 2)
        self.assertEqual(rendered.count("(size 1.64 1.64)"), 2)
        self.assertEqual(rendered.count("(bold yes)"), 1)


def altium_text(value, x, y, x1, y1, color, font="Times New Roman",
                size=2.28, angle=0):
    return {
        "text": value,
        "x": x,
        "y": y,
        "x1": x1,
        "y1": y1,
        "size": size,
        "angle": angle,
        "color": color,
        "font": font,
    }


def altium_line(color, x1, y1, x2, y2, width=0.254, **extra):
    return {
        "color": color,
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
        "width": width,
        **extra,
    }


def altium_page(**overrides):
    page = {
        "width": 297.0,
        "height": 210.0,
        "flavor": "altium",
        "lines": [],
        "curves": [],
        "rectangles": [],
        "texts": [],
    }
    page.update(overrides)
    return page


def drawn_rectangle(x0, y0, x1, y1, drawn="rectangle", color="#000000",
                    fill=None, width=0.042):
    """A rectangle as extraction gives it: ``(lines, rectangles)``.

    ``drawn`` is "rectangle" for one primitive, "lines" for four lines, not
    all in the same direction, or "outline" for the four of a closed path.
    """
    x0, y0, x1, y1 = (round(value, 3) for value in (x0, y0, x1, y1))
    if drawn == "rectangle":
        return [], [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                     "color": color, "fill": fill, "width": width}]
    if drawn == "lines":
        closed = {}
        sides = ((x1, y0, x0, y0), (x1, y0, x1, y1),
                 (x0, y1, x1, y1), (x0, y1, x0, y0))
    else:
        closed = {"closed": True}
        sides = ((x0, y0, x1, y0), (x1, y0, x1, y1),
                 (x1, y1, x0, y1), (x0, y1, x0, y0))
    return [altium_line(color, *side, width, **closed) for side in sides], []


# Altium's sheet styles: width and height of the outer border, in units of
# 0.254 mm.
ALTIUM_SHEETS = {
    "A4": (1150, 760), "A3": (1550, 1110), "A2": (2230, 1570),
    "A1": (3150, 2230), "A0": (4460, 3150),
    "A": (950, 750), "B": (1500, 950), "C": (2000, 1500),
    "D": (3200, 2000), "E": (4200, 3200),
    "Letter": (1100, 850), "Legal": (1400, 850), "Tabloid": (1700, 1100),
    "OrCAD A": (990, 790), "OrCAD B": (1540, 990), "OrCAD C": (2060, 1560),
    "OrCAD D": (3260, 2060), "OrCAD E": (4280, 3280),
}


def altium_border(scale, style=ALTIUM_SHEETS["A4"], middle=(148.5, 105.0), *,
                  too_wide=0.0, further_in=0.0, inwards=0.0,
                  drawn=("rectangle", "rectangle")):
    """The two rectangles Altium draws around a sheet, as printed at
    ``scale`` around ``middle``: ``(lines, rectangles)``, the outer first.

    ``style`` is the sheet's size as in ALTIUM_SHEETS.  The border is
    ``too_wide`` for its height, a fraction, both rectangles are ``inwards``
    smaller on every side, and the inner one lies ``further_in`` on every
    side.  ``drawn`` is how the outer and the inner one are drawn.
    """
    half_width = style[0] * 0.254 * scale * (1 + too_wide / 2) / 2
    half_height = style[1] * 0.254 * scale * (1 - too_wide / 2) / 2
    lines, rectangles = [], []
    for inset, kind in zip((0.0, 5.08 * scale + further_in), drawn):
        inset += inwards
        parts = drawn_rectangle(
            middle[0] - half_width + inset, middle[1] - half_height + inset,
            middle[0] + half_width - inset, middle[1] + half_height - inset,
            kind,
        )
        lines += parts[0]
        rectangles += parts[1]
    return lines, rectangles


def printed_grid(count, scale, start=0.0, step=1, pitch=1.27, moved=0):
    """``count`` coordinates on every ``step``-th line of a grid from
    ``start`` on, all in full-size mm, as printed at ``scale``.

    ``moved`` of them, spread evenly, are half a pitch off the grid.
    """
    off_grid = {round((index + 0.5) * count / moved - 0.5)
                for index in range(moved)}
    return [
        round((start + pitch * (index * step + (index in off_grid) / 2))
              * scale, 3)
        for index in range(count)
    ]


def altium_wires(xs, ys, color="#000080", width=0.254, **extra):
    """Level wires whose ends lie at all of ``xs`` and ``ys`` and no other."""
    return [
        altium_line(color, xs[2 * index % len(xs)], ys[index % len(ys)],
                    xs[(2 * index + 1) % len(xs)], ys[index % len(ys)],
                    width, **extra)
        for index in range(max(len(xs), len(ys)))
    ]


def junction_dot_curves(x, y, radius=0.25, color="#4b4b94"):
    return [
        {
            "color": color,
            "fill": color,
            "points": points,
            "width": 0.0,
        }
        for points in (
            [[x - radius, y], [x - radius / 2, y - radius / 2], [x, y - radius]],
            [[x, y - radius], [x + radius / 2, y - radius / 2], [x + radius, y]],
            [[x + radius, y], [x + radius / 2, y + radius / 2], [x, y + radius]],
            [[x, y + radius], [x - radius / 2, y + radius / 2], [x - radius, y]],
        )
    ]


def arc_points(cx, cy, radius, start_degrees, end_degrees, steps=8):
    # Sampled arc; angles in degrees, y pointing down as on the page.
    return [
        [
            round(cx + radius * math.cos(math.radians(angle)), 3),
            round(cy + radius * math.sin(math.radians(angle)), 3),
        ]
        for angle in (
            start_degrees + (end_degrees - start_degrees) * step / steps
            for step in range(steps + 1)
        )
    ]


def circle_curves(cx, cy, radius, color, fill, width):
    # A circle as Altium prints it: four quarter curves.
    return [
        {"color": color, "fill": fill, "width": width,
         "points": arc_points(cx, cy, radius, start, start + 90)}
        for start in (180, 270, 0, 90)
    ]


def body_fill_lines(x0, y0, x1, y1):
    # The pale-yellow body fill of an Altium symbol rectangle.
    fill = pdf_dump.ALTIUM_BODY_FILL
    return [
        altium_line(None, x0, y0, x0, y1, fill=fill),
        altium_line(None, x0, y1, x1, y1, fill=fill),
        altium_line(None, x1, y1, x1, y0, fill=fill),
        altium_line(None, x1, y0, x0, y0, fill=fill),
    ]


def decode_altium_page(page):
    pdf_dump.normalize_altium_page(page)
    page["decoded"] = pdf_dump.decode_page(page)
    return pdf2kicad.decode_page(page)


def altium_header(reference, value, x0=80.0, y0=100.0, pins=5):
    # A single-column pin header: body, pins to the right, numbers above
    # the pins, the designator above the body, and the value printed
    # rotated along its left edge, as Altium draws library headers.
    x1, y1 = x0 + 5.1, y0 + 2.54 * pins
    rows = [y0 + 1.27 + 2.54 * index for index in range(pins)]
    lines = body_fill_lines(x0, y0, x1, y1) + [
        altium_line("#000000", x1, row, x1 + 5.1, row) for row in rows
    ]
    rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                   "color": "#800000", "fill": None, "width": 0.042}]
    texts = [
        altium_text(str(index + 1), x1 + 2.0, row - 2.27, x1 + 3.3, row,
                    "#000000", font="Arial")
        for index, row in enumerate(rows)
    ] + [
        altium_text(reference, x0, y0 - 2.3, x0 + 2.0, y0, "#000080"),
        altium_text(value, x0 - 2.3, y0, x0, y1, "#000080", angle=90.0),
    ]
    return lines, rectangles, texts


class AltiumFlavorTests(unittest.TestCase):
    def test_flavor_detected_from_creator(self):
        self.assertEqual(
            pdf_dump.detect_flavor({"creator": "Altium Designer",
                                    "producer": "llPDFLib 3.x"}),
            "altium",
        )

    def test_orcad_and_unknown_metadata_default_to_orcad(self):
        self.assertEqual(
            pdf_dump.detect_flavor({"creator": "OrCAD Capture"}), "orcad"
        )
        self.assertEqual(pdf_dump.detect_flavor(None), "orcad")

    def test_altium_paper_follows_pdf_page_size(self):
        # The page is a hair off A4 and the title block states A3; an
        # Altium PDF is printed 1:1, so the page size decides.
        page = altium_page(
            width=297.2,
            height=209.8,
            texts=[altium_text("A3", 250.0, 195.0, 254.0, 197.28,
                               "#000000")],
        )
        self.assertEqual(pdf2kicad.detect_paper([page], "auto"), "A4")


def drawing(color=None, fill=None):
    # What flavor detection reads of a get_drawings() path.
    def rgb(value):
        return value and tuple(
            int(value[index:index + 2], 16) / 255 for index in (1, 3, 5)
        )

    return {"color": rgb(color), "fill": rgb(fill), "items": []}


def altium_drawings():
    # A wire, a symbol body with its outline, and a pin.
    return [
        drawing("#000080"),
        drawing(fill="#ffffb0"),
        drawing("#800000"),
        drawing("#000000"),
    ]


class FlavorDetectionTests(unittest.TestCase):
    def test_altium_palette_decides_without_metadata(self):
        for metadata in (None, {}, {"creator": "", "producer": None}):
            with self.subTest(metadata=metadata):
                self.assertEqual(
                    pdf_dump.detect_flavor(metadata, [altium_drawings()]),
                    "altium",
                )

    def test_palette_decides_where_the_metadata_names_neither_tool(self):
        self.assertEqual(
            pdf_dump.detect_flavor(
                {"creator": "", "producer": "Example Print Driver 1.0"},
                [altium_drawings()],
            ),
            "altium",
        )

    def test_metadata_naming_a_tool_is_decisive(self):
        def unread():
            raise AssertionError("the drawings were read")
            yield

        for tool, flavor in (
            ("Altium Designer", "altium"),
            ("OrCAD Capture", "orcad"),
            ("ORCAD", "orcad"),
            ("Capture CIS", "orcad"),
        ):
            for key in ("creator", "producer"):
                with self.subTest(tool=tool, key=key):
                    self.assertEqual(
                        pdf_dump.detect_flavor({key: tool}, unread()), flavor
                    )

    def test_pages_without_the_palette_are_passed_over(self):
        cover = [drawing("#000000"), drawing(fill="#ffffff")]
        self.assertEqual(
            pdf_dump.detect_flavor({}, [cover, [], altium_drawings(), cover]),
            "altium",
        )

    def test_reencoded_altium_palette_is_recognized(self):
        page = [
            drawing("#000081"),
            drawing(fill="#ffffaf"),
            drawing("#820101"),
        ]
        self.assertEqual(pdf_dump.detect_flavor({}, [page]), "altium")

    def test_every_altium_sign_is_required_on_one_page(self):
        for missing in ("#000080", "#ffffb0", "#800000"):
            others = [
                path for path in altium_drawings()
                if drawing(missing)["color"]
                not in (path["color"], path["fill"])
            ]
            self.assertEqual(len(others), 3)
            with self.subTest(missing=missing):
                self.assertEqual(
                    pdf_dump.detect_flavor({}, [others]), "orcad"
                )
                self.assertEqual(
                    pdf_dump.detect_flavor(
                        {}, [others, [drawing(missing, missing)]]
                    ),
                    "orcad",
                )

    def test_altium_signs_are_a_stroked_wire_and_a_filled_body(self):
        for page in (
            [drawing(fill="#000080"), drawing(fill="#ffffb0"),
             drawing("#800000")],
            [drawing("#000080"), drawing("#ffffb0"), drawing("#800000")],
            [drawing("#000080"), drawing(fill="#ffffb0"),
             drawing(fill="#800000")],
        ):
            self.assertEqual(pdf_dump.detect_flavor({}, [page]), "orcad")

    def test_an_orcad_stroke_anywhere_rules_altium_out(self):
        for color in (
            pdf_dump.WIRE_COLOR, pdf_dump.BODY_COLOR, pdf_dump.PIN_COLOR,
            "#4301fe",
        ):
            with self.subTest(color=color):
                stroke = drawing(color)
                for pages in (
                    [altium_drawings() + [stroke]],
                    [[stroke], altium_drawings()],
                    [altium_drawings(), [stroke]],
                ):
                    self.assertEqual(
                        pdf_dump.detect_flavor({}, pages), "orcad"
                    )

    def test_colors_both_tools_use_rule_nothing_out(self):
        shared = [
            drawing(color)
            for color in (pdf2kicad.BUS_COLOR, pdf2kicad.JUNCTION_COLOR)
        ]
        self.assertEqual(
            pdf_dump.detect_flavor({}, [altium_drawings() + shared]),
            "altium",
        )
        self.assertEqual(pdf_dump.detect_flavor({}, [shared]), "orcad")


def altium_fill_quad(x0, y0, x1, y1):
    # The body fill as llPDFLib emits it: four zero-width, colourless
    # edges of one filled path.
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    return [
        altium_line(None, ax, ay, bx, by, width=0.0,
                    fill=pdf_dump.ALTIUM_BODY_FILL)
        for (ax, ay), (bx, by) in zip(corners, corners[1:])
    ]


class AltiumNormalizationTests(unittest.TestCase):
    def test_wire_pin_and_graphic_recoloring(self):
        page = altium_page(lines=[
            altium_line("#000080", 20.0, 30.0, 35.0, 30.0),
            altium_line("#0000ff", 40.0, 30.0, 42.5, 32.5),
            altium_line("#000000", 50.0, 30.0, 52.55, 30.0),
            altium_line("#000000", 60.0, 30.0, 62.0, 32.5),
            altium_line("#000000", 70.0, 30.0, 120.0, 30.0, width=0.042),
        ])
        pdf_dump.normalize_altium_page(page)
        wire, graphic, pin, lever, frame = page["lines"]
        self.assertEqual(wire["color"], pdf_dump.WIRE_COLOR)
        self.assertEqual(wire["source_color"], "#000080")
        self.assertEqual(graphic["color"], pdf_dump.BODY_COLOR)
        self.assertEqual(pin["color"], pdf_dump.PIN_COLOR)
        # A sloped black stroke is body art, not a pin.
        self.assertEqual(lever["color"], pdf_dump.BODY_COLOR)
        # Thin template strokes stay black.
        self.assertEqual(frame["color"], "#000000")

    def test_body_fill_quad_becomes_body_and_boxes(self):
        page = altium_page(lines=altium_fill_quad(40.0, 60.0, 55.0, 72.5))
        pdf_dump.normalize_altium_page(page)
        self.assertTrue(
            all(l["color"] == pdf_dump.BODY_COLOR for l in page["lines"])
        )
        boxes = page["altium_body_boxes"]
        self.assertEqual(len(boxes), 1)
        self.assertEqual(
            (boxes[0]["x0"], boxes[0]["y0"], boxes[0]["x1"], boxes[0]["y1"]),
            (40.0, 60.0, 55.0, 72.5),
        )

    def test_junction_dot_and_no_erc_cross_recolor(self):
        page = altium_page(
            lines=[
                altium_line("#ff0000", 30.0, 50.0, 32.05, 52.05,
                            width=0.042),
                # A red decoration dash is far too short for a no-ERC arm.
                altium_line("#ff0000", 60.0, 20.0, 60.8, 20.0, width=0.042),
            ],
            curves=junction_dot_curves(45.0, 40.0),
        )
        pdf_dump.normalize_altium_page(page)
        self.assertEqual(page["lines"][0]["color"], pdf_dump.NO_CONNECT_COLOR)
        self.assertEqual(page["lines"][1]["color"], "#ff0000")
        for curve in page["curves"]:
            self.assertEqual(curve["color"], "#ff0000")
            self.assertEqual(curve["fill"], "#ff0000")

    def test_gray_not_fitted_resistor_keeps_two_pins(self):
        # A not-fitted part prints entirely in gray: the 5 mm body edges
        # must not become pins because they share colour and width with
        # the 2.5 mm stubs (Pdf2KiCad-01x).  The right edge is drawn in
        # two halves that meet at the pin.
        gray = "#bebebe"
        left, right, top, bottom, row = 45.0, 50.0, 39.25, 40.75, 40.0
        strokes = [
            altium_line(gray, left, row, left - 2.5, row),
            altium_line(gray, right, row, right + 2.5, row),
            altium_line(gray, right, row, right, top),
            altium_line(gray, right, top, left, top),
            altium_line(gray, left, top, left, bottom),
            altium_line(gray, left, bottom, right, bottom),
            altium_line(gray, right, bottom, right, row),
        ]
        page = altium_page(lines=strokes)
        pdf_dump.normalize_altium_page(page)
        colors = [stroke["color"] for stroke in strokes]
        self.assertEqual(colors[:2], [pdf_dump.PIN_COLOR] * 2)
        self.assertEqual(colors[2:], [pdf_dump.BODY_COLOR] * 5)
        self.assertEqual(strokes[0]["source_color"], gray)

    def test_text_recoloring_rules(self):
        designator = altium_text("U2", 42.0, 57.5, 45.5, 59.78, "#000080")
        arial_navy = altium_text("7", 150.0, 30.0, 151.3, 32.28, "#000080",
                                 font="Arial")
        titleblock_value = altium_text("DOC-01", 230.0, 190.0, 240.0,
                                       192.28, "#000080")
        dnp_ref = altium_text("R9", 20.0, 20.0, 23.0, 22.28, "#bfbfbf")
        pin_name = altium_text("IN", 41.0, 64.0, 43.0, 66.0, "#000000",
                               font="Courier")
        net_label = altium_text("NET_B", 80.0, 80.0, 88.0, 82.28, "#800000")
        page = altium_page(
            lines=altium_fill_quad(40.0, 60.0, 55.0, 72.5),
            texts=[designator, arial_navy, titleblock_value, dnp_ref,
                   pin_name, net_label],
        )
        pdf_dump.normalize_altium_page(page)
        self.assertEqual(designator["color"], "#000000")
        self.assertEqual(designator["source_color"], "#000080")
        self.assertEqual(arial_navy["color"], "#000080")
        self.assertEqual(titleblock_value["color"], "#000080")
        self.assertEqual(dnp_ref["color"], "#000000")
        self.assertTrue(dnp_ref["dnp"])
        self.assertEqual(pin_name["color"], pdf_dump.PIN_NAME_COLOR)
        self.assertEqual(net_label["color"], "#800000")

    def test_coordinates_snap_to_grid(self):
        page = altium_page(lines=[
            altium_line("#000080", 30.002, 24.98, 45.004, 24.986),
        ])
        pdf_dump.normalize_altium_page(page)
        line = page["lines"][0]
        self.assertEqual(
            (line["x1"], line["y1"], line["x2"], line["y2"]),
            (30.0, 25.0, 45.0, 25.0),
        )

    def test_coincident_coordinates_snap_together_across_a_grid_midpoint(self):
        # TE0725LP U1 pin P4: the pin and its wire differ by float noise
        # straddling 76.925, which rounds them to different grid points.
        page = altium_page(lines=[
            altium_line("#000080", 169.971, 76.928, 190.307, 76.928),
            altium_line("#000000", 164.89, 76.923, 169.971, 76.923),
        ])
        pdf_dump.normalize_altium_page(page)
        wire_line, pin_line = page["lines"]
        self.assertEqual(wire_line["y1"], pin_line["y1"])
        self.assertIn(wire_line["y1"], (76.9, 76.95))

    def test_reference_text_filter(self):
        times = altium_text("R3", 60.0, 20.0, 63.0, 22.28, "#000000")
        courier = altium_text("H12", 60.0, 20.0, 63.5, 22.28, "#000000",
                              font="Courier")
        arial = altium_text("J1", 60.0, 20.0, 62.5, 22.28, "#000000",
                            font="Arial")
        dielectric = altium_text("X7R", 60.0, 20.0, 63.5, 22.28, "#000000")
        self.assertTrue(pdf_dump.is_reference_text(times, "altium"))
        self.assertFalse(pdf_dump.is_reference_text(courier, "altium"))
        self.assertFalse(pdf_dump.is_reference_text(arial, "altium"))
        self.assertFalse(pdf_dump.is_reference_text(dielectric, "altium"))
        # The OrCAD flavor keeps its Arial-based behavior.
        self.assertTrue(pdf_dump.is_reference_text(arial, None))

    def test_altium_designator_prefixes_extend_the_capture_list(self):
        # Relays, board-to-board connectors, jumpers, mounting holes and
        # lamps are Altium designators the Capture list never needed.
        for value in ("K2B", "JM3", "JP2", "MH1", "LP5", "B3", "RN2", "ZD4"):
            text = altium_text(value, 60.0, 20.0, 64.0, 22.28, "#000000")
            self.assertTrue(pdf_dump.is_reference_text(text, "altium"), value)
            self.assertFalse(pdf_dump.is_reference_text(text, None), value)
        # Part numbers printed as values stay values.
        for value in ("LM358", "AB1234", "ZX5100", "X7R"):
            text = altium_text(value, 60.0, 20.0, 66.0, 22.28, "#000000")
            self.assertFalse(pdf_dump.is_reference_text(text, "altium"), value)
        self.assertIs(pdf_dump.reference_re("altium"), pdf_dump.ALTIUM_REF_RE)
        self.assertIs(pdf_dump.reference_re(None), pdf_dump.REF_RE)

    def test_pin_number_candidates_skip_recolored_texts(self):
        ball = altium_text("B7", 60.0, 20.0, 62.0, 22.28, "#000000",
                           font="Arial")
        recolored = {
            **altium_text("R12", 70.0, 20.0, 73.5, 22.28, "#000000"),
            "source_color": "#bfbfbf",
        }
        candidates = pdf_dump._pin_number_candidates(
            [ball, recolored], "altium"
        )
        self.assertEqual([text["text"] for text in candidates], ["B7"])


class AltiumMergedSpanTests(unittest.TestCase):
    def test_reference_value_span_splits_on_space(self):
        page = altium_page(texts=[
            altium_text("R5 4K7", 30.0, 40.0, 42.0, 42.28, "#000000"),
        ])
        pdf2kicad._split_merged_reference_values(page)
        values = [text["text"] for text in page["texts"]]
        self.assertEqual(values, ["R5", "4K7"])
        self.assertLess(page["texts"][0]["x1"], 42.0)
        self.assertEqual(page["texts"][1]["x1"], 42.0)

    def test_adjacent_testpoint_designators_split(self):
        page = altium_page(texts=[
            altium_text("TP3TP4", 30.0, 40.0, 42.0, 42.28, "#000000"),
        ])
        pdf2kicad._split_merged_reference_values(page)
        self.assertEqual(
            [text["text"] for text in page["texts"]], ["TP3", "TP4"]
        )

    def test_tolerance_fused_to_reference_splits(self):
        # llPDFLib merges the tolerance printed above a designator with it.
        page = altium_page(texts=[
            altium_text("5%R3", 30.0, 40.0, 38.0, 42.28, "#000000"),
        ])
        pdf2kicad._split_merged_reference_values(page)
        self.assertEqual(
            [text["text"] for text in page["texts"]], ["5%", "R3"]
        )
        tolerance, reference = page["texts"]
        self.assertEqual(reference["x"], 34.0)
        self.assertEqual(reference["x1"], 38.0)
        self.assertEqual(tolerance["x"], 30.0)
        self.assertEqual(tolerance["x1"], 34.0)
        self.assertTrue(pdf_dump.is_reference_text(reference, "altium"))

    def test_value_tolerance_and_reference_split_three_ways(self):
        page = altium_page(texts=[
            altium_text("47K5%R12", 30.0, 40.0, 38.0, 42.28, "#000000"),
        ])
        pdf2kicad._split_merged_reference_values(page)
        self.assertEqual(
            [text["text"] for text in page["texts"]], ["47K", "5%", "R12"]
        )
        value, tolerance, reference = page["texts"]
        self.assertEqual(value["x"], 30.0)
        self.assertEqual(value["x1"], 33.0)
        self.assertEqual(tolerance["x"], 33.0)
        self.assertEqual(tolerance["x1"], 35.0)
        self.assertEqual(reference["x"], 35.0)
        self.assertEqual(reference["x1"], 38.0)

    def test_plain_values_and_references_are_not_split(self):
        # A package code is not a value, so "1206C8" keeps its tail.
        for value in ("R4", "100nF", "X7R", "1206C8", "LM358"):
            self.assertIsNone(
                pdf2kicad._split_parameter_reference(value), value
            )

    @staticmethod
    def _note_page(note, pin_at=None, font="Times New Roman"):
        # A text 2 mm wide per letter, and a symbol's pin, below its end.
        x, y = pin_at or (28.0 + 2.0 * len(note), 44.0)
        return altium_page(
            lines=[altium_line(pdf2kicad.PIN_COLOR, x, y, x + 2.54, y)],
            texts=[altium_text(note, 30.0, 40.0, 30.0 + 2.0 * len(note),
                               42.28, "#000000", font=font)],
        )

    def _split(self, page):
        pdf2kicad._split_merged_reference_values(page)
        return [text["text"] for text in page["texts"]]

    def test_parameters_and_reference_split_at_their_spaces(self):
        # PyMuPDF joins texts that do not quite meet with a space; the parts
        # keep their places on both sides of it.
        for note, places in (
            ("5% R3", {"5%": (0, 2), "R3": (3, 5)}),
            ("2.5 % C21B", {"2.5 %": (0, 5), "C21B": (6, 10)}),
            ("+5%  L6", {"+5%": (0, 3), "L6": (5, 7)}),
            ("47K 5% R12", {"47K": (0, 3), "5%": (4, 6), "R12": (7, 10)}),
            ("4K7  1% R9", {"4K7": (0, 3), "1%": (5, 7), "R9": (8, 10)}),
            ("22 nF 10% C5",
             {"22 nF": (0, 5), "10%": (6, 9), "C5": (10, 12)}),
            ("600R 25% FB2",
             {"600R": (0, 4), "25%": (5, 8), "FB2": (9, 12)}),
            ("330 1%R11", {"330": (0, 3), "1%": (4, 6), "R11": (6, 9)}),
        ):
            with self.subTest(note=note):
                page = self._note_page(note)
                merged = dict(page["texts"][0])
                self.assertEqual(self._split(page), list(places))
                for text, (start, end) in zip(page["texts"],
                                              places.values()):
                    self.assertEqual(text, {
                        **merged, "text": text["text"],
                        "x": 30.0 + 2.0 * start, "x1": 30.0 + 2.0 * end,
                    })

    def test_notes_at_a_symbol_are_not_split_at_their_spaces(self):
        for note in (
            # Words, or anything but a passive's designator, at the end.
            "5% R2R ladder", "see 1% R14", "1% R14 or R15", "10% C",
            "1% R14 R15", "1%, R14", "R 1% R14", "1% R14,", "1% r14",
            "5% D3", "2% U4", "100% S1", "20% X7",
            # A dielectric.
            "5% C0G", "47pF 5% C0G", "10% X7R",
            # No tolerance, or a value that is none.
            "USB 3.0 C4", "3.3V L1", "10K R8", "0603 C4", "% R4", "1 R4",
            "12MHz 1% C4", "16V 10% C4", "x2 1% R4", "(R14) 1% R15",
            "10K 1% 0603 R8", "1% 10K R8", "10K and 1% R8", "10K R7 1% R8",
        ):
            with self.subTest(note=note):
                page = self._note_page(note)
                before = copy.deepcopy(page["texts"])
                self._split(page)
                self.assertEqual(page["texts"], before)

    def test_designator_ahead_of_other_texts_is_split_as_before(self):
        for note, parts in (("R5 0R", ["R5", "0R"]),
                            ("R5 1% R6", ["R5", "1% R6"]),
                            ("R5 R6", ["R5", "R6"])):
            with self.subTest(note=note):
                self.assertEqual(self._split(self._note_page(note)), parts)

    def test_text_that_can_be_no_designator_is_not_split_at_a_space(self):
        # Designators are printed in Times New Roman; pin names are marked.
        page = self._note_page("1% R14", font="Arial")
        self.assertEqual(self._split(page), ["1% R14"])
        page = self._note_page("1% R14")
        page["texts"][0]["pin_label"] = True
        self.assertEqual(self._split(page), ["1% R14"])
        # Nor is one on a Capture sheet.
        page = self._note_page("1% R14")
        del page["flavor"]
        self.assertEqual(self._split(page), ["1% R14"])

    def test_note_without_a_symbol_beside_it_is_not_split_at_a_space(self):
        # The designator begins at 36 mm and ends at 42 mm.
        for pin_at, parts in (
            ((36.0, 48.0), ["1%", "R14"]), ((36.0, 49.0), ["1% R14"]),
            ((47.0, 41.0), ["1%", "R14"]), ((49.0, 41.0), ["1% R14"]),
            # Beside the tolerance, but not beside the designator.
            ((26.0, 41.0), ["1% R14"]),
        ):
            with self.subTest(pin_at=pin_at):
                page = self._note_page("1% R14", pin_at)
                self.assertEqual(self._split(page), parts)
        # A wire or a drawn line is no symbol.
        for color in (pdf2kicad.WIRE_COLOR, pdf2kicad.BODY_COLOR):
            with self.subTest(color=color):
                page = self._note_page("1% R14")
                page["lines"][0]["color"] = color
                self.assertEqual(self._split(page), ["1% R14"])

    def test_note_on_a_sheet_stays_one_text(self):
        # A wire, and a resistor that has its designator and value.
        page = altium_page(
            lines=[
                altium_line("#000080", 20.0, 150.0, 60.0, 150.0),
                altium_line("#0000ff", 100.0, 60.0, 105.0, 60.0),
                altium_line("#0000ff", 105.0, 60.0, 105.0, 61.5),
                altium_line("#0000ff", 105.0, 61.5, 100.0, 61.5),
                altium_line("#0000ff", 100.0, 61.5, 100.0, 60.0),
                altium_line("#000000", 100.0, 60.75, 97.46, 60.75),
                altium_line("#000000", 105.0, 60.75, 107.54, 60.75),
            ],
            texts=[
                altium_text("R5", 100.0, 57.0, 102.7, 59.28, "#000080"),
                altium_text("10K", 100.0, 62.0, 104.2, 64.28, "#000080"),
                altium_text("1% R14", 100.0, 80.0, 107.4, 82.28, "#000080"),
            ],
        )
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(part["reference"], part["value"], len(part["pins"]))
             for part in semantic["components"]],
            [("R5", "10K", 2)],
        )
        (note,) = [
            text for text in page["texts"]
            if pdf2kicad._text_key(text) not in semantic["consumed_texts"]
        ]
        self.assertEqual((note["text"], note["x"], note["x1"]),
                         ("1% R14", 100.0, 107.4))


class TurnedMergedSpanTests(unittest.TestCase):
    """Merged spans whose text reads upwards, leftwards or downwards."""

    MM = 72 / 25.4
    ORIGIN = (100.0, 100.0)
    ANGLES = (0, 90, 180, 270)
    NAVY, WINE = (0, 0, 0.502), (0.502, 0, 0)

    @classmethod
    def at(cls, angle, along, below):
        # The point so far along a text that starts at the origin and reads
        # at this angle, and so far below its baseline.
        dx, dy = {
            0: (along, below), 90: (below, -along),
            180: (-along, -below), 270: (-below, along),
        }[angle]
        return (cls.ORIGIN[0] + dx, cls.ORIGIN[1] + dy)

    def assert_reach(self, angle, text, start, end):
        # Where the text starts and ends, along the reading direction.
        left, top = self.ORIGIN
        reach = {
            0: (text["x"] - left, text["x1"] - left),
            90: (top - text["y1"], top - text["y"]),
            180: (left - text["x1"], left - text["x"]),
            270: (text["y"] - top, text["y1"] - top),
        }[angle]
        for actual, expected in zip(reach, (start, end)):
            self.assertAlmostEqual(actual, expected, delta=0.005)

    @classmethod
    def width(cls, value, font="tiro"):
        return fitz.get_text_length(value, font, 2.28 * cls.MM) / cls.MM

    @classmethod
    def sheet(cls, angle, parts, color=NAVY, strokes=(), dots=(),
              font="tiro", start=0.0):
        # A page with the parts printed end to end.
        page = fitz.open().new_page(width=297 * cls.MM, height=210 * cls.MM)

        def point(along, below):
            return fitz.Point(*cls.at(angle, along, below)) * cls.MM

        shape = page.new_shape()
        for begin, end, stroke_color in strokes:
            shape.draw_line(point(*begin), point(*end))
            shape.finish(color=stroke_color, width=0.254 * cls.MM,
                         closePath=False)
        for center, radius in dots:
            shape.draw_circle(point(*center), radius * cls.MM)
            shape.finish(color=(0, 0, 1), fill=(0, 0, 1),
                         width=0.042 * cls.MM)
        shape.commit()
        for part in parts:
            page.insert_text(point(start, 0.0), part, fontname=font,
                             fontsize=2.28 * cls.MM, color=color,
                             rotate=angle)
            start += cls.width(part, font)
        return page

    def decode(self, page, merged):
        dumped = pdf_dump.dump_page(page, raw=False, decode=True,
                                    flavor="altium")
        # PyMuPDF has merged the parts.
        self.assertEqual([text["text"] for text in dumped["texts"]], [merged])
        return dumped, pdf2kicad.decode_page(dumped)

    def test_pieces_lie_where_their_parts_are_printed(self):
        # Courier's letters are all equally wide, so the boxes of the pieces
        # are those of the parts printed one by one.
        for parts in (("TP3", "TP45"), ("47K", "5%", "R12")):
            for angle in self.ANGLES:
                with self.subTest(parts=parts, angle=angle):
                    (merged,) = pdf_dump.extract_texts(
                        self.sheet(angle, parts, font="cour"), raw=False
                    )
                    self.assertEqual(merged["text"], "".join(parts))
                    self.assertEqual(merged["angle"], angle)
                    start, alone = 0.0, []
                    for part in parts:
                        alone += pdf_dump.extract_texts(
                            self.sheet(angle, (part,), font="cour",
                                       start=start),
                            raw=False,
                        )
                        start += self.width(part, "cour")
                    pieces = pdf2kicad._split_text_span(merged, parts)
                    self.assertEqual(len(pieces), len(parts))
                    for piece, printed in zip(pieces, alone):
                        for key in ("x", "y", "x1", "y1"):
                            self.assertAlmostEqual(
                                piece.pop(key), printed.pop(key), delta=0.005
                            )
                        self.assertEqual(piece, printed)

    def test_pieces_share_out_their_span(self):
        cuts = {
            "right": ({"x1": 33.0}, {"x": 33.0}),
            "up": ({"y": 45.0}, {"y1": 45.0}),
            "left": ({"x": 35.0}, {"x1": 35.0}),
            "down": ({"y1": 43.0}, {"y": 43.0}),
        }
        for angle, way in (
            (0, "right"), (90, "up"), (180, "left"), (270, "down"),
            (359.8, "right"), (89.8, "up"), (179.7, "left"), (270.4, "down"),
            # A slanting span is cut across its height.
            (30.0, "up"), (135.0, "up"), (200.0, "down"), (315.0, "down"),
        ):
            with self.subTest(angle=angle):
                span = {
                    "text": "R1247K/5", "x": 30.0, "y": 40.0, "x1": 38.0,
                    "y1": 48.0, "angle": angle, "size": 2.28,
                    "color": "#000000", "source_color": "#000080",
                    "font": "Times New Roman", "bold": True, "italic": False,
                }
                before = dict(span)
                pieces = pdf2kicad._split_text_span(span, ("R12", "47K/5"))
                self.assertEqual(span, before)
                self.assertEqual(pieces, [
                    {**span, "text": part, **cut}
                    for part, cut in zip(("R12", "47K/5"), cuts[way])
                ])

    def test_designators_stay_with_their_test_points(self):
        # Two test points side by side under their designators, which meet.
        for angle in self.ANGLES:
            with self.subTest(angle=angle):
                strokes, dots, hot = [], [], {}
                for reference, along in (("TP3", 2.0), ("TP12", 7.0)):
                    strokes += [
                        ((along, 10.9), (along, 6.0), (0, 0, 0)),
                        ((along, 20.9), (along, 10.9), self.NAVY),
                    ]
                    dots.append(((along, 4.73), 1.27))
                    hot[reference] = [self.at(angle, along, 10.9)]
                _page, semantic = self.decode(
                    self.sheet(angle, ("TP3", "TP12"), strokes=strokes,
                               dots=dots),
                    "TP3TP12",
                )
                self.assertEqual(
                    {part["reference"]: [(pin["hot"]["x"], pin["hot"]["y"])
                                         for pin in part["pins"]]
                     for part in semantic["components"]},
                    hot,
                )

    def test_designator_is_kept_ahead_of_its_value(self):
        # A capacitor lying along its designator and value.
        strokes = [
            ((3.0, 2.0), (3.0, 4.6), (0, 0, 1)),
            ((3.8, 2.0), (3.8, 4.6), (0, 0, 1)),
            ((3.0, 3.3), (0.4, 3.3), (0, 0, 0)),
            ((3.8, 3.3), (6.4, 3.3), (0, 0, 0)),
            ((0.4, 3.3), (-9.6, 3.3), self.NAVY),
            ((6.4, 3.3), (16.4, 3.3), self.NAVY),
        ]
        for angle in self.ANGLES:
            with self.subTest(angle=angle):
                _page, semantic = self.decode(
                    self.sheet(angle, ("C18 ", "4u7"), strokes=strokes),
                    "C18 4u7",
                )
                (part,) = semantic["components"]
                self.assertEqual(
                    (part["reference"], part["value"], len(part["pins"])),
                    ("C18", "4u7", 2),
                )
                total = self.width("C18 4u7")
                cut = total * 3 / 7
                self.assert_reach(angle, part["reference_text"], 0.0, cut)
                self.assert_reach(angle, part["value_text"], cut, total)
                self.assertEqual(part["reference_text"]["angle"], angle)
                self.assertEqual(part["value_text"]["angle"], angle)

    # A resistor lying along its texts, its body from 3.0 to 8.0 mm.
    RESISTOR = [
        ((3.0, 1.2), (8.0, 1.2), (0, 0, 1)),
        ((8.0, 1.2), (8.0, 2.7), (0, 0, 1)),
        ((8.0, 2.7), (3.0, 2.7), (0, 0, 1)),
        ((3.0, 2.7), (3.0, 1.2), (0, 0, 1)),
        ((3.0, 1.95), (0.5, 1.95), (0, 0, 0)),
        ((8.0, 1.95), (10.5, 1.95), (0, 0, 0)),
        ((0.5, 1.95), (-9.5, 1.95), NAVY),
        ((10.5, 1.95), (20.5, 1.95), NAVY),
    ]

    def assert_resistor(self, angle, semantic, reference, value):
        (part,) = semantic["components"]
        self.assertEqual((part["reference"], part["value"]),
                         (reference, value))
        self.assertEqual(len(part["pins"]), 2)
        for along in (0.5, 10.5):
            hot = self.at(angle, along, 1.95)
            self.assertEqual(
                sum(math.dist((pin["hot"]["x"], pin["hot"]["y"]), hot) < 0.1
                    for pin in part["pins"]),
                1,
            )
        self.assertEqual(part["reference_text"]["angle"], angle)
        self.assertEqual(part["value_text"]["angle"], angle)
        return part

    def test_designator_and_value_are_split_off_a_tolerance(self):
        for angle in self.ANGLES:
            with self.subTest(angle=angle):
                page, semantic = self.decode(
                    self.sheet(angle, ("10K ", "1% ", "R8"),
                               strokes=self.RESISTOR),
                    "10K 1% R8",
                )
                part = self.assert_resistor(angle, semantic, "R8", "10K")
                letter = self.width("10K 1% R8") / 9
                self.assert_reach(angle, part["value_text"], 0.0, 3 * letter)
                self.assert_reach(angle, part["reference_text"],
                                  7 * letter, 9 * letter)
                (rest,) = [
                    text for text in page["texts"]
                    if pdf2kicad._text_key(text)
                    not in semantic["consumed_texts"]
                ]
                self.assertEqual((rest["text"], rest["angle"]),
                                 ("1%", angle))
                self.assert_reach(angle, rest, 4 * letter, 6 * letter)

    def test_designator_is_split_off_a_tolerance_beside_it(self):
        # Two texts with a gap in which PyMuPDF puts a space, the tolerance
        # level with the designator or half a line above it.
        for angle in self.ANGLES:
            for raised in (0.0, 1.27):
                with self.subTest(angle=angle, raised=raised):
                    page = self.sheet(angle, (), strokes=self.RESISTOR)
                    for text, along, below in (
                        ("1%", 0.4, -raised),
                        ("R7", 0.4 + self.width("1%") + 0.5, 0.0),
                        ("33R", 3.0, 5.0),
                    ):
                        page.insert_text(
                            fitz.Point(*self.at(angle, along, below))
                            * self.MM,
                            text, fontname="tiro", fontsize=2.28 * self.MM,
                            color=self.NAVY, rotate=angle,
                        )
                    dumped = pdf_dump.dump_page(page, raw=False, decode=True,
                                                flavor="altium")
                    self.assertEqual(
                        [text["text"] for text in dumped["texts"]],
                        ["1% R7", "33R"],
                    )
                    semantic = pdf2kicad.decode_page(dumped)
                    self.assert_resistor(angle, semantic, "R7", "33R")

    def test_capture_test_point_is_kept_ahead_of_its_value(self):
        for angle in self.ANGLES:
            with self.subTest(angle=angle):
                corners = [self.at(angle, *corner) for corner in (
                    (3.0, 2.0), (4.0, 3.0), (3.0, 4.0), (2.0, 3.0),
                    (3.0, 2.0),
                )]
                start = self.at(angle, 0.0, -1.0)
                end = self.at(angle, 9.0, 0.0)
                page = {
                    "lines": [
                        line(pdf2kicad.BODY_COLOR, *self.at(angle, 3.0, 4.0),
                             *self.at(angle, 3.0, 5.0)),
                        line(pdf2kicad.PIN_COLOR, *self.at(angle, 3.0, 5.0),
                             *self.at(angle, 3.0, 7.0)),
                    ],
                    "rectangles": [],
                    "curves": [
                        {"points": [list(corner) for corner in edge],
                         "color": pdf2kicad.BODY_COLOR,
                         "fill": pdf2kicad.BODY_COLOR, "width": 0.1}
                        for edge in itertools.pairwise(corners)
                    ],
                    "texts": [{
                        "text": "TP7TP_PAD", "color": "#000000",
                        "x": min(start[0], end[0]),
                        "y": min(start[1], end[1]),
                        "x1": max(start[0], end[0]),
                        "y1": max(start[1], end[1]),
                        "size": 1.0, "angle": angle,
                    }],
                    "decoded": {"components": [], "wires": []},
                }
                (part,), consumed, _lines = pdf2kicad.decode_components(page)
                pdf2kicad.assign_values(page, [part], consumed)
                self.assertEqual(
                    (part["reference"], part["value"], len(part["pins"])),
                    ("TP7", "TP_PAD", 1),
                )
                self.assert_reach(angle, part["reference_text"], 0.0, 3.0)
                self.assert_reach(angle, part["value_text"], 3.0, 9.0)

    def test_repeated_port_names_are_cut_in_reading_order(self):
        # Two ground ports side by side over their names, which meet.
        width = self.width("GND")
        middles = (width / 2, width * 3 / 2)
        strokes = []
        for middle in middles:
            strokes += [
                ((middle - 1.27, -3.0), (middle + 1.27, -3.0), self.WINE),
                ((middle, -3.0), (middle, -5.54), self.WINE),
                ((middle, -5.54), (middle, -15.54), self.NAVY),
            ]
        for angle in self.ANGLES:
            with self.subTest(angle=angle):
                page, semantic = self.decode(
                    self.sheet(angle, ("GND", "GND"), self.WINE, strokes),
                    "GNDGND",
                )
                self.assertEqual(
                    [(text["text"], text["angle"]) for text in page["texts"]],
                    [("GND", angle)] * 2,
                )
                for number, text in enumerate(page["texts"]):
                    self.assert_reach(
                        angle, text, number * width, (number + 1) * width
                    )
                ports = semantic["power_ports"]
                self.assertEqual([port["name"] for port in ports],
                                 ["GND", "GND"])
                for middle in middles:
                    hot = self.at(angle, middle, -5.54)
                    self.assertEqual(
                        sum(math.dist(port["point"], hot) < 0.1
                            for port in ports),
                        1,
                    )
                self.assertEqual(semantic["global_labels"], [])
                self.assertLessEqual(
                    {pdf2kicad._text_key(text) for text in page["texts"]},
                    set(semantic["consumed_texts"]),
                )


class AltiumValueTests(unittest.TestCase):
    def test_ratings_and_tolerances_are_not_passive_values(self):
        for token in ("1%", "6.3V", "16V", "1A", "500mA", "0603", "X7R",
                      "NP0", "+", "1/10W", "100ppm"):
            self.assertTrue(pdf2kicad._is_passive_parameter(token), token)
        for token in ("100nF", "10K", "4R7", "4.7uF", "0R", "3V3",
                      "47mohm/2012/5%/0.25W", "BEAD600R"):
            self.assertFalse(pdf2kicad._is_passive_parameter(token), token)

    def test_tolerance_nearer_than_value_does_not_win(self):
        # The tolerance sits between the designator and the value.
        reference = altium_text("R6", 120.0, 60.0, 123.0, 62.28, "#000000")
        tolerance = altium_text("1%", 120.0, 62.54, 122.0, 64.82, "#000000")
        value = altium_text("4R7", 120.0, 65.08, 123.6, 67.36, "#000000")
        page = altium_page(texts=[reference, tolerance, value])
        component = {
            "reference": "R6",
            "reference_text": reference,
            "bbox": {"x0": 125.0, "y0": 59.0, "x1": 130.0, "y1": 63.0},
            "pins": [],
        }
        consumed = set()
        pdf2kicad.assign_values(page, [component], consumed)
        self.assertEqual(component["value"], "4R7")

    def test_rotated_value_beside_a_header_is_its_value(self):
        # The value printed along the header's left edge was missed, and
        # the header's value came out as "J" (Pdf2KiCad-i79).
        lines, rectangles, texts = altium_header("J2", "Header 1x5")
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("J2", "Header 1x5")],
        )
        self.assertIn(
            pdf2kicad._text_key(texts[-1]), semantic["consumed_texts"]
        )

    @staticmethod
    def _boxed_part(reference, left, right, bottom=(), x0=100.0, y0=60.0,
                    width=15.0, height=10.0):
        # A boxed part as Altium draws it: the designator above the body's
        # top-left corner, pins 2.54 mm apart, numbers above the pin
        # stubs, and pin names inside the body in black Times New Roman.
        # ``left`` and ``right`` list (number, name) from the top row
        # down, None for an empty row, ``bottom`` from left to right; no
        # value is printed.
        x1, y1 = x0 + width, y0 + height
        lines = body_fill_lines(x0, y0, x1, y1)
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": "#800000", "fill": None, "width": 0.042}]
        texts = [altium_text(reference, x0, y0 - 2.3, x0 + 3.0, y0,
                             "#000080")]
        for side, pins in (("left", left), ("right", right)):
            for index, pin in enumerate(pins):
                if pin is None:
                    continue
                number, name = pin
                row = y0 + 2.54 * (index + 1)
                if side == "left":
                    lines.append(altium_line("#000000", x0 - 5.1, row,
                                             x0, row))
                    texts.append(altium_text(number, x0 - 3.0, row - 2.3,
                                             x0 - 1.7, row, "#000000",
                                             font="Arial"))
                    texts.append(altium_text(name, x0 + 1.0, row - 1.0,
                                             x0 + 1.0 + 1.2 * len(name),
                                             row + 1.0, "#000000",
                                             size=2.0))
                else:
                    lines.append(altium_line("#000000", x1, row,
                                             x1 + 5.1, row))
                    texts.append(altium_text(number, x1 + 1.7, row - 2.3,
                                             x1 + 3.0, row, "#000000",
                                             font="Arial"))
                    texts.append(altium_text(name,
                                             x1 - 1.0 - 1.2 * len(name),
                                             row - 1.0, x1 - 1.0,
                                             row + 1.0, "#000000",
                                             size=2.0))
        for index, (number, name) in enumerate(bottom):
            column = x0 + 2.54 * (index + 2)
            lines.append(altium_line("#000000", column, y1,
                                     column, y1 + 5.1))
            texts.append(altium_text(number, column - 2.3, y1 + 1.7,
                                     column, y1 + 3.0, "#000000",
                                     font="Arial", angle=90.0))
            texts.append(altium_text(name, column - 1.0,
                                     y1 - 1.0 - 1.2 * len(name),
                                     column + 1.0, y1 - 1.0, "#000000",
                                     size=2.0, angle=90.0))
        return altium_page(lines=lines, rectangles=rectangles, texts=texts)

    def test_pin_name_below_the_designator_is_not_a_value(self):
        # An oscillator whose value is not printed: the name of its top
        # left pin sits below the designator, aligned with it, and was
        # taken as the value (Pdf2KiCad-i79).  Altium prints pin names
        # black, in the Times New Roman of the parameters it prints navy
        # and the normalization recolors black, but inside the body.
        page = self._boxed_part(
            "Y4",
            left=[("1", "CLK"), ("2", "GND")],
            right=[("4", "VDD"), ("3", "EN")],
        )
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("Y4", "Y")],
        )
        clk = next(t for t in page["texts"] if t["text"] == "CLK")
        self.assertNotIn(pdf2kicad._text_key(clk), semantic["consumed_texts"])

    def test_pin_name_is_not_the_value_of_a_neighbouring_part(self):
        # A capacitor whose value is not read sits beside a part's body;
        # the pin name inside that body is no value of either part.
        part_reference = altium_text("U9", 100.0, 57.7, 103.0, 60.0,
                                     "#000000")
        cap_reference = altium_text("C3", 95.5, 60.0, 97.5, 62.28,
                                    "#000000")
        pin_name = altium_text("VIN", 101.0, 61.5, 104.6, 63.5, "#000000",
                               size=2.0)
        page = altium_page(texts=[part_reference, cap_reference, pin_name])
        components = [
            {
                "reference": "U9",
                "reference_text": part_reference,
                "bbox": {"x0": 100.0, "y0": 60.0, "x1": 115.0, "y1": 70.0},
                "pins": [],
            },
            {
                "reference": "C3",
                "reference_text": cap_reference,
                "bbox": {"x0": 93.0, "y0": 63.0, "x1": 95.0, "y1": 66.0},
                "pins": [],
            },
        ]
        consumed = set()
        pdf2kicad.assign_values(page, components, consumed)
        self.assertEqual([c["value"] for c in components], ["U", "C"])
        self.assertEqual(consumed, set())

    def test_navy_text_inside_a_body_is_still_a_value(self):
        # Only a text printed black inside a body is a pin name; one
        # printed navy is a parameter wherever it was moved to.
        reference = altium_text("U9", 100.0, 57.7, 103.0, 60.0, "#000000")
        for source_color, value in (("#000080", "MOD-7"), (None, "U")):
            text = {**altium_text("MOD-7", 101.0, 60.5, 108.0, 62.78,
                                  "#000000"),
                    "source_color": source_color}
            component = {
                "reference": "U9",
                "reference_text": reference,
                "bbox": {"x0": 100.0, "y0": 60.0, "x1": 115.0, "y1": 70.0},
                "pins": [],
            }
            pdf2kicad.assign_values(
                altium_page(texts=[reference, text]), [component], set()
            )
            self.assertEqual(component["value"], value, source_color)

    def test_value_diagonal_to_a_designator_is_not_aligned_with_it(self):
        # A bead's part number is printed under its designator.  Up and
        # to the left of the designator of a part whose value is not
        # read, it is no value of that part, which must not take it from
        # the bead now that its pin names no longer stand in for a value.
        bead_reference = altium_text("L5", 30.0, 40.0, 32.5, 42.28,
                                     "#000000")
        bead_value = altium_text("FBX0402K601", 30.0, 42.3, 48.0, 44.58,
                                 "#000000")
        part_reference = altium_text("U8", 49.2, 45.4, 52.0, 47.68,
                                     "#000000")
        page = altium_page(texts=[bead_reference, bead_value,
                                  part_reference])
        components = [
            {
                "reference": "L5",
                "reference_text": bead_reference,
                "bbox": {"x0": 27.5, "y0": 40.0, "x1": 30.0, "y1": 48.0},
                "pins": [],
            },
            {
                "reference": "U8",
                "reference_text": part_reference,
                "bbox": {"x0": 49.2, "y0": 47.7, "x1": 67.0, "y1": 57.9},
                "pins": [],
            },
        ]
        pdf2kicad.assign_values(page, components, set())
        self.assertEqual(
            [c["value"] for c in components], ["FBX0402K601", "U"]
        )

    def test_part_without_a_printed_value_takes_its_designator_prefix(self):
        # A regulator whose value is not printed comes out as "U"
        # (Pdf2KiCad-i79), and rightly so: as everywhere in the converter,
        # a part without a printed value takes its designator prefix, the
        # generic value of a KiCad library symbol.  No pin name, not even
        # the rotated one of the bottom pin, stands in for it.
        page = self._boxed_part(
            "U7",
            left=[None, ("1", "VIN"), ("2", "EN")],
            right=[None, ("3", "VOUT"), ("4", "NC")],
            bottom=[("5", "GND")],
            y0=55.0,
            height=12.5,
        )
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("U7", "U")],
        )
        self.assertEqual(
            sorted(p["number"] for p in semantic["components"][0]["pins"]),
            ["1", "2", "3", "4", "5"],
        )

    def test_value_grazing_the_bottom_edge_is_the_value(self):
        # Altium prints a value below the body with the top of its text
        # box a few hundredths of a millimetre above the body's bottom
        # edge.  It was missed, and the part came out as "U"
        # (Pdf2KiCad-0v8).
        page = self._boxed_part(
            "U7",
            left=[None, ("1", "VIN"), ("2", "EN")],
            right=[None, ("3", "VOUT"), ("4", "NC")],
            y0=55.0,
            height=12.5,
        )
        value = altium_text("ZQ8813-33", 100.0, 67.46, 113.5, 69.99,
                            "#000080")
        page["texts"].append(value)
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("U7", "ZQ8813-33")],
        )
        self.assertIn(pdf2kicad._text_key(value), semantic["consumed_texts"])

    def test_text_inside_the_body_by_its_bottom_edge_is_not_a_value(self):
        # A parameter printed inside the body, just above its bottom
        # edge, is not printed below the body.
        page = self._boxed_part(
            "U7",
            left=[None, ("1", "VIN"), ("2", "EN")],
            right=[None, ("3", "VOUT"), ("4", "NC")],
            y0=55.0,
            height=12.5,
        )
        inside = altium_text("ZQ8813-33", 100.5, 64.87, 114.0, 67.4,
                             "#000080")
        page["texts"].append(inside)
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("U7", "U")],
        )
        self.assertNotIn(
            pdf2kicad._text_key(inside), semantic["consumed_texts"]
        )

    def test_ordering_code_with_a_slash_is_not_a_passive_value(self):
        # An ordering code may start with digits and carry its package
        # after a slash; it is no passive value (Pdf2KiCad-gvs).
        for value in ("47QX256T-E/MS", "93ZK08-I/SN"):
            self.assertFalse(
                pdf2kicad._looks_like_passive_value(value), value
            )
        for value in ("10K/0603", "4K7/1%", "0.22u/16V/0603/X5R", "1/10W",
                      "10uF16V/0603", "10UF16V/0603", "47mohm1W/2512"):
            self.assertTrue(
                pdf2kicad._looks_like_passive_value(value), value
            )

    def test_ordering_code_below_the_body_is_the_value(self):
        # A part's ordering code that starts with digits and holds a slash
        # was taken for a passive value, which a U part never takes, and
        # the part came out as "U" (Pdf2KiCad-gvs).
        page = self._boxed_part(
            "U7",
            left=[None, ("1", "SDA"), ("2", "SCL")],
            right=[None, ("3", "VCC"), ("4", "GND")],
            y0=55.0,
            height=12.5,
        )
        value = altium_text("47QX256T-E/MS", 100.0, 67.5, 115.0, 70.03,
                            "#000080")
        page["texts"].append(value)
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("U7", "47QX256T-E/MS")],
        )
        self.assertIn(pdf2kicad._text_key(value), semantic["consumed_texts"])

    def test_passive_value_below_the_body_is_not_the_value(self):
        # A neighbouring resistor's value below the body is still no
        # value of a U part.
        page = self._boxed_part(
            "U7",
            left=[None, ("1", "SDA"), ("2", "SCL")],
            right=[None, ("3", "VCC"), ("4", "GND")],
            y0=55.0,
            height=12.5,
        )
        value = altium_text("4K7/0402", 100.0, 67.5, 109.0, 70.03,
                            "#000080")
        page["texts"].append(value)
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("U7", "U")],
        )
        self.assertNotIn(
            pdf2kicad._text_key(value), semantic["consumed_texts"]
        )

    @unittest.expectedFailure
    def test_value_far_below_and_left_of_the_body_is_the_value(self):
        # Pdf2KiCad-gvs, left open: the value was moved 9 mm below the
        # body and 6 mm left of its left edge.  It is beyond the
        # below-body window of 2.8 text heights, and aligned with neither
        # the body's left edge nor its centre.  Labels and other parts'
        # designators sit as far below bodies, and in line with them, so
        # no wider window tells the value from those.
        page = self._boxed_part(
            "U7",
            left=[None, ("1", "VIN"), ("2", "EN")],
            right=[None, ("3", "VOUT"), ("4", "NC")],
            y0=55.0,
            height=12.5,
        )
        value = altium_text("ZQ8813-33", 94.0, 76.5, 107.5, 79.03,
                            "#000080")
        page["texts"].append(value)
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("U7", "ZQ8813-33")],
        )

    def test_header_value_below_a_p_designated_body_is_the_value(self):
        # Altium designates headers P as well as J; the value of a P
        # header printed below its body was missed, and the header came
        # out as "P" (Pdf2KiCad-gvs).
        page = self._boxed_part(
            "P5",
            left=[],
            right=[("1", "A"), ("2", "B"), ("3", "C")],
            width=5.1,
            height=10.2,
        )
        value = altium_text("Socket 3R", 100.0, 70.4, 110.0, 72.68,
                            "#000080")
        page["texts"].append(value)
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("P5", "Socket 3R")],
        )
        self.assertIn(pdf2kicad._text_key(value), semantic["consumed_texts"])

    @staticmethod
    def _consolas_passive_page(value_text):
        # A resistor whose library prints its parameters navy in Consolas
        # under the Times New Roman designator: the package code, then
        # the value.
        reference = altium_text("R31", 120.0, 60.0, 124.0, 62.0, "#000080",
                                size=2.0)
        package = altium_text("0805", 120.0, 62.4, 124.2, 64.3, "#000080",
                              font="Consolas", size=1.9)
        page = altium_page(texts=[reference, package, value_text])
        pdf_dump.normalize_altium_page(page)
        component = {
            "reference": "R31",
            "reference_text": reference,
            "bbox": {"x0": 116.0, "y0": 60.0, "x1": 118.0, "y1": 66.0},
            "pins": [],
        }
        return page, component

    def test_passive_value_printed_in_consolas_is_the_value(self):
        # The navy Consolas value was skipped as a non-Times text, and
        # the resistor came out as "R" (Pdf2KiCad-gvs).
        value = altium_text("4K7", 120.0, 64.6, 123.2, 66.5, "#000080",
                            font="Consolas", size=1.9)
        page, component = self._consolas_passive_page(value)
        consumed = set()
        pdf2kicad.assign_values(page, [component], consumed)
        self.assertEqual(component["value"], "4K7")
        self.assertIn(pdf2kicad._text_key(value), consumed)

    def test_only_navy_consolas_joins_the_times_parameters(self):
        # Pin texts are black, and Arial is the font of annotations.
        for color, font in (("#000000", "Consolas"), ("#000080", "Arial")):
            value = altium_text("4K7", 120.0, 64.6, 123.2, 66.5, color,
                                font=font, size=1.9)
            page, component = self._consolas_passive_page(value)
            pdf2kicad.assign_values(page, [component], set())
            self.assertEqual(component["value"], "R", (color, font))

    def test_unit_split_from_its_consolas_value_is_not_the_value(self):
        # A value's unit sign may be a text of its own, and stand nearer
        # to the designator's middle than the number.  The sign alone is
        # no value, and the capacitor beside must not be left with the
        # number.
        def navy(value, x, y, x1, font="Consolas"):
            return altium_text(value, x, y, x1, y + 2.0, "#000080",
                               font=font, size=2.0)

        texts = [
            navy("R31", 80.2, 60.0, 83.8, font="Times New Roman"),
            navy("0805", 80.0, 64.4, 84.4),
            navy("7", 80.5, 66.8, 81.6),
            navy("Ω", 81.6, 66.8, 82.7),
            navy("C27", 75.6, 66.9, 79.2, font="Times New Roman"),
            navy("3.3nF", 75.7, 69.3, 81.2),
        ]
        page = altium_page(texts=texts)
        pdf_dump.normalize_altium_page(page)
        components = [
            {
                "reference": text["text"],
                "reference_text": text,
                "bbox": pdf2kicad._text_bbox(text),
                "pins": [],
            }
            for text in (texts[0], texts[4])
        ]
        pdf2kicad.assign_values(page, components, set())
        self.assertEqual([c["value"] for c in components], ["7", "3.3nF"])

    def test_neighbours_consolas_parameter_is_not_a_passive_value(self):
        # A crystal's frequency and an LED's colour, printed like the
        # passives' values, are no passive's value.
        for parameter in ("12MHz 9pF", "48MHz", "GREEN"):
            value = altium_text(parameter, 120.0, 64.6, 127.0, 66.5,
                                "#000080", font="Consolas", size=1.9)
            page, component = self._consolas_passive_page(value)
            pdf2kicad.assign_values(page, [component], set())
            self.assertEqual(component["value"], "R", parameter)

    def test_consolas_title_block_text_is_not_a_passive_value(self):
        # The title block prints its fields navy as well, in the bottom
        # right corner of the sheet.
        reference = altium_text("R31", 250.0, 173.0, 254.0, 175.0,
                                "#000080", size=2.0)
        field = altium_text("10", 250.0, 177.0, 252.2, 178.9, "#000080",
                            font="Consolas", size=1.9)
        page = altium_page(texts=[reference, field])
        pdf_dump.normalize_altium_page(page)
        component = {
            "reference": "R31",
            "reference_text": reference,
            "bbox": {"x0": 246.0, "y0": 172.0, "x1": 248.0, "y1": 176.0},
            "pins": [],
        }
        pdf2kicad.assign_values(page, [component], set())
        self.assertEqual(component["value"], "R")

    def test_consolas_value_over_a_body_is_not_a_pin_name(self):
        # Pin names are printed black: a navy parameter that reaches over
        # another part's body is still one.
        value = altium_text("4K7", 120.0, 64.6, 123.2, 66.5, "#000080",
                            font="Consolas", size=1.9)
        page, component = self._consolas_passive_page(value)
        module = {
            "reference": "U9",
            "reference_text": None,
            "bbox": {"x0": 110.0, "y0": 50.0, "x1": 140.0, "y1": 80.0},
            "pins": [],
        }
        pdf2kicad.assign_values(page, [module, component], set())
        self.assertEqual(component["value"], "4K7")

    def test_consolas_parameter_below_a_header_is_not_the_value(self):
        # A header's pitch, printed navy in Consolas below the body, is a
        # parameter beside the value, not the value.
        page = self._boxed_part(
            "J4",
            left=[],
            right=[("1", "A"), ("2", "B"), ("3", "C"), ("4", "D")],
            width=5.1,
            height=12.7,
        )
        pitch = altium_text("2.00", 100.0, 72.8, 104.4, 74.7, "#000080",
                            font="Consolas", size=1.9)
        page["texts"].append(pitch)
        semantic = decode_altium_page(page)
        self.assertEqual(
            [(c["reference"], c["value"]) for c in semantic["components"]],
            [("J4", "J")],
        )


class AltiumPortTests(unittest.TestCase):
    def _port_polygon(self, x0, y0, x1, y1, tip=2.5):
        # A right-pointing Altium port: box with an arrow head on the right.
        cy = (y0 + y1) / 2
        points = [(x0, y0), (x1, y0), (x1 + tip, cy), (x1, y1), (x0, y1),
                  (x0, y0)]
        return [
            altium_line(pdf_dump.ALTIUM_ACCENT_COLOR, ax, ay, bx, by,
                        width=0.042, fill="#ffff80")
            for (ax, ay), (bx, by) in zip(points, points[1:])
        ]

    def _port_page(self):
        # A port 15 mm long and 2.5 mm high on the end of a wire.  Its
        # name starts 1.27 mm inside the box, near enough to the wire end
        # to pass for a net label once the port is not recognised.
        polygon = self._port_polygon(150.0, 60.0, 165.0, 62.5)
        name = altium_text("SIG_OUT", 151.27, 60.11, 161.27, 62.39,
                           "#800000")
        feed = {"start": {"x": 120.0, "y": 61.25},
                "end": {"x": 150.0, "y": 61.25}, "length": 30.0}
        return altium_page(lines=polygon, texts=[name]), polygon, name, feed

    def test_port_on_a_wire_end_becomes_a_global_label(self):
        page, polygon, name, feed = self._port_page()
        consumed_texts, consumed_lines = set(), set()
        ports = pdf2kicad.decode_ports_altium(
            page, [feed], [], consumed_texts, consumed_lines
        )
        self.assertEqual(len(ports), 1)
        port = ports[0]
        self.assertEqual(port["name"], "SIG_OUT")
        self.assertEqual(port["kind"], "global")
        self.assertEqual(port["point"], (150.0, 61.25))
        self.assertEqual(port["direction"], "right")
        self.assertEqual(port["angle"], 0)
        self.assertEqual(consumed_lines, set(range(len(polygon))))
        self.assertIn(pdf2kicad._text_key(name), consumed_texts)

    def test_port_without_a_wire_stays_graphics(self):
        polygon = self._port_polygon(30.0, 140.0, 42.5, 142.5)
        name = altium_text("UNUSED", 31.27, 140.11, 39.27, 142.39, "#800000")
        page = altium_page(lines=polygon, texts=[name])
        ports = pdf2kicad.decode_ports_altium(page, [], [], set(), set())
        self.assertEqual(ports, [])

    def test_port_name_is_not_taken_as_a_net_label(self):
        page, _polygon, _name, feed = self._port_page()
        page["decoded"] = {"wires": [feed], "components": []}
        semantic = pdf2kicad.decode_page(page)
        labels = semantic["global_labels"]
        self.assertEqual([label["name"] for label in labels], ["SIG_OUT"])
        self.assertTrue(labels[0].get("port"))


class AltiumWireHopTests(unittest.TestCase):
    @staticmethod
    def _over_hop(x, y, radius=0.76):
        # A horizontal wire hops over a crossing one: two quarter arcs
        # bulging upwards (to -y).
        return [
            {"color": pdf_dump.ALTIUM_WIRE_COLOR, "fill": None,
             "width": 0.254, "points": arc_points(x, y, radius, 180, 270)},
            {"color": pdf_dump.ALTIUM_WIRE_COLOR, "fill": None,
             "width": 0.254, "points": arc_points(x, y, radius, 270, 360)},
        ]

    def test_hop_arc_rejoins_the_wire(self):
        # A horizontal wire hops over a vertical one at (60, 40).
        wires = [
            wire(45.0, 40.0, 59.24, 40.0),
            wire(60.76, 40.0, 75.0, 40.0),
            wire(60.0, 30.0, 60.0, 50.0),
        ]
        page = altium_page(curves=self._over_hop(60.0, 40.0))
        consumed = set()
        bridges = pdf2kicad.bridge_wire_hops_altium(page, wires, consumed)
        self.assertEqual(len(bridges), 1)
        bridge = bridges[0]
        self.assertEqual((bridge["start"]["x"], bridge["start"]["y"]),
                         (59.24, 40.0))
        self.assertEqual((bridge["end"]["x"], bridge["end"]["y"]),
                         (60.76, 40.0))
        self.assertEqual(consumed, {0, 1})

    def test_gap_without_an_arc_is_left_open(self):
        wires = [
            wire(45.0, 40.0, 59.24, 40.0),
            wire(60.76, 40.0, 75.0, 40.0),
        ]
        page = altium_page()
        self.assertEqual(
            pdf2kicad.bridge_wire_hops_altium(page, wires, set()), []
        )

    @staticmethod
    def _side_hop(x, y, radius=0.76):
        # A vertical wire hops sideways: two quarter arcs bulging to +x.
        return [
            {"color": pdf_dump.ALTIUM_WIRE_COLOR, "fill": None,
             "width": 0.254, "points": arc_points(x, y, radius, 270, 360)},
            {"color": pdf_dump.ALTIUM_WIRE_COLOR, "fill": None,
             "width": 0.254, "points": arc_points(x, y, radius, 0, 90)},
        ]

    def test_vertical_hop_arc_rejoins_the_wire(self):
        # A vertical wire hops over a horizontal one, its arc bulging
        # sideways out of the gap (Pdf2KiCad-6ue).
        wires = [
            wire(40.0, 20.0, 40.0, 29.24),
            wire(40.0, 30.76, 40.0, 45.0),
            wire(30.0, 30.0, 50.0, 30.0),
        ]
        page = altium_page(curves=self._side_hop(40.0, 30.0))
        consumed = set()
        bridges = pdf2kicad.bridge_wire_hops_altium(page, wires, consumed)
        self.assertEqual(
            [((b["start"]["x"], b["start"]["y"]),
              (b["end"]["x"], b["end"]["y"])) for b in bridges],
            [((40.0, 29.24), (40.0, 30.76))],
        )
        self.assertEqual(consumed, {0, 1})

    def test_vertical_wire_across_a_pin_bank_stays_one_wire(self):
        # A wire runs down beside a header and hops over each of its pin
        # wires; every hop must be bridged.
        radius = 0.76
        rows = (25.0, 27.54, 30.08)
        wires = [wire(35.0, row, 60.0, row) for row in rows]
        top = 22.0
        for row in rows:
            wires.append(wire(37.5, top, 37.5, row - radius))
            top = row + radius
        wires.append(wire(37.5, top, 37.5, 35.0))
        curves = [arc for row in rows for arc in self._side_hop(37.5, row)]
        bridges = pdf2kicad.bridge_wire_hops_altium(
            altium_page(curves=curves), wires, set()
        )
        self.assertEqual(
            sorted(tuple(sorted((b["start"]["y"], b["end"]["y"])))
                   for b in bridges),
            [(row - radius, row + radius) for row in rows],
        )


class AltiumAccentJunctionTests(unittest.TestCase):
    """Junction dots drawn in the color of outlines and power ports."""

    ACCENT = "#800000"
    JOINT = (62.5, 45.0)
    PASSING = (50.0, 45.0, 75.0, 45.0)
    LEFT = (50.0, 45.0, 62.5, 45.0)
    RIGHT = (62.5, 45.0, 75.0, 45.0)
    ABOVE = (62.5, 35.0, 62.5, 45.0)
    BELOW = (62.5, 45.0, 62.5, 55.0)

    def dot(self, dx=0.0, dy=0.0, radius=0.4, color=ACCENT, fill=None):
        return circle_curves(self.JOINT[0] + dx, self.JOINT[1] + dy, radius,
                             color, fill or color, 0.254)

    def page(self, wires, curves, lines=(), **other):
        return altium_page(
            lines=[altium_line("#000080", *drawn) for drawn in wires]
            + list(lines),
            curves=curves, **other,
        )

    @staticmethod
    def rendered(page, semantic):
        return pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"accent-junction"), page, semantic,
            pdf2kicad.coordinate_transform("A4"), "Accent junctions",
            keep_graphics=True,
        )

    def assert_junction(self, page):
        semantic = decode_altium_page(page)
        self.assertEqual(semantic["junctions"], [self.JOINT])
        self.assertEqual(semantic["semantic_curves"],
                         set(range(len(page["curves"]))))
        rendered = self.rendered(page, semantic)
        self.assertEqual(rendered.count("(junction"), 1)
        self.assertNotIn("(polyline", rendered)

    def assert_graphic(self, page, color=ACCENT):
        drawn = [copy.deepcopy(curve["points"]) for curve in page["curves"]]
        semantic = decode_altium_page(page)
        self.assertEqual(semantic["junctions"], [])
        self.assertEqual(semantic["semantic_curves"], set())
        self.assertEqual([curve["points"] for curve in page["curves"]], drawn)
        rendered = self.rendered(page, semantic)
        self.assertNotIn("(junction", rendered)
        self.assertEqual(
            rendered.count(f"(color {pdf2kicad._rgba(color)})"), len(drawn)
        )

    def test_dot_that_joins_wires_is_a_junction(self):
        for name, wires in {
            "T, the wire passes": (self.PASSING, self.BELOW),
            "T, all wires end": (self.LEFT, self.RIGHT, self.ABOVE),
            "crossing, one wire passes":
                (self.PASSING, self.ABOVE, self.BELOW),
            "crossing, all wires end":
                (self.LEFT, self.RIGHT, self.ABOVE, self.BELOW),
        }.items():
            for shifted in (False, True):
                with self.subTest(name, shifted=shifted):
                    page = self.page(wires, self.dot())
                    if shifted:
                        shift_page_colors(page)
                    self.assert_junction(page)

    def test_dot_a_step_of_the_driver_off_the_joint(self):
        # Printed at 0.78 with steps of 0.1 mm, one to the left and up.
        self.assert_junction(self.page(
            (self.PASSING, self.BELOW), self.dot(-0.13, -0.13, radius=0.38)
        ))

    def test_dot_on_a_page_printed_scaled_down(self):
        page = self.page((self.PASSING, self.BELOW), self.dot())
        for stroke in page["lines"]:
            for key in ("x1", "y1", "x2", "y2", "width"):
                stroke[key] /= 2
        for curve in page["curves"]:
            curve["width"] = 0.05
            curve["points"] = [[x / 2, y / 2] for x, y in curve["points"]]
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.5))
        # Drawn that thin it is taken for a hairline, as all in its color.
        self.assertEqual({curve["width"] for curve in page["curves"]},
                         {pdf_dump.ALTIUM_HAIRLINE_MM})
        self.assert_junction(page)

    def test_other_round_art_in_the_accent_color_stays(self):
        tee = (self.PASSING, self.BELOW)
        for name, wires, curves in (
            ("beside the wires", tee, self.dot(0.42, -0.42)),
            ("no wires", (), self.dot()),
            ("on a wire", (self.PASSING,), self.dot()),
            ("on a wire's end", (self.LEFT,), self.dot()),
            ("on a corner", (self.LEFT, self.BELOW), self.dot()),
            ("not filled", tee,
             circle_curves(*self.JOINT, 0.4, self.ACCENT, None, 0.254)),
            ("filled in another color", tee, self.dot(fill="#ffff80")),
            ("large", tee, self.dot(radius=0.762)),
        ):
            for shifted in (False, True):
                with self.subTest(name, shifted=shifted):
                    page = self.page(wires, copy.deepcopy(curves))
                    if shifted:
                        shift_page_colors(page)
                    self.assert_graphic(page)

    def test_dimmed_dot_is_no_junction(self):
        # A dot of a not-fitted part.
        for shifted in (False, True):
            with self.subTest(shifted=shifted):
                page = self.page((self.PASSING, self.BELOW),
                                 self.dot(color="#d0a2a2"))
                if shifted:
                    shift_page_colors(page)
                self.assert_graphic(page, "#d0a2a2")

    def test_mark_on_a_body_beside_joined_wires_stays(self):
        # A pin-1 mark by a pin so short that its wires join beside it.
        x, y = self.JOINT
        page = self.page(
            (self.RIGHT, self.ABOVE, self.BELOW), self.dot(-0.45, -0.4),
            lines=body_fill_lines(x - 5.0, y - 1.27, x, y + 1.27),
        )
        self.assert_graphic(page)
        self.assertEqual(len(page["altium_body_boxes"]), 1)

    def test_filled_circle_of_a_power_port_stays_its_glyph(self):
        # The port stands on a wire of its own, its circle beside a T.
        x, y = self.JOINT[0] - 0.6, self.JOINT[1]
        for radius in (0.51, 0.762):
            with self.subTest(radius=radius):
                hot = (x, y + radius + 1.27)
                page = self.page(
                    (self.RIGHT, self.ABOVE, self.BELOW,
                     (*hot, hot[0] - 12.0, hot[1])),
                    circle_curves(x, y, radius, self.ACCENT, self.ACCENT,
                                  0.254),
                    lines=[altium_line(self.ACCENT, *hot, x, y + radius)],
                    texts=[altium_text("3.1V", x - 2.1, y - radius - 2.78,
                                       x + 2.1, y - radius - 0.5,
                                       self.ACCENT)],
                )
                semantic = decode_altium_page(page)
                self.assertEqual(semantic["junctions"], [])
                (port,) = semantic["power_ports"]
                self.assertEqual((port["name"], port["glyph"]),
                                 ("3.1V", "supply"))
                self.assertEqual(semantic["semantic_curves"], {0, 1, 2, 3})

    def test_dot_at_the_foot_of_a_power_port_is_not_its_circle(self):
        x, y = self.JOINT
        page = self.page(
            (self.PASSING, self.ABOVE), self.dot(),
            lines=[
                altium_line(self.ACCENT, x, y, x, y + 2.54),
                altium_line(self.ACCENT, x - 1.27, y + 2.54, x + 1.27,
                            y + 2.54),
            ],
            texts=[altium_text("GND", x - 2.0, y + 3.0, x + 2.0, y + 5.28,
                               self.ACCENT)],
        )
        semantic = decode_altium_page(page)
        self.assertEqual(semantic["junctions"], [self.JOINT])
        (port,) = semantic["power_ports"]
        self.assertEqual((port["point"], port["glyph"], port["angle"]),
                         (self.JOINT, "ground", 0))

    def test_navy_dot_and_accent_art_do_not_mix(self):
        navy = self.dot(radius=0.5, color="#000080")
        wires = (self.PASSING, self.BELOW)
        with self.subTest("a circle touches the navy dot"):
            page = self.page(wires, navy + self.dot(1.1, 0.0, radius=0.6))
            semantic = decode_altium_page(page)
            self.assertEqual(semantic["junctions"], [self.JOINT])
            self.assertEqual(semantic["semantic_curves"], {0, 1, 2, 3})
        with self.subTest("two dots on one joint"):
            self.assert_junction(self.page(wires, navy + self.dot()))

    def test_accent_dot_means_nothing_on_an_orcad_page(self):
        consumed = set()
        self.assertEqual(
            pdf2kicad.decode_junctions(
                {"curves": self.dot()},
                [wire(*self.PASSING), wire(*self.BELOW)], consumed,
            ),
            [],
        )
        self.assertEqual(consumed, set())


class AltiumRepeatedNameTests(unittest.TestCase):
    def test_edge_to_edge_port_names_split(self):
        # Two 5 mm GND names printed end to end.
        merged = altium_text("GNDGND", 100.0, 60.0, 110.0, 62.28, "#800000")
        page = altium_page(texts=[merged])
        pdf2kicad._split_repeated_net_names(page)
        names = [(text["text"], text["x"], text["x1"]) for text in page["texts"]]
        self.assertEqual(names[0][0], "GND")
        self.assertEqual(names[1][0], "GND")
        self.assertAlmostEqual(names[0][2], 105.0, places=3)
        self.assertAlmostEqual(names[1][1], 105.0, places=3)

    def test_plain_names_are_left_alone(self):
        # A name that merely starts with a repeat, or repeats a unit
        # shorter than three characters, is one name.
        for value in ("GND", "ABCABC_X", "B2B2", "3V3"):
            text = altium_text(value, 100.0, 60.0, 110.0, 62.28, "#800000")
            page = altium_page(texts=[text])
            pdf2kicad._split_repeated_net_names(page)
            self.assertEqual([t["text"] for t in page["texts"]], [value])


class AltiumNetLabelTests(unittest.TestCase):
    def test_negative_rail_name_is_a_net_name(self):
        # Negative rails were rejected by the leading minus.
        for name in ("-15V", "-3V3", "+12V", "GND", "2V5_AUX"):
            self.assertTrue(pdf2kicad.ALTIUM_NET_NAME_RE.match(name), name)
        self.assertFalse(pdf2kicad.ALTIUM_NET_NAME_RE.match("12V 2A"))

    def test_digit_initial_label_becomes_global(self):
        # The label's baseline sits 0.2 mm above its wire.
        wires = [wire(120.0, 75.0, 150.0, 75.0)]
        page = altium_page(texts=[
            altium_text("2V5_AUX", 125.0, 72.52, 134.0, 74.8, "#800000"),
        ])
        consumed = set()
        labels = pdf2kicad.decode_net_labels_altium(page, wires, consumed)
        self.assertEqual(len(labels), 1)
        self.assertEqual(labels[0]["name"], "2V5_AUX")
        self.assertEqual(labels[0]["kind"], "global")
        self.assertEqual(labels[0]["point"][1], 75.0)
        self.assertEqual(len(consumed), 1)

    def test_label_off_wire_is_ignored(self):
        # The text is 17.7 mm above the only wire.
        wires = [wire(120.0, 75.0, 150.0, 75.0)]
        page = altium_page(texts=[
            altium_text("SPARE_NET", 125.0, 55.02, 136.0, 57.3, "#800000"),
        ])
        labels = pdf2kicad.decode_net_labels_altium(page, wires, set())
        self.assertEqual(labels, [])

    def test_stacked_label_takes_the_wire_under_its_baseline(self):
        # TE0725LP V_P/V_N: the lower label's top edge grazes the upper wire
        # more closely than its baseline touches its own.
        wires = [wire(144.55, 120.1, 159.8, 120.1),
                 wire(144.55, 122.65, 159.8, 122.65)]
        page = altium_page(texts=[
            altium_text("V_P", 147.076, 117.553, 151.133, 120.079,
                        "#800000"),
            altium_text("V_N", 147.076, 120.088, 151.512, 122.614,
                        "#800000"),
        ])
        labels = pdf2kicad.decode_net_labels_altium(page, wires, set())
        self.assertEqual(
            {label["name"]: label["point"][1] for label in labels},
            {"V_P": 120.1, "V_N": 122.65},
        )

    def test_label_under_its_wire_still_attaches(self):
        wires = [wire(45.0, 142.95, 70.0, 142.95)]
        page = altium_page(texts=[
            altium_text("GND", 50.0, 144.22, 55.0, 146.74, "#800000"),
        ])
        labels = pdf2kicad.decode_net_labels_altium(page, wires, set())
        self.assertEqual([label["point"][1] for label in labels], [142.95])

    # Wires printed side by side, and the side of its wire that a label at
    # each angle reads on: 90 degrees on the left, 180 below, 270 on the
    # right.
    ROWS = (40.0, 42.54, 45.08)
    READS_ON = {90: -1, 180: 1, 270: 1}

    def rotated_label(self, name, angle, baseline, height, scale,
                      start=35.0):
        """A label whose box, 7 mm long, is ``height`` high."""
        far = baseline + height * self.READS_ON[angle]
        across, along = sorted((baseline, far)), (start, start + 7.0)
        if angle == 180:
            x, x1, y, y1 = *along, *across
        else:
            x, x1, y, y1 = *across, *along
        return altium_text(name, x * scale, y * scale, x1 * scale, y1 * scale,
                           "#800000", size=2.28 * scale, angle=angle)

    def wire_along(self, angle, at, scale, start=30.0, end=60.0):
        at, start, end = at * scale, start * scale, end * scale
        if angle == 180:
            return wire(start, at, end, at)
        return wire(at, start, at, end)

    def labels_at(self, angle, texts, wires, scale):
        """The place across the texts' direction of each label found."""
        consumed = set()
        labels = pdf2kicad.decode_net_labels_altium(
            altium_page(texts=texts), wires, consumed
        )
        self.assertEqual(len(consumed), len(texts))
        axis = 1 if angle == 180 else 0
        return {label["name"]: round(label["point"][axis] / scale, 2)
                for label in labels}

    def test_rotated_labels_side_by_side_take_the_wires_at_their_baselines(
            self):
        # Each far side is 0.02 mm from the next wire, the baseline 0.06 mm
        # from the label's own.
        names = ("SLOT_A", "SLOT_B", "SLOT_C")
        for angle, away in self.READS_ON.items():
            for scale in (1.0, 0.78, 0.6):
                with self.subTest(angle=angle, scale=scale):
                    texts = [
                        self.rotated_label(
                            name, angle, at + 0.06 * away, 2.46, scale,
                        )
                        for name, at in zip(names, self.ROWS)
                    ]
                    wires = [self.wire_along(angle, at, scale)
                             for at in self.ROWS]
                    self.assertEqual(
                        self.labels_at(angle, texts, wires, scale),
                        dict(zip(names, self.ROWS)),
                    )

    def test_rotated_label_beside_a_wire_that_turns_off_at_its_far_corner(
            self):
        # The next wire ends level with the label's end and turns away; only
        # the far corner touches it.
        for angle, away in self.READS_ON.items():
            for scale in (1.0, 0.78, 0.6):
                with self.subTest(angle=angle, scale=scale):
                    own, turning = 40.0, 40.0 + 2.54 * away
                    text = self.rotated_label(
                        "SLOT_A", angle, own + 0.1 * away, 2.7, scale,
                        start=35.02,
                    )
                    corner, beyond = turning * scale, (own + 9 * away) * scale
                    turn = 35.0 * scale
                    wires = [
                        self.wire_along(angle, own, scale),
                        (wire(turn, corner, turn, beyond) if angle == 180
                         else wire(corner, turn, beyond, turn)),
                        self.wire_along(angle, turning, scale, start=20.0,
                                        end=35.0),
                    ]
                    self.assertEqual(
                        self.labels_at(angle, [text], wires, scale),
                        {"SLOT_A": own},
                    )

    def test_rotated_label_is_found_by_its_far_side(self):
        # No wire at its baseline; the next one runs 1 mm past it.
        for angle, away in self.READS_ON.items():
            for scale in (1.0, 0.78, 0.6):
                for neighbours in ((), (40.0 - 3.6 * away,)):
                    with self.subTest(angle=angle, scale=scale,
                                      neighbours=neighbours):
                        text = self.rotated_label(
                            "SLOT_A", angle, 40.0 - 2.6 * away, 2.5, scale,
                        )
                        wires = [self.wire_along(angle, at, scale)
                                 for at in (*neighbours, 40.0)]
                        self.assertEqual(
                            self.labels_at(angle, [text], wires, scale),
                            {"SLOT_A": 40.0},
                        )

    def test_rotated_label_is_found_by_its_end(self):
        # Centred on the end of its wire, with both long sides half its height
        # away.  The next wire runs past it, 1.04 mm from its baseline or its
        # far side.
        for angle, away in self.READS_ON.items():
            for scale in (1.0, 0.78, 0.6):
                for neighbours in ((), (37.46,), (42.54,)):
                    with self.subTest(angle=angle, scale=scale,
                                      neighbours=neighbours):
                        text = self.rotated_label(
                            "SLOT_A", angle, 40.0 - 1.5 * away, 3.0, scale,
                        )
                        wires = [self.wire_along(angle, at, scale)
                                 for at in neighbours]
                        wires.append(self.wire_along(angle, 40.0, scale,
                                                     start=42.1))
                        self.assertEqual(
                            self.labels_at(angle, [text], wires, scale),
                            {"SLOT_A": 40.0},
                        )

    def test_baseline_side_is_the_one_the_pdf_text_stands_on(self):
        # The text is inserted at its baseline, whatever its angle.
        mm = 72 / 25.4
        doc = fitz.open()
        for angle in self.READS_ON:
            page = doc.new_page()
            page.insert_text((80 * mm, 90 * mm), "SLOT_A", fontname="tiro",
                             fontsize=2.28 * mm, rotate=angle)
            (text,) = pdf_dump.extract_texts(page, raw=False)
            text["color"] = "#800000"
            with self.subTest(angle=angle):
                self.assertEqual(text["angle"], angle)
                inserted, sides = (
                    (90.0, (text["y"], text["y1"])) if angle == 180
                    else (80.0, (text["x"], text["x1"]))
                )
                baseline, far = sorted(
                    sides, key=lambda side: abs(side - inserted)
                )
                outwards = 1 if baseline > far else -1
                own = round(baseline + 0.06 * outwards, 2)
                wires = [
                    self.wire_along(angle, at, 1.0, start=70.0, end=110.0)
                    for at in (far - 0.02 * outwards, own)
                ]
                self.assertEqual(
                    self.labels_at(angle, [text], wires, 1.0),
                    {"SLOT_A": own},
                )


class AltiumBarePinLabelTests(unittest.TestCase):
    """Net labels drawn on pins that no wire ends at."""

    # The way a label at each angle reads, and the way its letters stand up.
    FRAMES = {0: ((1, 0), (0, -1)), 90: ((0, -1), (-1, 0)),
              180: ((-1, 0), (0, 1)), 270: ((0, 1), (1, 0))}
    # The way pins on each side of a body point, and where the next one is.
    SIDES = {"left": ((-1, 0), (0, 1)), "right": ((1, 0), (0, 1)),
             "up": ((0, -1), (1, 0)), "down": ((0, 1), (1, 0))}
    # The angle of a label that reads from the body outwards, and the sides
    # on which that is not upside down.
    OUTWARDS = {"left": 180, "right": 0, "up": 90, "down": 270}
    READABLE = ("right", "up", "down")
    OPPOSITE = {"left": "right", "right": "left", "up": "down", "down": "up"}
    # How far above the side of the text's box its baseline is: none, and the
    # room for descenders of Times New Roman at the size of the labels.
    RISES = (0.0, 0.5)

    def label(self, name, angle, at, length=5.0, rise=0.5, size=2.28,
              color="#800000"):
        """A text that starts at ``at``, ``rise`` above the side of its
        box."""
        read, up = self.FRAMES[angle]
        corners = [
            tuple(at[axis] + read[axis] * along + up[axis] * (across - rise)
                  for axis in (0, 1))
            for along, across in ((0.0, 0.0), (length, 1.32 * size))
        ]
        (x, x1), (y, y1) = (sorted(values) for values in zip(*corners))
        return altium_text(name, x, y, x1, y1, color, size=size, angle=angle)

    def connector(self, side, at=(100.0, 80.0), pins=3, pitch=2.54,
                  length=5.08, reference="J7"):
        """A connector whose first pin ends at ``at``: the lines, rectangles
        and texts of it, and the ends of its pins."""
        out, step = self.SIDES[side]
        hots = [tuple(round(at[axis] + step[axis] * pitch * index, 3)
                      for axis in (0, 1)) for index in range(pins)]
        roots = [tuple(round(hot[axis] - out[axis] * length, 3)
                       for axis in (0, 1)) for hot in hots]
        back = [tuple(roots[index][axis] - out[axis] * 5.08
                      + step[axis] * beyond for axis in (0, 1))
                for index, beyond in ((0, -1.27), (-1, 1.27))]
        front = [tuple(roots[index][axis] + step[axis] * beyond
                       for axis in (0, 1))
                 for index, beyond in ((0, -1.27), (-1, 1.27))]
        (x0, x1), (y0, y1) = (
            (min(values), max(values)) for values in zip(*back, *front)
        )
        lines = body_fill_lines(x0, y0, x1, y1) + [
            altium_line("#000000", *root, *hot)
            for root, hot in zip(roots, hots)
        ]
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": "#800000", "fill": None, "width": 0.042}]
        left, top = (
            (x0 + 0.2, y0 - 2.3) if side != "up" else (x0 - 4.0, y0 + 2.0)
        )
        texts = [altium_text(reference, left, top, left + 2.3, top + 2.3,
                             "#000080")]
        return lines, rectangles, texts, hots

    @staticmethod
    def page(*parts, texts=(), lines=()):
        return altium_page(
            lines=[item for part in parts for item in part[0]] + list(lines),
            rectangles=[item for part in parts for item in part[1]],
            texts=[item for part in parts for item in part[2]] + list(texts),
        )

    def labels(self, page):
        """The points of the labels found, by name."""
        found = decode_altium_page(page)["global_labels"]
        self.assertEqual(len({label["name"] for label in found}), len(found))
        return {label["name"]: label["point"] for label in found}

    def assert_at(self, found, expected, tolerance=0.06):
        # Strokes are snapped to the 0.05 mm grid.
        self.assertEqual(sorted(found), sorted(expected))
        for name, point in expected.items():
            self.assertLessEqual(math.dist(found[name], point), tolerance,
                                 (name, found[name], point))

    def assert_points(self, label, direction):
        self.assertEqual(label["direction"], direction)
        self.assertEqual(label["angle"], self.OUTWARDS[direction])

    def directions(self, page):
        """Which way the labels found point, by name."""
        found = decode_altium_page(page)["global_labels"]
        self.assertEqual(len({label["name"] for label in found}), len(found))
        for label in found:
            self.assert_points(label, label["direction"])
        return {label["name"]: label["direction"] for label in found}

    @staticmethod
    def sheet(page, rcl=False):
        """The sheet a page is emitted as, as text and as read back."""
        semantic = decode_altium_page(page)
        transform = pdf2kicad.coordinate_transform("A4", "altium", page)
        for part in semantic["components"]:
            pdf2kicad._enrich_component(
                part, transform, infer_footprints=False, use_kicad_rcl=rcl
            )
        for number, port in enumerate(semantic["power_ports"], 1):
            port["reference"] = f"#PWR{number}"
        groups = pdf2kicad.detect_multi_units([semantic])
        pdf2kicad._undo_unfaithful_pin_lengths(semantic, transform, groups)
        if rcl:
            pdf2kicad._undo_unfaithful_passives(semantic, transform, groups)
        text = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"labels"), page, semantic, transform,
            "Labels", True, groups,
        )
        return text, synthetic_checks.read_sheet("sheet", text)

    def named_nets(self, page, rcl=False):
        """The pins on each named net, by their rank on their part."""
        nets = {}
        for net in kicad_connections(self.sheet(page, rcl)[1]):
            names = frozenset(m[1] for m in net if m[0] == "name")
            if names:
                nets[names] = {(m[0], m[2]) for m in net if m[0] != "name"}
        return nets

    def test_label_at_the_end_of_a_bare_pin(self):
        directions = {0: "right", 90: "up", 180: "left", 270: "down"}
        for side in self.SIDES:
            for angle, direction in directions.items():
                for rise in self.RISES:
                    with self.subTest(side=side, angle=angle, rise=rise):
                        part = self.connector(side)
                        hot = part[3][1]
                        text = self.label("TRIM", angle, hot, rise=rise)
                        page = self.page(part, texts=[text])
                        semantic = decode_altium_page(page)
                        (label,) = semantic["global_labels"]
                        self.assert_at({label["name"]: label["point"]},
                                       {"TRIM": hot})
                        # Exactly on the pin, or it would not be joined to it.
                        (component,) = semantic["components"]
                        self.assertIn(label["point"], [
                            (pin["hot"]["x"], pin["hot"]["y"])
                            for pin in component["pins"]
                        ])
                        self.assertEqual(label["kind"], "global")
                        # It points the way it reads, but not over its pin.
                        self.assert_points(
                            label, side if direction == self.OPPOSITE[side]
                            else direction,
                        )
                        self.assertIn(pdf2kicad._text_key(text),
                                      semantic["consumed_texts"])

    def test_labels_along_bare_pins_from_the_body_outwards(self):
        # They start at the body and end on the pin, at its end or past it.
        for side, angle in self.OUTWARDS.items():
            for length in (3.5, 5.08, 8.0):
                for rise in self.RISES:
                    with self.subTest(side=side, length=length, rise=rise):
                        part = self.connector(side)
                        out = self.SIDES[side][0]
                        page = self.page(part, texts=[
                            self.label(name, angle,
                                       (hot[0] - 5.08 * out[0],
                                        hot[1] - 5.08 * out[1]),
                                       length=length, rise=rise)
                            for name, hot in zip(("RX", "TX", "ALERT"),
                                                 part[3])
                        ])
                        self.assert_at(
                            self.labels(page),
                            dict(zip(("RX", "TX", "ALERT"), part[3])),
                        )

    def test_label_along_a_bare_pin_reads_towards_the_body(self):
        # Upright on a left pin, it starts short of the pin's end and ends
        # short of the body.
        part = self.connector("left")
        x, y = part[3][1]
        page = self.page(part, texts=[
            self.label("RX", 0, (x + 1.0, y), length=3.5),
        ])
        self.assert_at(self.labels(page), {"RX": (x, y)})

    def test_label_along_a_bare_pin_points_away_from_the_body(self):
        # Printed short of the pin's end, up to it and past it, outwards from
        # the body or towards it.
        for side, outwards in self.OUTWARDS.items():
            out = self.SIDES[side][0]
            for turn, start, length in (
                (0, -5.08, 3.5), (0, -5.08, 5.08), (0, -5.08, 8.0),
                (0, -5.08, 12.0), (0, -2.0, 1.5), (0, -2.0, 6.0),
                (180, -1.0, 3.5), (180, -2.0, 1.5),
            ):
                with self.subTest(side=side, turn=turn, start=start,
                                  length=length):
                    part = self.connector(side)
                    hot = part[3][1]
                    page = self.page(part, texts=[self.label(
                        "RX", (outwards + turn) % 360,
                        (hot[0] + start * out[0], hot[1] + start * out[1]),
                        length=length,
                    )])
                    (label,) = decode_altium_page(page)["global_labels"]
                    self.assert_at({label["name"]: label["point"]},
                                   {"RX": hot})
                    self.assert_points(label, side)

    def test_label_on_a_wire_points_the_way_it_reads(self):
        # Also over the pin that the wire ends at.
        for side, (out, _step) in self.SIDES.items():
            with self.subTest(side=side):
                part = self.connector(side)
                x, y = part[3][1]
                page = self.page(part, texts=[self.label(
                    "RX", self.OUTWARDS[self.OPPOSITE[side]], (x, y),
                )], lines=[altium_line("#000080", x, y, x + 20.0 * out[0],
                                       y + 20.0 * out[1])])
                self.assertEqual(self.directions(page),
                                 {"RX": self.OPPOSITE[side]})

    def test_label_is_not_turned_onto_what_is_at_the_end_of_its_pin(self):
        # A label at the end of a right pin that reads towards the body, and
        # what else is there.
        part = self.connector("right")
        x, y = part[3][1]
        port = [(x, y - 1.27), (x + 15.0, y - 1.27), (x + 17.5, y),
                (x + 15.0, y + 1.27), (x, y + 1.27), (x, y - 1.27)]

        def bar(dx, dy):
            x1, y1 = x + 2.54 * dx, y + 2.54 * dy
            return [altium_line("#800000", x, y, x1, y1),
                    altium_line("#800000", x1 - 1.27 * dy, y1 - 1.27 * dx,
                                x1 + 1.27 * dy, y1 + 1.27 * dx)]

        marker = [altium_line("#ff0000", x - 1.0, y - 1.0, x + 1.0, y + 1.0,
                              0.042),
                  altium_line("#ff0000", x - 1.0, y + 1.0, x + 1.0, y - 1.0,
                              0.042)]
        for name, lines, texts, others, direction in (
            ("power port outwards", bar(1, 0),
             [altium_text("GND", x + 2.9, y - 1.5, x + 8.0, y + 1.5,
                          "#800000")], {}, "left"),
            ("power port upwards", bar(0, -1),
             [altium_text("GND", x - 2.5, y - 5.9, x + 2.5, y - 2.9,
                          "#800000")], {}, "right"),
            ("power port downwards", bar(0, 1),
             [altium_text("GND", x - 2.5, y + 2.9, x + 2.5, y + 5.9,
                          "#800000")], {}, "right"),
            ("no-ERC marker", marker, [], {}, "right"),
            ("port", [altium_line("#800000", *start, *end, width=0.042,
                                  fill="#ffff80")
                      for start, end in zip(port, port[1:])],
             [altium_text("SIG_OUT", x + 1.27, y - 1.14, x + 11.27, y + 1.14,
                          "#800000")], {"SIG_OUT": "right"}, "left"),
            ("label outwards", [], [self.label("SENSE", 0, (x, y))],
             {"SENSE": "right"}, "left"),
            ("label outwards along the pin", [],
             [self.label("SENSE", 0, (x - 5.08, y), length=12.0)],
             {"SENSE": "right"}, "left"),
            ("label upwards", [], [self.label("SENSE", 90, (x, y))],
             {"SENSE": "up"}, "right"),
            # These two are on each other whichever way they point.
            ("label over the pin", [],
             [self.label("SENSE", 0, (x - 5.08, y), length=4.0)],
             {"SENSE": "right"}, "right"),
            # What is further out is crossed.
            ("wire further out",
             [altium_line("#000080", x + 2.5, y - 20.0, x + 2.5, y + 20.0)],
             [], {}, "right"),
            ("label of the next row", [],
             [self.label("SENSE", 0, part[3][2])], {"SENSE": "right"},
             "right"),
        ):
            for order in (1, -1):
                with self.subTest(name, order=order):
                    own = [self.label("AUX_IN", 180, (x, y))]
                    semantic = decode_altium_page(self.page(
                        part, lines=[dict(line) for line in lines],
                        texts=([dict(text) for text in texts] + own)[::order],
                    ))
                    self.assertEqual(len(semantic["power_ports"]),
                                     1 if "power" in name else 0)
                    self.assertEqual(len(semantic["no_connects"]),
                                     1 if "ERC" in name else 0)
                    self.assertEqual(
                        {label["name"]: label["direction"]
                         for label in semantic["global_labels"]},
                        {"AUX_IN": direction, **others},
                    )

    def test_label_is_not_turned_onto_a_text(self):
        # A label that reads towards the body from the end of its pin, and a
        # text 3 mm high: how far past that end it is, and how far to the
        # side of the pin.  The label would be drawn 2.54 mm wide and, with
        # this name, about 10.5 mm long, 1.1 mm of it the point at each end.
        for side, (out, across) in self.SIDES.items():
            pins = [{"pins": [{"hot": {"x": 100.0, "y": 80.0},
                               "other": {"x": 100.0 - 5.0 * out[0],
                                         "y": 80.0 - 5.0 * out[1]}}]}]
            for past, beside, reads_along, on_it in (
                # Just past the end, above the pin and below it.
                ((0.2, 5.0), (-2.6, 0.4), True, True),
                ((0.2, 5.0), (0.2, 3.2), True, True),
                # The room above and below the letters does not count ...
                ((0.2, 5.0), (-3.4, -0.4), True, True),
                ((0.2, 5.0), (0.4, 3.4), True, True),
                ((0.2, 5.0), (-3.6, -0.6), True, False),
                ((0.2, 5.0), (0.6, 3.6), True, False),
                # ... nor do the points of the label.
                ((9.2, 14.0), (-1.5, 1.5), True, True),
                ((9.6, 14.0), (-1.5, 1.5), True, False),
                ((-0.5, 1.3), (-1.5, 1.5), True, True),
                ((-0.5, 0.9), (-1.5, 1.5), True, False),
                ((-5.0, -0.2), (-2.6, 0.4), True, False),
                # It reads square to the pin.
                ((8.5, 11.5), (-1.5, 3.0), False, True),
                ((8.8, 11.8), (-1.5, 3.0), False, False),
                ((4.0, 7.0), (1.1, 5.0), False, True),
                ((4.0, 7.0), (1.4, 5.0), False, False),
            ):
                for angle in (0, 180):
                    with self.subTest(side=side, past=past, beside=beside,
                                      angle=angle):
                        (x, x1), (y, y1) = (
                            sorted(start + out[axis] * along
                                   + across[axis] * aside
                                   for along, aside in zip(past, beside))
                            for axis, start in ((0, 100.0), (1, 80.0))
                        )
                        lies = reads_along == (out[1] == 0)
                        note = altium_text(
                            "NOTE", x, y, x1, y1, "#000000",
                            angle=angle + (0 if lies else 90),
                        )
                        (label,) = pdf2kicad.decode_net_labels_altium(
                            altium_page(texts=[note, self.label(
                                "AUX_IN", self.OUTWARDS[self.OPPOSITE[side]],
                                (100.0, 80.0),
                            )]), [], set(), pins,
                        )
                        self.assertEqual(label["point"], (100.0, 80.0))
                        self.assert_points(
                            label, self.OPPOSITE[side] if on_it else side,
                        )

    def test_room_for_a_label_depends_on_its_name(self):
        pins = [{"pins": [{"hot": {"x": 100.0, "y": 80.0},
                           "other": {"x": 95.0, "y": 80.0}}]}]
        note = altium_text("NOTE", 106.0, 78.5, 111.0, 81.5, "#000000")
        for name, direction in (("V", "right"), ("RX", "right"),
                                ("BUSY", "left"), ("AUX_IN", "left")):
            with self.subTest(name):
                (label,) = pdf2kicad.decode_net_labels_altium(
                    altium_page(texts=[
                        note, self.label(name, 180, (100.0, 80.0)),
                    ]), [], set(), pins,
                )
                self.assert_points(label, direction)

    def test_only_labels_with_a_text_past_their_pins_are_not_turned(self):
        # Two notes stand on two of four rows, as net labels do, and reach to
        # the rows before these.
        for side, (out, step) in self.SIDES.items():
            for first, as_printed in ((0, {0, 1}), (2, {1, 2, 3})):
                with self.subTest(side=side, first=first):
                    part = self.connector(side, pins=4)
                    inwards = self.OUTWARDS[self.OPPOSITE[side]]
                    names = ("RX", "TX", "ALERT", "RESET")
                    texts = [self.label(name, inwards, hot)
                             for name, hot in zip(names, part[3])]
                    for row in (first, first + 1):
                        corners = [
                            tuple(part[3][row][axis] + out[axis] * along
                                  + step[axis] * beside for axis in (0, 1))
                            for along, beside in ((0.2, -3.0), (4.5, 0.0))
                        ]
                        (x, x1), (y, y1) = (
                            sorted(values) for values in zip(*corners)
                        )
                        texts.append(altium_text(
                            f"NOTE{'AB'[row - first]}", x, y, x1, y1,
                            "#000000", angle=inwards % 180,
                        ))
                    self.assertEqual(
                        self.directions(self.page(part, texts=texts)),
                        {name: self.OPPOSITE[side] if row in as_printed
                         else side for row, name in enumerate(names)},
                    )

    def test_texts_of_parts_and_labels_past_the_pin_of_a_label(self):
        # What a label at the end of a right pin would be drawn on.
        part = self.connector("right")
        x, y = part[3][1]
        facing = self.connector("left", at=(x + 2.54, y), pins=1,
                                reference="J8")
        box = self.connector("left", at=(x + 2.0, y + 10.0), pins=2,
                             reference="U5")
        row = y - 2.54

        def wired(y):
            return [altium_line("#000080", x + 2.0, y, x + 20.0, y)]

        for name, parts, texts, lines, others, direction in (
            ("pin number", (facing,), [altium_text(
                "14", x + 4.0, y - 1.7, x + 5.4, y - 0.2, "#000000",
                size=1.1,
            )], [], {}, "left"),
            ("designator", (box,), [altium_text(
                "U6", x + 2.0, y - 2.0, x + 5.0, y + 1.0, "#000080",
            )], [], {}, "left"),
            ("no text", (facing,), [], [], {}, "right"),
            # Other labels are drawn elsewhere than their texts.
            ("label turned away", (facing,),
             [self.label("SENSE", 0, facing[3][0])], [],
             {"SENSE": "left"}, "right"),
            ("label on the wire of the row above", (),
             [self.label("SENSE", 0, (x + 3.0, row))], wired(row),
             {"SENSE": "right"}, "right"),
            ("label on the wire of the row below", (),
             [self.label("SENSE", 0, (x + 3.0, y + 2.54))], wired(y + 2.54),
             {"SENSE": "right"}, "right"),
            ("label on a wire ahead", (),
             [self.label("SENSE", 0, (x + 3.0, y))], wired(y),
             {"SENSE": "right"}, "left"),
            ("label across a wire ahead", (),
             [self.label("SENSE", 270, (x + 3.0, y - 4.0))],
             [altium_line("#000080", x + 3.0, y - 10.0, x + 3.0, y + 10.0)],
             {"SENSE": "down"}, "left"),
        ):
            with self.subTest(name):
                page = self.page(part, *parts, lines=lines, texts=[
                    *texts, self.label("AUX_IN", 180, (x, y)),
                ])
                self.assertEqual(self.directions(page),
                                 {"AUX_IN": direction, **others})

    def test_label_where_pins_of_several_parts_end(self):
        # Where two are end to end, a label along them covers one of them
        # either way.
        right = self.connector("right", pins=1)
        at = right[3][0]
        left = self.connector("left", pins=1, reference="J8")
        up = self.connector("up", pins=1, reference="J9")
        down = self.connector("down", pins=1, reference="J10")
        for name, parts, angle, direction in (
            ("end to end", (right, left), 0, "right"),
            ("end to end", (right, left), 180, "left"),
            ("end to end", (up, down), 90, "up"),
            ("end to end", (up, down), 270, "down"),
            ("across both", (right, left), 90, "up"),
            ("across both", (right, left), 270, "down"),
            ("corner", (right, up), 180, "right"),
            ("corner", (right, up), 270, "up"),
            ("corner", (right, up), 0, "right"),
            ("corner", (right, up), 90, "up"),
            ("T", (right, up, left), 270, "up"),
            ("T", (right, up, left), 180, "left"),
        ):
            for order in (1, -1):
                with self.subTest(name, angle=angle, order=order):
                    page = self.page(*parts[::order], texts=[
                        self.label("LINK", angle, at),
                    ])
                    self.assertEqual(self.directions(page),
                                     {"LINK": direction})

    def test_how_near_the_end_of_a_pin_that_meets_the_pin_of_a_label_is(self):
        # A label at the end of a pin that reads along it, and how far from
        # there another pin points the other way.
        pin = {"hot": {"x": 100.0, "y": 80.0}, "other": {"x": 95.0, "y": 80.0}}
        for gap, direction in ((0.0, "left"), (0.25, "left"),
                               (0.35, "right")):
            with self.subTest(gap=gap):
                facing = {"hot": {"x": 100.0 + gap, "y": 80.0},
                          "other": {"x": 105.0, "y": 80.0}}
                (label,) = pdf2kicad.decode_net_labels_altium(
                    altium_page(texts=[
                        self.label("TX", 180, (99.9, 80.0)),
                    ]), [], set(), [{"pins": [pin, facing]}],
                )
                self.assertEqual(label["point"], (100.0, 80.0))
                self.assert_points(label, direction)

    def test_label_on_a_slanted_pin_or_one_without_a_length(self):
        # A slanted pin is emitted in the direction it is nearest to, and a
        # label along that points away from it.  A pin without a length has
        # no direction.
        for other, outwards in (
            ((95.0, 80.0), "right"), ((95.0, 77.0), "right"),
            ((95.0, 75.0), "right"), ((97.0, 75.0), "down"),
            ((100.0, 75.0), "down"), ((100.0, 80.0), None),
        ):
            for reads, angle in self.OUTWARDS.items():
                with self.subTest(other=other, angle=angle):
                    (label,) = pdf2kicad.decode_net_labels_altium(
                        altium_page(texts=[
                            self.label("TX", angle, (100.0, 80.0)),
                        ]), [], set(), [{"pins": [
                            {"hot": {"x": 100.0, "y": 80.0},
                             "other": {"x": other[0], "y": other[1]}},
                        ]}],
                    )
                    self.assertEqual(label["point"], (100.0, 80.0))
                    self.assert_points(
                        label, outwards if outwards == self.OPPOSITE[reads]
                        else reads,
                    )

    def test_labels_of_neighbouring_rows_take_their_own_pins(self):
        names = ("RX", "TX", "ALERT")
        for side, angle in (("left", 0), ("right", 0), ("up", 90),
                            ("down", 270), ("left", 180)):
            for pitch in (2.54, 1.27):
                for size in (2.28, 1.14):
                    for rise in (0.0, 0.22 * size):
                        for rows in ((0, 1, 2), (0,), (1,), (2,)):
                            with self.subTest(side=side, angle=angle,
                                              pitch=pitch, size=size,
                                              rise=rise, rows=rows):
                                part = self.connector(side, pitch=pitch)
                                page = self.page(part, texts=[
                                    self.label(names[row], angle,
                                               part[3][row], rise=rise,
                                               size=size)
                                    for row in rows
                                ])
                                self.assert_at(self.labels(page), {
                                    names[row]: part[3][row] for row in rows
                                })

    def test_label_of_a_row_without_a_pin_takes_no_other(self):
        # The rows above and below have bare pins, its own has none.
        for side in self.READABLE:
            out = self.SIDES[side][0]
            for pitch in (2.54, 1.27):
                for size in (2.28, 1.14):
                    for rise in (0.0, 0.22 * size):
                        for start in (0.0, 5.08):
                            with self.subTest(side=side, pitch=pitch,
                                              size=size, rise=rise,
                                              start=start):
                                part = self.connector(side, pitch=pitch)
                                own = part[3][1]
                                lines = [line for line in part[0]
                                         if (line["x2"], line["y2"]) != own]
                                self.assertEqual(len(lines), len(part[0]) - 1)
                                page = self.page((lines, *part[1:]), texts=[
                                    self.label(
                                        "TX", self.OUTWARDS[side],
                                        (own[0] - start * out[0],
                                         own[1] - start * out[1]),
                                        rise=rise, size=size,
                                    ),
                                ])
                                semantic = decode_altium_page(page)
                                self.assertEqual(
                                    [len(c["pins"])
                                     for c in semantic["components"]], [2],
                                )
                                self.assertEqual(semantic["global_labels"],
                                                 [])

    def test_label_is_anchored_where_the_pdf_text_starts(self):
        # Texts of a drawn PDF, whose boxes have room for descenders below
        # the baseline they are inserted at, as on 2.54 and 1.27 mm rows.
        mm = 72 / 25.4
        doc = fitz.open()
        for angle, (read, up) in self.FRAMES.items():
            page = doc.new_page()
            page.insert_text((80 * mm, 90 * mm), "TRIM", fontname="tiro",
                             fontsize=2.28 * mm, rotate=angle)
            (text,) = pdf_dump.extract_texts(page, raw=False)
            text["color"] = "#800000"
            self.assertEqual(text["angle"], angle)
            for pitch in (2.54, 1.27):
                with self.subTest(angle=angle, pitch=pitch):
                    pins = [{"pins": [
                        {"hot": {"x": 80.0 + up[0] * row * pitch,
                                 "y": 90.0 + up[1] * row * pitch},
                         "other": {"x": 80.0 + up[0] * row * pitch
                                   + 5.0 * read[0],
                                   "y": 90.0 + up[1] * row * pitch
                                   + 5.0 * read[1]}}
                        for row in (-1, 0, 1)
                    ]}]
                    found = pdf2kicad.decode_net_labels_altium(
                        altium_page(texts=[dict(text)]), [], set(), pins
                    )
                    self.assertEqual([label["point"] for label in found],
                                     [(80.0, 90.0)])

    def test_how_near_a_label_must_be_to_the_end_of_the_pin(self):
        # Of a label 2.28 mm high, the pin's end may be a quarter of that,
        # 0.57 mm, above the side of its box.  The pin is square to the label.
        for angle, (read, up) in self.FRAMES.items():
            other = ((105.0, 80.0) if angle in (90, 270) else (100.0, 85.0))
            pins = [{"pins": [{"hot": {"x": 100.0, "y": 80.0},
                               "other": {"x": other[0], "y": other[1]}}]}]
            for along, rise, near in (
                (0.25, 0.3, True), (-0.25, 0.3, True),
                (0.35, 0.3, False), (-0.35, 0.3, False),
                (0.0, -0.25, True), (0.0, -0.35, False),
                (0.0, 0.8, True), (0.0, 0.95, False),
            ):
                with self.subTest(angle=angle, along=along, rise=rise):
                    text = self.label(
                        "TRIM", angle,
                        (100.0 + along * read[0], 80.0 + along * read[1]),
                        rise=rise,
                    )
                    consumed = set()
                    found = pdf2kicad.decode_net_labels_altium(
                        altium_page(texts=[text]), [], consumed, pins
                    )
                    self.assertEqual(
                        [label["point"] for label in found],
                        [(100.0, 80.0)] if near else [],
                    )
                    self.assertEqual(len(consumed), len(found))

    def test_how_near_a_label_must_be_along_the_pin(self):
        # A pin from its end at 100 to the body at 105 mm, and labels on it
        # that start away from its end.
        pins = [{"pins": [{"hot": {"x": 100.0, "y": 80.0},
                           "other": {"x": 105.0, "y": 80.0}}]}]
        for angle, start, length, rise, on_pin in (
            # Towards the body: up to it and not into it.
            (0, 101.0, 3.5, 0.3, True), (0, 101.0, 4.25, 0.3, True),
            (0, 101.0, 4.4, 0.3, False), (0, 103.0, 8.0, 0.3, False),
            # Outwards: from the body on, however long it is.
            (180, 105.25, 3.5, 0.3, True), (180, 105.35, 3.5, 0.3, False),
            (180, 103.0, 9.0, 0.3, True),
            # Beside the pin.
            (0, 101.0, 3.5, -0.25, True), (0, 101.0, 3.5, -0.35, False),
            (0, 101.0, 3.5, 0.8, True), (0, 101.0, 3.5, 0.95, False),
            # It starts off the pin and runs over its end.
            (0, 99.0, 5.0, 0.3, False),
        ):
            with self.subTest(angle=angle, start=start, length=length,
                              rise=rise):
                text = self.label("TRIM", angle, (start, 80.0),
                                  length=length, rise=rise)
                found = pdf2kicad.decode_net_labels_altium(
                    altium_page(texts=[text]), [], set(), pins
                )
                self.assertEqual([label["point"] for label in found],
                                 [(100.0, 80.0)] if on_pin else [])

    def test_labels_on_the_pins_of_a_two_pin_part_and_an_ic(self):
        resistor = (
            [altium_line("#0000ff", *ends) for ends in (
                (125.0, 49.0, 132.6, 49.0), (132.6, 49.0, 132.6, 51.0),
                (132.6, 51.0, 125.0, 51.0), (125.0, 51.0, 125.0, 49.0),
            )] + [
                altium_line("#000000", 125.0, 50.0, 120.0, 50.0),
                altium_line("#000000", 132.6, 50.0, 137.6, 50.0),
            ], [],
            [altium_text("R31", 126.0, 46.4, 130.0, 48.7, "#000080"),
             altium_text("22R", 126.0, 51.3, 130.0, 53.6, "#000080")],
        )
        left = self.connector("left", pins=2, reference="U5")
        texts = [
            self.label("PWM_A", 0, (120.0, 50.0)),
            self.label("CLK_OUT", 0, (137.6, 50.0)),
            self.label("FAULT", 0, left[3][1]),
        ]
        page = self.page(resistor, left, texts=texts)
        for rcl in (False, True):
            with self.subTest(rcl=rcl):
                self.assertEqual(self.named_nets(copy.deepcopy(page), rcl), {
                    frozenset({"PWM_A"}): {("R31", 0)},
                    frozenset({"CLK_OUT"}): {("R31", 1)},
                    frozenset({"FAULT"}): {("U5", 1)},
                })
                text, sheet = self.sheet(copy.deepcopy(page), rcl)
                self.assertEqual(
                    {s["reference"]: s["value"] for s in sheet.symbols},
                    {"R31": "22R", "U5": "U"},
                )
                # None of them is printed a second time.
                for name in ("PWM_A", "CLK_OUT", "FAULT"):
                    self.assertEqual(text.count(f'"{name}"'), 1)

    def test_label_follows_a_pin_drawn_out_to_fit_its_number(self):
        # Pins of 2.54 mm with three-digit numbers are drawn 5.08 mm long.
        for side, angle in (("left", 0), ("right", 0), ("up", 90),
                            ("down", 270), ("up", 0)):
            with self.subTest(side=side, angle=angle):
                part = self.connector(side, pins=2, length=2.54)
                for index, number in enumerate(("101", "102")):
                    x, y = part[3][index]
                    out, step = self.SIDES[side]
                    x = x - out[0] * 1.9 - step[0] * 0.9
                    y = y - out[1] * 1.9 - step[1] * 0.9
                    part[2].append(altium_text(
                        number, x - 0.6, y - 0.6, x + 0.6, y + 0.6,
                        "#000000", size=1.1,
                    ))
                page = self.page(part, texts=[
                    self.label("FAULT", angle, part[3][1]),
                ])
                _text, sheet = self.sheet(copy.deepcopy(page))
                (symbol,) = sheet.symbols
                self.assertEqual(sorted(symbol["pins"]), ["101", "102"])
                (label,) = sheet.labels
                self.assertEqual(label[2], symbol["pins"]["102"])
                self.assertEqual(self.named_nets(page), {
                    frozenset({"FAULT"}): {("J7", 1)},
                })

    def test_label_points_away_from_a_pin_drawn_out_to_fit_its_number(self):
        # Printed from the end of the pin over it, and from the body.
        for side, outwards in self.OUTWARDS.items():
            out, step = self.SIDES[side]
            for angle, start, length in (((outwards + 180) % 360, 0.0, 5.0),
                                         (outwards, -2.54, 2.4)):
                with self.subTest(side=side, start=start):
                    part = self.connector(side, pins=2, length=2.54)
                    for (x, y), number in zip(part[3], ("101", "102")):
                        x = x - out[0] * 1.9 - step[0] * 0.9
                        y = y - out[1] * 1.9 - step[1] * 0.9
                        part[2].append(altium_text(
                            number, x - 0.6, y - 0.6, x + 0.6, y + 0.6,
                            "#000000", size=1.1,
                        ))
                    x, y = part[3][1]
                    page = self.page(part, texts=[self.label(
                        "FAULT", angle,
                        (x + start * out[0], y + start * out[1]),
                        length=length,
                    )])
                    text, sheet = self.sheet(page)
                    (symbol,) = sheet.symbols
                    (label,) = sheet.labels
                    self.assertEqual(label[2], symbol["pins"]["102"])
                    self.assertEqual(
                        re.findall(r'\(global_label "FAULT"\n.*\n'
                                   r"\t\t\(at \S+ \S+ (\d+)\)\n"
                                   r".*\(justify (\w+)\)", text),
                        [(str(outwards), "right" if outwards in (180, 270)
                          else "left")],
                    )

    def test_label_where_two_pins_meet_end_to_end(self):
        for length in (5.08, 2.54):
            with self.subTest(length=length):
                part = self.connector("right", pins=2, length=length)
                other = self.connector("left", pins=2, length=length,
                                       reference="J8")
                self.assertEqual(part[3], other[3])
                page = self.page(part, other, texts=[
                    self.label("LINK", 0, part[3][0]),
                ])
                self.assertEqual(self.named_nets(page), {
                    frozenset({"LINK"}): {("J7", 0), ("J8", 0)},
                })

    def test_two_labels_on_one_pin(self):
        # Both name the net, as on a wire.
        part = self.connector("up")
        page = self.page(part, texts=[
            self.label("RX", 0, part[3][0]),
            self.label("SENSE", 90, part[3][0]),
        ])
        self.assertEqual(self.named_nets(page), {
            frozenset({"RX", "SENSE"}): {("J7", 0)},
        })

    def test_label_printed_twice_on_a_pin_is_one(self):
        part = self.connector("right")
        x, y = part[3][0]
        texts = [self.label("RX", 0, (x, y)),
                 self.label("RX", 0, (x, y), rise=0.4),
                 self.label("RX", 0, (x - 5.08, y))]
        page = self.page(part, texts=texts)
        semantic = decode_altium_page(page)
        self.assertEqual(len(semantic["global_labels"]), 1)
        for text in texts:
            self.assertIn(pdf2kicad._text_key(text),
                          semantic["consumed_texts"])

    def test_pin_with_a_no_erc_marker_keeps_it_and_gets_its_label(self):
        part = self.connector("right")
        x, y = part[3][0]
        page = self.page(part, texts=[self.label("RX", 0, (x, y))], lines=[
            altium_line("#ff0000", x - 1.0, y - 1.0, x + 1.0, y + 1.0, 0.042),
            altium_line("#ff0000", x - 1.0, y + 1.0, x + 1.0, y - 1.0, 0.042),
        ])
        semantic = decode_altium_page(page)
        (label,) = semantic["global_labels"]
        self.assertEqual(semantic["no_connects"], [label["point"]])

    def test_pin_with_a_power_port_gets_its_label(self):
        # The port's name is not taken as a label of the pin, the label not
        # as the port's name.
        part = self.connector("right")
        x, y = part[3][0]
        port_texts = [altium_text("V_BACKUP", x - 5.0, y - 6.1, x + 5.0,
                                  y - 3.1, "#800000")]
        port = [altium_line("#800000", x, y, x, y - 2.54),
                altium_line("#800000", x - 1.27, y - 2.54, x + 1.27,
                            y - 2.54)]
        page = self.page(part, lines=port, texts=port_texts + [
            self.label("AUX_IN", 0, (x, y)),
        ])
        semantic = decode_altium_page(copy.deepcopy(page))
        self.assertEqual([p["name"] for p in semantic["power_ports"]],
                         ["V_BACKUP"])
        self.assertEqual(self.named_nets(page), {
            frozenset({"V_BACKUP", "AUX_IN"}): {("J7", 0)},
        })

    def test_label_along_a_pin_that_something_else_is_at_stays_text(self):
        # Altium does not join it to the pin, and the pin has a net, or none,
        # without it.
        part = self.connector("right")
        x, y = part[3][1]
        out = self.label("TX", 0, (x - 5.08, y), length=4.0)
        ground = [altium_line("#800000", x, y, x + 2.54, y),
                  altium_line("#800000", x + 2.54, y - 1.27, x + 2.54,
                              y + 1.27)]
        marker = [altium_line("#ff0000", x - 1.0, y - 1.0, x + 1.0, y + 1.0,
                              0.042),
                  altium_line("#ff0000", x - 1.0, y + 1.0, x + 1.0, y - 1.0,
                              0.042)]
        outline = [(x, y - 1.27), (x + 15.0, y - 1.27), (x + 17.5, y),
                   (x + 15.0, y + 1.27), (x, y + 1.27), (x, y - 1.27)]
        port = [altium_line("#800000", *start, *end, width=0.042,
                            fill="#ffff80")
                for start, end in zip(outline, outline[1:])]
        for name, lines, texts, others in (
            ("power port", ground,
             [altium_text("GND", x + 2.9, y - 1.5, x + 8.0, y + 1.5,
                          "#800000")], []),
            ("no-ERC marker", marker, [], []),
            ("port", port,
             [altium_text("SIG_OUT", x + 1.27, y - 1.14, x + 11.27, y + 1.14,
                          "#800000")], ["SIG_OUT"]),
        ):
            with self.subTest(name):
                semantic = decode_altium_page(self.page(
                    part, lines=lines, texts=texts + [dict(out)],
                ))
                self.assertEqual(
                    len(semantic["power_ports"] + semantic["no_connects"])
                    + len(others), 1,
                )
                self.assertEqual(
                    [label["name"] for label in semantic["global_labels"]],
                    others,
                )
                self.assertNotIn(pdf2kicad._text_key(out),
                                 semantic["consumed_texts"])

    def test_label_on_a_bare_pin_beside_a_wired_row(self):
        # The wire of the row above ends at the label's corner; 1.27 mm below,
        # the wire of the next row is within reach of its baseline.
        for pitch in (2.54, 1.27):
            for side, dx in (("left", -1), ("right", 1)):
                for wired, bare in ((0, 1), (1, 0)):
                    for rise in self.RISES:
                        for start in (0.0, 5.08):
                            if start and side == "left":
                                continue
                            with self.subTest(pitch=pitch, side=side,
                                              wired=wired, rise=rise,
                                              start=start):
                                part = self.connector(side, pins=2,
                                                      pitch=pitch)
                                x, y = part[3][wired]
                                page = self.page(
                                    part, texts=[self.label(
                                        "TX", 0, (part[3][bare][0] - start,
                                                  part[3][bare][1]),
                                        rise=rise,
                                    )],
                                    lines=[altium_line(
                                        "#000080", x, y, x + 20.0 * dx, y,
                                    )],
                                )
                                self.assert_at(self.labels(page),
                                               {"TX": part[3][bare]})

    def test_label_on_an_upright_bare_pin_beside_a_wired_one(self):
        for angle, side in ((90, "up"), (270, "down")):
            for wired, bare in ((0, 1), (1, 0)):
                for start in (0.0, 5.08):
                    with self.subTest(side=side, wired=wired, start=start):
                        part = self.connector(side, pins=2)
                        dy = self.SIDES[side][0][1]
                        x, y = part[3][wired]
                        at = part[3][bare]
                        page = self.page(part, texts=[self.label(
                            "TX", angle, (at[0], at[1] - start * dy),
                            length=5.0, rise=0.0,
                        )], lines=[
                            altium_line("#000080", x, y, x, y + 20.0 * dy),
                        ])
                        self.assert_at(self.labels(page), {"TX": at})

    def test_label_at_a_bare_pin_crossed_by_a_wire_further_on(self):
        # It reads outwards over a wire that passes the pin's end 2.5 mm off.
        part = self.connector("right")
        x, y = part[3][1]
        page = self.page(part, texts=[self.label("TX", 0, (x, y))], lines=[
            altium_line("#000080", x + 2.5, y - 20.0, x + 2.5, y + 20.0),
        ])
        self.assert_at(self.labels(page), {"TX": (x, y)})

    def test_label_on_a_wire_stays_on_it(self):
        part = self.connector("right")
        x, y = part[3][1]
        for name, wire_line, text, point in (
            # The wire ends at the pin.
            ("at the pin", (x, y, x + 20.0, y),
             self.label("TX", 0, (x, y)), (x, y)),
            # It does, but the label is further along it.
            ("along the wire", (x, y, x + 20.0, y),
             self.label("TX", 0, (x + 5.0, y)), (x + 5.0, y)),
            # The wire passes the end of the bare pin, and the label on it is
            # within reach of both.
            ("past the pin", (x - 2.0, y - 0.5, x + 20.0, y - 0.5),
             self.label("TX", 0, (x, y - 0.5), rise=0.25), (x, y - 0.5)),
            ("past the pin, above the box",
             (x - 2.0, y - 0.5, x + 20.0, y - 0.5),
             self.label("TX", 0, (x, y - 0.5), rise=0.5), (x, y - 0.5)),
            # The label starts on a bare pin and on a wire across it.
            ("across the pin", (x - 3.0, y - 20.0, x - 3.0, y + 20.0),
             self.label("TX", 0, (x - 3.0, y), length=10.0, rise=0.2),
             (x - 3.0, y)),
            # The label starts on a bare pin and is on the wire further on.
            ("off the pin", (x + 2.0, y, x + 20.0, y),
             self.label("TX", 0, (x - 5.08, y), length=10.0, rise=0.2),
             None),
            ("across the label", (x + 0.92, y - 20.0, x + 0.92, y + 20.0),
             self.label("TX", 0, (x - 5.08, y), length=12.0, rise=0.2),
             None),
        ):
            with self.subTest(name):
                page = self.page(part, texts=[text],
                                 lines=[altium_line("#000080", *wire_line)])
                found = self.labels(page)
                if point is None:
                    self.assertEqual(list(found), ["TX"])
                    self.assertGreaterEqual(found["TX"][0], x + 0.8)
                else:
                    self.assert_at(found, {"TX": point}, 0.25)
                    self.assertLessEqual(pdf2kicad._point_to_segment(
                        found["TX"], wire_line[:2], wire_line[2:],
                    )[0], 0.06)

    def test_nearest_of_several_pins_within_reach(self):
        # Closer together than on any sheet at full size, beside and above each
        # other; and an end on the middle of another pin, which Altium does not
        # join.
        beside = [((100.0, 80.0), (100.0, 85.0)),
                  ((100.4, 80.0), (100.4, 85.0))]
        above = [((100.0, 80.0), (105.0, 80.0)),
                 ((100.0, 80.1), (105.0, 80.1))]
        across = [((95.0, 80.0), (105.0, 80.0)),
                  ((100.0, 80.0), (100.0, 85.0))]
        for pins, angle, start, rise, expected in (
            (beside, 0, (100.15, 80.0), 0.3, (100.0, 80.0)),
            (beside, 0, (100.25, 80.0), 0.3, (100.4, 80.0)),
            (above, 0, (100.0, 79.85), 0.0, (100.0, 80.0)),
            (above, 180, (100.0, 80.25), 0.0, (100.0, 80.1)),
            (above, 180, (103.0, 80.25), 0.0, (100.0, 80.1)),
            (above, 180, (103.0, 79.5), 0.0, (100.0, 80.0)),
            (across, 180, (100.0, 80.0), 0.3, (100.0, 80.0)),
            (across, 180, (103.0, 80.0), 0.3, (95.0, 80.0)),
        ):
            for order in (1, -1):
                with self.subTest(start=start, order=order):
                    found = pdf2kicad.decode_net_labels_altium(
                        altium_page(texts=[
                            self.label("TX", angle, start, rise=rise),
                        ]), [], set(), [{"pins": [
                            {"hot": {"x": hot[0], "y": hot[1]},
                             "other": {"x": other[0], "y": other[1]}}
                            for hot, other in pins[::order]
                        ]}],
                    )
                    self.assertEqual([label["point"] for label in found],
                                     [expected])

    def test_pin_is_bare_if_no_wire_comes_near_its_end(self):
        pins = [{"pins": [{"hot": {"x": 100.0, "y": 80.0},
                           "other": {"x": 105.0, "y": 80.0}}]}]
        for gap, count in ((0.25, 0), (0.35, 1)):
            with self.subTest(gap=gap):
                found = pdf2kicad.decode_net_labels_altium(
                    altium_page(texts=[
                        self.label("TX", 180, (105.0, 80.0), length=3.0),
                    ]), [wire(80.0, 80.0, 100.0 - gap, 80.0)], set(), pins
                )
                self.assertEqual(len(found), count)

    def test_label_along_a_wired_pin_is_none_of_the_pin(self):
        part = self.connector("up")
        x, y = part[3][1]
        page = self.page(part, texts=[
            self.label("TX", 90, (x, y + 5.08), length=3.4),
        ], lines=[altium_line("#000080", x, y, x, y - 20.0)])
        self.assertEqual(self.labels(page), {})

    def test_texts_near_a_bare_pin_that_are_no_labels_of_it(self):
        # How far past the end of the pin a text starts and how far above it,
        # and how it is turned from reading outwards.
        texts = {
            "past the end": (1.0, 0.0, 0, {}),
            "centred on the end": (-5.0, 0.0, 0,
                                   {"length": 10.0, "rise": 1.5}),
            "up to the end": (-12.0, 0.0, 0, {"length": 12.0}),
            "centred beside the end": (0.1, 0.0, 0, {"rise": 1.5}),
            "hanging from the end": (0.0, 0.0, 0, {"rise": 3.0}),
            "above the pin": (-5.08, 1.0, 0, {"rise": 0.0}),
            "into the body": (-2.0, 0.0, 180, {}),
            "inside the body": (-6.35, 0.0, 180, {"length": 3.0}),
            "across the pin": (-2.5, 0.0, 90, {}),
            "slanted": (0.0, 0.0, 45, {}),
            "two words": (0.0, 0.0, 0, {"name": "SEE NOTE"}),
            "pin name": (0.0, 0.0, 0, {"color": "#000000"}),
            "value": (0.0, 0.0, 0, {"name": "10K", "color": "#000080"}),
            "designator": (0.0, 0.0, 0, {"name": "R77", "color": "#000080"}),
        }
        for side in self.READABLE:
            part = self.connector(side, pins=1)
            read, up = self.FRAMES[self.OUTWARDS[side]]
            for name, (past, above, turn, given) in texts.items():
                with self.subTest(name, side=side):
                    at = tuple(part[3][0][axis] + past * read[axis]
                               + above * up[axis] for axis in (0, 1))
                    angle = (self.OUTWARDS[side] + turn) % 360
                    text = self.label(**{
                        "name": "NOTE", "at": at,
                        "angle": angle // 90 * 90, **given,
                    })
                    text["angle"] = angle
                    semantic = decode_altium_page(
                        self.page(part, texts=[text])
                    )
                    self.assertEqual(
                        [len(c["pins"]) for c in semantic["components"]
                         if c["reference"] == "J7"], [1],
                    )
                    self.assertEqual(semantic["global_labels"], [])
                    if text["color"] == "#800000":
                        self.assertNotIn(pdf2kicad._text_key(text),
                                         semantic["consumed_texts"])

    def test_name_of_a_port_on_a_bare_pin_is_no_second_label(self):
        # The name starts 1.27 mm inside the port, also if the port is not
        # recognized as one.
        part = self.connector("right")
        x, y = part[3][1]
        points = [(x, y - 1.27), (x + 15.0, y - 1.27), (x + 17.5, y),
                  (x + 15.0, y + 1.27), (x, y + 1.27), (x, y - 1.27)]
        name = altium_text("SIG_OUT", x + 1.27, y - 1.14, x + 11.27, y + 1.14,
                           "#800000")
        for fill, count in (("#ffff80", 1), (None, 0)):
            with self.subTest(fill=fill):
                page = self.page(part, texts=[dict(name)], lines=[
                    altium_line("#800000", *start, *end, width=0.042,
                                fill=fill)
                    for start, end in zip(points, points[1:])
                ])
                self.assertEqual(
                    len(decode_altium_page(page)["global_labels"]), count
                )


class AltiumPowerPortTests(unittest.TestCase):
    def test_ground_bar_glyph(self):
        # A 2.54 mm stem down from a wire end to a 2.54 mm bar, the name
        # under the bar.
        wires = [wire(60.0, 80.0, 70.0, 80.0)]
        page = altium_page(
            lines=[
                altium_line("#800000", 68.73, 82.54, 71.27, 82.54),
                altium_line("#800000", 70.0, 80.0, 70.0, 82.54),
            ],
            texts=[
                altium_text("GND", 68.0, 83.0, 72.0, 85.28, "#800000"),
            ],
        )
        consumed_texts, consumed_lines, consumed_curves = set(), set(), set()
        ports = pdf2kicad.decode_power_ports_altium(
            page, wires, [], consumed_texts, consumed_lines, consumed_curves
        )
        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0]["name"], "GND")
        self.assertEqual(ports[0]["glyph"], "ground")
        self.assertEqual(ports[0]["point"], (70.0, 80.0))
        self.assertEqual(ports[0]["angle"], 0)
        self.assertEqual(consumed_lines, {0, 1})

    def test_supply_circle_glyph_with_digit_name(self):
        # A stem up from a wire end to a small circle, the name above it.
        wires = [wire(70.0, 60.0, 70.0, 50.0)]
        page = altium_page(
            lines=[
                altium_line("#800000", 70.0, 50.0, 70.0, 48.73),
            ],
            curves=circle_curves(70.0, 48.22, 0.51, "#800000", None, 0.254),
            texts=[
                altium_text("2.5V", 68.0, 45.2, 72.2, 47.48, "#800000"),
            ],
        )
        ports = pdf2kicad.decode_power_ports_altium(
            page, wires, [], set(), set(), set()
        )
        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0]["name"], "2.5V")
        self.assertEqual(ports[0]["glyph"], "supply")

    def test_ganged_ground_bars_each_get_a_port(self):
        # TE0725LP U2 A0-A2: three GND bars stacked end to end form one
        # stroke cluster; each stem ends on its own pin.  The leftover name
        # must not become a GND label on the WP wire below.
        wp_wire = wire(192.85, 41.35, 215.75, 41.35)
        rows = (33.75, 36.3, 38.85)
        lines = []
        texts = []
        for row, (top, bottom) in zip(rows, ((32.5, 35.0), (35.0, 37.55),
                                             (37.55, 40.1))):
            lines.append(altium_line("#800000", 213.2, top, 213.2, bottom))
            lines.append(altium_line("#800000", 215.75, row, 213.2, row))
            texts.append(altium_text("GND", 207.776, top - 0.008, 212.677,
                                     bottom - 0.012, "#800000"))
        page = altium_page(lines=lines, texts=texts)
        components = [{"pins": [{"hot": {"x": 215.75, "y": row}}
                                for row in (*rows, 41.35)]}]
        consumed_texts = set()
        ports = pdf2kicad.decode_power_ports_altium(
            page, [wp_wire], components, consumed_texts, set(), set()
        )
        self.assertEqual(
            [(port["name"], port["point"], port["angle"]) for port in ports],
            [("GND", (215.75, row), 270) for row in rows],
        )
        self.assertEqual(
            pdf2kicad.decode_net_labels_altium(page, [wp_wire],
                                               consumed_texts),
            [],
        )

    def test_port_name_is_not_a_net_label_on_its_own_wire(self):
        # WeAct STM32G474 P1: a VCC bar and a GND earth share one stroke
        # cluster; the PB12 net label directly below overlaps it but sits on
        # its own wire, so it is not a port name.
        wires = [wire(98.1, 68.6, 101.85, 68.6),
                 wire(98.1, 70.45, 101.85, 70.45),
                 wire(97.2, 72.3, 101.85, 72.3),
                 wire(97.2, 74.2, 101.85, 74.2)]
        page = altium_page(
            lines=[
                altium_line("#800000", 96.25, 67.65, 96.25, 69.55),
                altium_line("#800000", 98.1, 68.6, 96.25, 68.6),
                altium_line("#800000", 96.25, 68.6, 96.25, 72.3),
                altium_line("#800000", 95.7, 69.15, 95.7, 71.75),
                altium_line("#800000", 95.15, 69.7, 95.15, 71.2),
                altium_line("#800000", 94.6, 70.3, 94.6, 70.65),
                altium_line("#800000", 98.1, 70.45, 96.25, 70.45),
            ],
            texts=[
                altium_text("VCC", 92.475, 67.859, 95.896, 69.553,
                            "#800000"),
                altium_text("GND", 90.444, 69.719, 94.043, 71.413,
                            "#800000"),
                altium_text("PB12", 97.128, 70.65, 100.86, 72.343,
                            "#800000"),
                altium_text("PB14", 97.128, 72.51, 100.86, 74.203,
                            "#800000"),
            ],
        )
        consumed_texts = set()
        ports = pdf2kicad.decode_power_ports_altium(
            page, wires, [], consumed_texts, set(), set()
        )
        self.assertEqual(
            [(port["name"], port["point"]) for port in ports],
            [("VCC", (98.1, 68.6)), ("GND", (98.1, 70.45))],
        )
        labels = pdf2kicad.decode_net_labels_altium(page, wires,
                                                    consumed_texts)
        self.assertEqual(
            [(label["name"], label["point"][1]) for label in labels],
            [("PB12", 72.3), ("PB14", 74.2)],
        )

    def test_clustered_ports_share_out_names_nearest_first(self):
        # WeAct STM32G474 long, USB-C J1: a GND earth above a VBUS bar.  The
        # VBUS name is nearer the earth than the GND name is, but nearer
        # still to its own bar.
        wires = [wire(99.05, 147.7, 95.35, 147.7),
                 wire(99.05, 149.55, 97.2, 149.55)]
        page = altium_page(
            lines=[
                altium_line("#800000", 93.45, 145.8, 97.2, 145.8),
                altium_line("#800000", 94.0, 145.25, 96.65, 145.25),
                altium_line("#800000", 94.6, 144.7, 96.05, 144.7),
                altium_line("#800000", 95.15, 144.15, 95.5, 144.15),
                altium_line("#800000", 95.35, 147.7, 95.35, 145.8),
                altium_line("#800000", 95.35, 148.6, 95.35, 150.45),
                altium_line("#800000", 97.2, 149.55, 95.35, 149.55),
            ],
            texts=[
                altium_text("GND", 93.49, 142.263, 97.089, 143.957,
                            "#800000"),
                altium_text("VBUS", 90.529, 148.773, 94.949, 150.467,
                            "#800000"),
            ],
        )
        ports = pdf2kicad.decode_power_ports_altium(
            page, wires, [], set(), set(), set()
        )
        self.assertEqual(
            [(port["name"], port["point"]) for port in ports],
            [("GND", (95.35, 147.7)), ("VBUS", (97.2, 149.55))],
        )

    def test_label_well_below_a_nameless_port_stays_a_label(self):
        # A GND bar whose name is hidden, and a net label on a wire 1 mm
        # below it, centred on the stem: too far from the bar to be the
        # port's name, so it stays a label on its own wire.
        sense = wire(40.0, 50.9, 80.0, 50.9)
        page = altium_page(
            lines=[
                altium_line("#800000", 60.0, 45.0, 60.0, 47.55),
                altium_line("#800000", 58.73, 47.55, 61.27, 47.55),
            ],
            texts=[
                altium_text("SENSE", 56.3, 48.6, 63.7, 50.9, "#800000"),
            ],
        )
        components = [{"pins": [{"hot": {"x": 60.0, "y": 45.0}}]}]
        consumed_texts = set()
        ports = pdf2kicad.decode_power_ports_altium(
            page, [sense], components, consumed_texts, set(), set()
        )
        self.assertEqual(ports, [])
        self.assertEqual(
            [(label["name"], label["point"][1]) for label in
             pdf2kicad.decode_net_labels_altium(page, [sense],
                                                consumed_texts)],
            [("SENSE", 50.9)],
        )

    def test_port_name_over_a_passing_wire_stays_with_its_port(self):
        # A capacitor's GND bar sits just above an unrelated wire, and the
        # GND name printed under the bar ends on that wire.  It is still the
        # port's name, not a GND label shorting the wire (Pdf2KiCad-apu).
        passing = wire(30.0, 50.1, 100.0, 50.1)
        page = altium_page(
            lines=[
                altium_line("#800000", 60.0, 45.0, 60.0, 47.55),
                altium_line("#800000", 58.73, 47.55, 61.27, 47.55),
            ],
            texts=[
                altium_text("GND", 57.55, 47.83, 62.45, 50.11, "#800000"),
            ],
        )
        components = [{"pins": [{"hot": {"x": 60.0, "y": 45.0}}]}]
        consumed_texts = set()
        ports = pdf2kicad.decode_power_ports_altium(
            page, [passing], components, consumed_texts, set(), set()
        )
        self.assertEqual(
            [(port["name"], port["point"]) for port in ports],
            [("GND", (60.0, 45.0))],
        )
        self.assertEqual(
            pdf2kicad.decode_net_labels_altium(page, [passing],
                                               consumed_texts),
            [],
        )


class AltiumPortNamePlacementTests(unittest.TestCase):
    """Power ports beside each other's names and beside net labels.

    The fixtures are given at full size and decoded at full size and smaller.
    """

    SCALES = (1.0, 0.78)
    AWAY = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}

    def bar(self, x, y, direction, along, half):
        """A stroke across the stem of a port at ``x, y``."""
        dx, dy = self.AWAY[direction]
        x, y = x + along * dx, y + along * dy
        return altium_line("#800000", x - half * dy, y - half * dx,
                           x + half * dy, y + half * dx)

    def port(self, x, y, direction, bars=((2.54, 1.27),)):
        """A 2.54 mm stem, and a stroke across it per distance and half
        length in ``bars``."""
        dx, dy = self.AWAY[direction]
        return [
            *(self.bar(x, y, direction, *bar) for bar in bars),
            altium_line("#800000", x, y, x + 2.54 * dx, y + 2.54 * dy),
        ]

    GROUND_BARS = ((2.54, 2.54), (3.302, 1.78), (4.064, 1.02), (4.826, 0.25))

    def name(self, text, x, y, direction, width, height, start):
        """A name centred on the stem of a port at ``x, y``, its near side
        ``start`` away from that point."""
        dx, dy = self.AWAY[direction]
        along = start + (width if dx else height) / 2
        x, y = x + along * dx, y + along * dy
        return (text, x - width / 2, y - height / 2,
                x + width / 2, y + height / 2)

    def decode(self, scale, lines, names, wires=(), pins=()):
        """The names of the ports by hotpoint, and the labels with the points
        they are put on."""
        page = altium_page(
            lines=[
                altium_line(line["color"],
                            *(round(line[key] * scale, 3)
                              for key in ("x1", "y1", "x2", "y2")))
                for line in lines
            ],
            texts=[
                altium_text(text, *(round(value * scale, 3) for value in box),
                            "#800000", size=2.28 * scale)
                for text, *box in names
            ],
        )
        wires = [wire(*(value * scale for value in ends)) for ends in wires]
        components = [{"pins": [
            {"hot": {"x": x * scale, "y": y * scale}} for x, y in pins
        ]}]
        consumed_texts = set()
        ports = pdf2kicad.decode_power_ports_altium(
            page, wires, components, consumed_texts, set(), set()
        )
        labels = pdf2kicad.decode_net_labels_altium(page, wires,
                                                    consumed_texts)
        return (
            {tuple(round(value / scale, 2) for value in port["point"]):
             port["name"] for port in ports},
            {label["name"]:
             tuple(round(value / scale, 2) for value in label["point"])
             for label in labels},
        )

    def test_ports_on_neighbouring_rows(self):
        # The wire on the next row is within label reach of the near name's
        # edge, and one name is printed a little closer to the bars than the
        # other.  On the row under the ports, a label on the bare pin overlaps
        # the lower stem.
        for side in ("left", "right"):
            for wire_row, near, far in ((60.0, 62.54, 65.08),
                                        (67.62, 65.08, 62.54)):
                for gaps in ((2.89, 3.02), (3.02, 2.89)):
                    for scale in self.SCALES:
                        for height in (2.6, 3.0):
                            with self.subTest(
                                    side=side, wire_row=wire_row, gaps=gaps,
                                    scale=scale, height=height):
                                self.check_neighbouring_rows(
                                    side, wire_row, near, far, gaps, height,
                                    scale,
                                )

    def check_neighbouring_rows(self, side, wire_row, near, far, gaps, height,
                                scale):
        x, dx = 120.0, self.AWAY[side][0]
        label = x + 20.0 * dx
        names = [
            self.name("2V8", x, far, side, 4.2, height, gaps[0]),
            self.name("VSS", x, near, side, 5.0, height, gaps[1]),
            ("VPUMP", label - 4.0, wire_row - 2.4, label + 4.0,
             wire_row + 0.1),
        ]
        if wire_row < near:
            label = x - 2.5 * dx
            names.append(("TRIM", label - 2.6, 67.97 - height, label + 2.6,
                          67.97))
        ports, labels = self.decode(
            scale,
            self.port(x, near, side) + self.port(x, far, side),
            names,
            wires=[(x, wire_row, x + 30.0 * dx, wire_row)],
            pins=[(x, near), (x, far)],
        )
        self.assertEqual(ports, {(x, near): "VSS", (x, far): "2V8"})
        self.assertEqual(labels, {"VPUMP": (
            round(120.0 + 20.0 * dx - 4.0, 2), wire_row,
        )})

    def test_upright_ports_side_by_side(self):
        # The wide name reaches past the end of the other port's bar, though
        # its font prints it off centre, and a wire passes within label reach
        # of the names' far edges, another one of the wide name's side.
        for direction, (dx, dy) in self.AWAY.items():
            if dx:
                continue
            for wide, narrow in ((60.0, 65.08), (65.08, 60.0)):
                for scale in self.SCALES:
                    with self.subTest(direction=direction, wide=wide,
                                      scale=scale):
                        beyond = 100.0 + 6.0 * dy
                        centre, beside = (
                            (59.2, 54.0) if wide < narrow else (65.88, 71.08)
                        )
                        ports, labels = self.decode(
                            scale,
                            self.port(60.0, 100.0, direction)
                            + self.port(65.08, 100.0, direction),
                            [self.name("VSS_PUMP", centre, 100.0, direction,
                                       9.4, 2.6, 2.54),
                             self.name("2V8", narrow, 100.0, direction,
                                       4.2, 2.6, 2.6)],
                            wires=[(40.0, beyond, 80.0, beyond),
                                   (beside, 90.0, beside, 110.0)],
                            pins=[(60.0, 100.0), (65.08, 100.0)],
                        )
                        self.assertEqual(ports, {
                            (wide, 100.0): "VSS_PUMP",
                            (narrow, 100.0): "2V8",
                        })
                        self.assertEqual(labels, {})

    def test_overlapping_names_of_upright_ports(self):
        # Each name is wide enough to be in the place of the other one, too.
        for direction, (dx, dy) in self.AWAY.items():
            if dx:
                continue
            for names in (("VSS_PUMP_LEFT", "VDD_PUMP_LEFT"),
                          ("VDD_PUMP_LEFT", "VSS_PUMP_LEFT")):
                for scale in self.SCALES:
                    for step in (1, -1):
                        with self.subTest(direction=direction, names=names,
                                          scale=scale, step=step):
                            ports, labels = self.decode(
                                scale,
                                self.port(60.0, 100.0, direction)
                                + self.port(62.54, 100.0, direction),
                                [self.name(name, x, 100.0, direction, 14.0,
                                           2.5, start)
                                 for name, x, start in zip(
                                     names, (60.0, 62.54), (2.7, 2.6))
                                 ][::step],
                                pins=[(60.0, 100.0), (62.54, 100.0)],
                            )
                            self.assertEqual(ports, {
                                (60.0, 100.0): names[0],
                                (62.54, 100.0): names[1],
                            })
                            self.assertEqual(labels, {})

    def test_names_between_two_ports_that_face_each_other(self):
        for scale in self.SCALES:
            with self.subTest(scale=scale):
                ports, labels = self.decode(
                    scale,
                    self.port(60.0, 100.0, "up")
                    + self.port(60.0, 89.6, "down"),
                    [self.name("VSS", 60.0, 100.0, "up", 5.0, 2.6, 2.54),
                     self.name("2V8", 60.0, 89.6, "down", 4.2, 2.6, 2.6)],
                    pins=[(60.0, 100.0), (60.0, 89.6)],
                )
                self.assertEqual(
                    ports, {(60.0, 100.0): "VSS", (60.0, 89.6): "2V8"},
                )
                self.assertEqual(labels, {})

    def test_name_box_over_the_bar_of_an_upright_port(self):
        # The font's tall box reaches 0.5 mm over the bar, and the corner of
        # its baseline touches a wire passing the port.
        for direction, (dx, dy) in self.AWAY.items():
            if dx:
                continue
            for beside in (55.9, 64.1):
                for scale in self.SCALES:
                    with self.subTest(direction=direction, beside=beside,
                                      scale=scale):
                        ports, labels = self.decode(
                            scale,
                            self.port(60.0, 100.0, direction),
                            [self.name("VPUMP_IN", 60.0, 100.0, direction,
                                       8.0, 3.0, 2.04)],
                            wires=[(beside, 90.0, beside, 110.0)],
                            pins=[(60.0, 100.0)],
                        )
                        self.assertEqual(ports, {(60.0, 100.0): "VPUMP_IN"})
                        self.assertEqual(labels, {})

    def test_name_past_a_ground_of_separate_bars(self):
        # Only the first bar touches the stem.  The name's baseline lies on
        # a wire that passes it.
        for direction, (dx, dy) in self.AWAY.items():
            for scale in self.SCALES:
                with self.subTest(direction=direction, scale=scale):
                    start = 5.59 if dx else 5.2
                    name = self.name("VSS", 60.0, 100.0, direction, 5.0, 2.5,
                                     start)
                    if dx:
                        passing = (60.0 + 5.7 * dx, name[4],
                                   60.0 + 30.0 * dx, name[4])
                    else:
                        passing = (name[3], 80.0, name[3], 120.0)
                    ports, labels = self.decode(
                        scale,
                        self.port(60.0, 100.0, direction, self.GROUND_BARS),
                        [name],
                        wires=[passing],
                        pins=[(60.0, 100.0)],
                    )
                    self.assertEqual(ports, {(60.0, 100.0): "VSS"})
                    self.assertEqual(labels, {})

    def test_ground_of_separate_bars_beside_a_bar_port(self):
        # The first bar of the ground ends on the stem of the port one row
        # on, at its far end or, if a wire leads to that port, at its near
        # end; their names are on their own rows.
        for side, (dx, dy) in self.AWAY.items():
            if dy:
                continue
            for ground, rail in ((60.0, 62.54), (62.54, 60.0)):
                for x in (120.0, 120.0 + 2.54 * dx):
                    for step in (1, -1):
                        for scale in self.SCALES:
                            with self.subTest(side=side, ground=ground, x=x,
                                              step=step, scale=scale):
                                ports, labels = self.decode(
                                    scale,
                                    (self.port(120.0, ground, side,
                                               self.GROUND_BARS)
                                     + self.port(x, rail, side))[::step],
                                    [self.name("VSS", 120.0, ground, side,
                                               5.0, 2.5, 5.59),
                                     self.name("2V8", x, rail, side, 4.2,
                                               2.5, 3.04)],
                                    wires=[(120.0, rail, x, rail)],
                                    pins=[(120.0, 60.0), (120.0, 62.54)],
                                )
                                self.assertEqual(ports, {
                                    (120.0, ground): "VSS", (x, rail): "2V8",
                                })
                                self.assertEqual(labels, {})

    def test_port_on_a_pin_next_to_one_on_a_wire(self):
        # The bars touch; one stem ends on a wire, the other on a bare pin.
        for side, (dx, dy) in self.AWAY.items():
            if dy:
                continue
            for wired, bare in ((62.54, 65.08), (65.08, 62.54)):
                for scale in self.SCALES:
                    with self.subTest(side=side, wired=wired, scale=scale):
                        x, above = 120.0, 2 * bare - wired
                        ports, labels = self.decode(
                            scale,
                            self.port(x, wired, side)
                            + self.port(x, bare, side),
                            [self.name("2V8", x, wired, side, 4.2, 2.6, 2.99),
                             self.name("VSS", x, bare, side, 5.0, 2.6, 3.02)],
                            wires=[(x - 10.0 * dx, wired, x, wired),
                                   (x, above, x + 30.0 * dx, above)],
                            pins=[(x - 10.0 * dx, wired), (x, bare)],
                        )
                        self.assertEqual(
                            ports, {(x, wired): "2V8", (x, bare): "VSS"},
                        )
                        self.assertEqual(labels, {})

    def test_label_beside_a_nameless_port_stays_a_label(self):
        # The port points left at (60, 100), and down at (60, 97.46): its bar
        # is at x 57.46, or at y 100.
        cases = {
            "on its wire, a row above":
                ((48.0, 95.0, 57.0, 97.5), (30.0, 97.46, 60.0, 97.46)),
            "on its wire, a row below":
                ((48.0, 100.08, 57.0, 102.58), (30.0, 102.54, 60.0, 102.54)),
            "under its wire, a row above":
                ((48.0, 97.5, 57.0, 100.0), (30.0, 97.46, 60.0, 97.46)),
            "at the end of its wire, a row below":
                ((48.2, 101.29, 57.2, 103.79), (30.0, 102.54, 48.0, 102.54)),
            "at the end of its wire, on the row":
                ((48.2, 98.75, 55.4, 101.25), (30.0, 100.0, 48.0, 100.0)),
            "at the far end of the port's wire":
                ((62.2, 98.75, 69.4, 101.25), (60.0, 100.0, 62.0, 100.0)),
        }
        upright = {
            "on its wire, 1 mm below":
                ((55.5, 101.05, 64.5, 103.55), (40.0, 103.5, 80.0, 103.5)),
            "under its wire, 1 mm below":
                ((55.5, 101.05, 64.5, 103.55), (40.0, 101.0, 80.0, 101.0)),
            "at the end of its wire":
                ((55.5, 101.05, 64.5, 103.55), (40.0, 102.3, 55.4, 102.3)),
            "on the wire beside it":
                ((62.0, 98.0, 71.0, 100.5), (61.5, 100.5, 80.0, 100.5)),
        }
        for scale in self.SCALES:
            for direction, hot, group in (("left", (60.0, 100.0), cases),
                                          ("down", (60.0, 97.46), upright)):
                for case, (box, ends) in group.items():
                    with self.subTest(direction=direction, case=case,
                                      scale=scale):
                        ports, labels = self.decode(
                            scale, self.port(*hot, direction),
                            [("V_SENSE", *box)], wires=[ends], pins=[hot],
                        )
                        self.assertEqual(ports, {})
                        self.assertEqual(
                            {name: point[1] for name, point
                             in labels.items()},
                            {"V_SENSE": ends[1]},
                        )

    def test_label_on_the_next_pin_is_not_the_name_of_a_nameless_port(self):
        # Printed on a bare pin, over the end of the port's stem.
        for scale in self.SCALES:
            with self.subTest(scale=scale):
                ports, labels = self.decode(
                    scale, self.port(60.0, 100.0, "left"),
                    [("TRIM", 59.9, 99.8, 65.1, 102.8)],
                    pins=[(60.0, 100.0), (60.0, 102.54)],
                )
                self.assertEqual((ports, labels), ({}, {}))

    def test_stroke_along_a_wire_is_not_the_stem_of_a_port(self):
        # A differential pair marker in the ports' colour, 0.5 mm above the
        # wire: on a small print that is within reach of the wire.
        for scale in (*self.SCALES, 0.6):
            with self.subTest(scale=scale):
                ports, labels = self.decode(
                    scale,
                    [altium_line("#800000", *ends) for ends in (
                        (63.5, 99.0, 62.5, 99.0), (62.5, 99.0, 62.0, 99.5),
                        (62.0, 99.5, 61.0, 99.5), (61.0, 99.5, 60.5, 99.0),
                        (60.5, 99.0, 59.5, 99.0),
                    )],
                    [("V_SENSE", 50.0, 98.1, 59.0, 100.0)],
                    wires=[(40.0, 100.0, 80.0, 100.0)],
                )
                self.assertEqual(ports, {})
                self.assertEqual(labels, {"V_SENSE": (50.0, 100.0)})

    def test_label_on_the_wire_of_a_named_port_stays_a_label(self):
        # Also one with the name of the port.
        for label in ("V_SENSE", "VSS"):
            for direction, (dx, dy) in self.AWAY.items():
                for scale in self.SCALES:
                    with self.subTest(label=label, direction=direction,
                                      scale=scale):
                        # The wire runs up to the port from the left, or
                        # turns off above or below it.
                        x, y = 80.0, 100.0
                        row = y if dx else y - 2.54 * dy
                        start = x - 30.0 * dx if dx else 50.0
                        wires = [(start, row, x, row), (x, row, x, y)]
                        middle = x - 8.0 * dx if dx else 72.0
                        ports, labels = self.decode(
                            scale,
                            self.port(x, y, direction),
                            [(label, middle - 4.0, row - 2.45, middle + 4.0,
                              row + 0.05),
                             self.name("VSS", x, y, direction, 5.0, 2.5,
                                       3.04 if dx else 2.6)],
                            wires=wires[:1] if dx else wires,
                        )
                        self.assertEqual(ports, {(x, y): "VSS"})
                        self.assertEqual(
                            labels, {label: (middle - 4.0, row)},
                        )

    def test_ports_and_labels_of_a_connector(self):
        # The header's pins from the top: a label on a wire, two ports, and a
        # label on the bare pin.
        for scale in self.SCALES:
            with self.subTest(scale=scale):
                lines, rectangles, texts = altium_header(
                    "P4", "Header 5", x0=80.0, y0=100.0, pins=5,
                )
                x, rows = 90.2, [101.27 + 2.54 * row for row in range(5)]
                lines += [
                    altium_line("#000080", x, rows[0], 120.0, rows[0]),
                    *self.port(x, rows[1], "right"),
                    *self.port(x, rows[2], "right"),
                ]
                texts += [
                    altium_text(text, *box, "#800000")
                    for text, *box in (
                        ("VPUMP", 105.0, rows[0] - 2.4, 113.0, rows[0] + 0.1),
                        self.name("2V8", x, rows[2], "right", 4.2, 3.0, 2.89),
                        self.name("VSS", x, rows[1], "right", 5.0, 3.0, 3.02),
                        ("TRIM", 85.1, rows[3] - 2.65, 90.3, rows[3] + 0.35),
                    )
                ]
                for item in lines + rectangles + texts:
                    for key in ("x", "y", "x0", "y0", "x1", "y1", "x2", "y2",
                                "size"):
                        if key in item:
                            item[key] = round(item[key] * scale, 3)
                semantic = decode_altium_page(altium_page(
                    lines=lines, rectangles=rectangles, texts=texts,
                ))
                (header,) = semantic["components"]
                hots = {pin["number"]: (pin["hot"]["x"], pin["hot"]["y"])
                        for pin in header["pins"]}
                self.assertEqual(
                    {port["point"]: port["name"]
                     for port in semantic["power_ports"]},
                    {hots["2"]: "VSS", hots["3"]: "2V8"},
                )
                self.assertEqual(
                    [(label["name"], label["point"][1])
                     for label in semantic["global_labels"]],
                    [("VPUMP", hots["1"][1]), ("TRIM", hots["4"][1])],
                )


class AltiumPortOnUnrecoveredPinTests(unittest.TestCase):
    """Power ports on a pin of a part that is not recovered."""

    ACCENT = "#800000"
    AWAY = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}
    GLYPHS = {
        "bar": ("ground", {"down": 0, "right": 90, "up": 180, "left": 270}),
        "earth": ("ground", {"down": 0, "right": 90, "up": 180, "left": 270}),
        "circle": ("supply", {"up": 0, "left": 90, "down": 180,
                              "right": 270}),
    }

    def hole(self, side, color="#000000"):
        """A mounting hole with a pin on ``side`` and no designator.

        Returns the pin's stroke, the hole's circles and the pin's end.
        """
        (x, y), (dx, dy) = (120.0, 90.0), self.AWAY[side]
        pin = altium_line("#000000", x + 6.0 * dx, y + 6.0 * dy,
                          x + 11.0 * dx, y + 11.0 * dy)
        circles = (circle_curves(x, y, 6.0, color, None, 0.254)
                   + circle_curves(x, y, 2.0, color, None, 0.042))
        return pin, circles, (x + 11.0 * dx, y + 11.0 * dy)

    def resistor(self, x, y):
        """A resistor without its designator, its first pin on a wire.

        Returns the strokes, the wire's last, and the end of the other pin.
        """
        corners = [(x, y - 0.75), (x + 7.5, y - 0.75), (x + 7.5, y + 0.75),
                   (x, y + 0.75), (x, y - 0.75)]
        return [
            *(altium_line("#0000ff", *start, *end)
              for start, end in zip(corners, corners[1:])),
            altium_line("#000000", x, y, x - 5.0, y),
            altium_line("#000000", x + 7.5, y, x + 12.5, y),
            altium_line("#000080", x - 5.0, y, x - 25.0, y),
        ], (x + 12.5, y)

    def port(self, hot, direction, name="VSS", glyph="bar", color=ACCENT):
        """The strokes, the curves and the name of a port at ``hot``."""
        (x, y), (dx, dy) = hot, self.AWAY[direction]
        strokes = [altium_line(color, x, y, x + 2.5 * dx, y + 2.5 * dy)]
        curves = []
        if glyph == "circle":
            end = 3.5
            curves = circle_curves(x + 3.0 * dx, y + 3.0 * dy, 0.5, color,
                                   None, 0.254)
        else:
            halves = {"bar": (1.25,), "earth": (2.5, 1.75, 1.0, 0.25)}[glyph]
            for step, half in enumerate(halves):
                end = 2.5 + 0.75 * step
                bar_x, bar_y = x + end * dx, y + end * dy
                strokes.append(altium_line(
                    color, bar_x - half * dy, bar_y - half * dx,
                    bar_x + half * dy, bar_y + half * dx,
                ))
        along = end + (3.0 if dx else 1.35)
        x, y = x + along * dx, y + along * dy
        return strokes, curves, altium_text(name, x - 2.5, y - 1.25, x + 2.5,
                                            y + 1.25, color)

    def ports(self, semantic):
        return {
            tuple(round(value, 2) for value in port["point"]):
            (port["name"], port["glyph"], port["angle"])
            for port in semantic["power_ports"]
        }

    def assert_no_port(self, page):
        """No port, and the strokes and the name stay graphics."""
        semantic = decode_altium_page(page)
        self.assertEqual(semantic["components"], [])
        self.assertEqual(self.ports(semantic), {})
        self.assertEqual(semantic["semantic_lines"], set())
        self.assertEqual(semantic["consumed_texts"], set())

    def test_port_on_the_pin_of_a_mounting_hole(self):
        # There is nothing else electrical on the sheet.
        for side, (dx, dy) in self.AWAY.items():
            for direction, away in self.AWAY.items():
                if away == (-dx, -dy):
                    continue
                for glyph, (kind, angles) in self.GLYPHS.items():
                    with self.subTest(side=side, direction=direction,
                                      glyph=glyph):
                        pin, circles, hot = self.hole(side)
                        strokes, curves, text = self.port(hot, direction,
                                                          glyph=glyph)
                        semantic = decode_altium_page(altium_page(
                            lines=[pin, *strokes], curves=circles + curves,
                            texts=[text],
                        ))
                        self.assertEqual(semantic["components"], [])
                        self.assertEqual(
                            self.ports(semantic),
                            {hot: ("VSS", kind, angles[direction])},
                        )
                        # The hole and its pin stay graphics.
                        self.assertIn(1, semantic["semantic_lines"])
                        self.assertNotIn(0, semantic["semantic_lines"])
                        self.assertEqual(
                            semantic["semantic_curves"],
                            set(range(8, 8 + len(curves))),
                        )
                        self.assertEqual(len(semantic["consumed_texts"]), 1)

    def test_symbol_of_any_name_points_away_from_the_pin_or_wire(self):
        for glyph, (kind, _angles) in self.GLYPHS.items():
            for direction, (dx, dy) in self.AWAY.items():
                pin, circles, hot = self.hole(direction)
                net = altium_line("#000080", hot[0] - 10.0 * dx,
                                  hot[1] - 10.0 * dy, *hot)
                for (stroke, hole), name in itertools.product(
                        ((pin, circles), (net, [])),
                        PowerSymbolTests.PORT_NAMES):
                    with self.subTest(glyph=glyph, direction=direction,
                                      wired=not hole, name=name):
                        strokes, curves, text = self.port(hot, direction,
                                                          name, glyph)
                        semantic = decode_altium_page(altium_page(
                            lines=[stroke, *strokes], curves=hole + curves,
                            texts=[text],
                        ))
                        (port,) = semantic["power_ports"]
                        self.assertEqual(
                            (port["name"], port["glyph"], port["point"]),
                            (name, kind, hot),
                        )
                        self.assertEqual(drawn_power_ways([port]),
                                         [direction])

    def test_port_beside_a_power_ground_points_away_from_its_wire(self):
        # The widest bar of the power ground reaches to the port's stem.
        hot = (120.0, 90.0)
        for direction, (dx, dy) in self.AWAY.items():
            for glyph, side in itertools.product(self.GLYPHS, (2.5, -2.5)):
                with self.subTest(direction=direction, glyph=glyph,
                                  side=side):
                    ground = (hot[0] + side * abs(dy), hot[1] + side * abs(dx))
                    strokes, curves, text = self.port(hot, direction, "2V8",
                                                      glyph)
                    others, _curves, other_text = self.port(ground, direction,
                                                            glyph="earth")
                    semantic = decode_altium_page(altium_page(
                        lines=strokes + others + [
                            altium_line("#000080", x, y, x - 10.0 * dx,
                                        y - 10.0 * dy)
                            for x, y in (hot, ground)
                        ],
                        curves=curves, texts=[text, other_text],
                    ))
                    ports = semantic["power_ports"]
                    self.assertEqual(
                        {port["point"]: (port["name"], way)
                         for port, way in zip(ports, drawn_power_ways(ports))},
                        {hot: ("2V8", direction), ground: ("VSS", direction)},
                    )

    def test_part_of_any_color_has_the_pin(self):
        for color in (self.ACCENT, "#0000ff", "#008000"):
            with self.subTest(color=color):
                pin, circles, hot = self.hole("right", color)
                strokes, _curves, text = self.port(hot, "right")
                semantic = decode_altium_page(altium_page(
                    lines=[pin, *strokes], curves=circles, texts=[text],
                ))
                self.assertEqual(semantic["components"], [])
                self.assertEqual(self.ports(semantic),
                                 {hot: ("VSS", "ground", 90)})
        with self.subTest("a filled rectangle"):
            pin, _circles, hot = self.hole("right")
            strokes, _curves, text = self.port(hot, "right")
            semantic = decode_altium_page(altium_page(
                lines=[pin, *strokes], texts=[text],
                rectangles=[{"x0": 110.0, "y0": 85.0, "x1": 126.0,
                             "y1": 95.0, "color": "#808080",
                             "fill": "#c0c0c0", "width": 0.254}],
            ))
            self.assertEqual(semantic["components"], [])
            self.assertEqual(self.ports(semantic),
                             {hot: ("VSS", "ground", 90)})

    def test_port_on_the_other_pin_of_a_wired_resistor(self):
        for glyph, (kind, angles) in self.GLYPHS.items():
            with self.subTest(glyph=glyph):
                lines, hot = self.resistor(100.0, 90.0)
                strokes, curves, text = self.port(hot, "right", "2V8", glyph)
                semantic = decode_altium_page(altium_page(
                    lines=lines + strokes, curves=curves, texts=[text],
                ))
                self.assertEqual(semantic["components"], [])
                self.assertEqual(len(semantic["wires"]), 1)
                self.assertEqual(
                    self.ports(semantic),
                    {hot: ("2V8", kind, angles["right"])},
                )

    def test_port_edge_to_edge_with_one_on_a_wire(self):
        # The bars touch.
        for row, wire_end in ((87.5, 80.0), (92.5, 100.0)):
            with self.subTest(row=row):
                lines, hot = self.resistor(100.0, 90.0)
                wired = (hot[0], row)
                strokes, _curves, text = self.port(hot, "right", "2V8")
                others, _curves, other_text = self.port(wired, "right")
                semantic = decode_altium_page(altium_page(
                    lines=[*lines, *strokes, *others,
                           altium_line("#000080", *wired, hot[0], wire_end)],
                    texts=[text, other_text],
                ))
                self.assertEqual(self.ports(semantic), {
                    hot: ("2V8", "ground", 90),
                    wired: ("VSS", "ground", 90),
                })
                self.assertEqual(semantic["global_labels"], [])

    def test_port_where_pins_of_two_parts_meet(self):
        left, hot = self.resistor(100.0, 90.0)
        right, _far = self.resistor(hot[0] + 5.0, 90.0)
        for name, curves in (
            ("no dot", []),
            ("a dot", junction_dot_curves(hot[0] + 0.2, hot[1])),
        ):
            with self.subTest(name):
                strokes, _curves, text = self.port(hot, "down")
                semantic = decode_altium_page(altium_page(
                    lines=copy.deepcopy(left[:-1] + right[:-1] + strokes),
                    curves=curves, texts=[text],
                ))
                self.assertEqual(semantic["components"], [])
                self.assertEqual(self.ports(semantic),
                                 {hot: ("VSS", "ground", 0)})

    def test_dimmed_port_stays_a_graphic(self):
        # That of a not-fitted part.
        pin, circles, hot = self.hole("right")
        strokes, _curves, text = self.port(hot, "right", color="#d0a2a2")
        self.assert_no_port(altium_page(lines=[pin, *strokes],
                                        curves=circles, texts=[text]))

    def test_text_beside_a_port_is_not_its_name(self):
        pin, circles, hot = self.hole("right")
        strokes, _curves, text = self.port(hot, "right")
        for key in ("y", "y1"):
            text[key] -= 2.5
        self.assert_no_port(altium_page(lines=[pin, *strokes],
                                        curves=circles, texts=[text]))

    def test_lone_stroke_on_a_pin_is_not_a_port(self):
        pin, circles, hot = self.hole("right")
        strokes, _curves, text = self.port(hot, "right")
        self.assert_no_port(altium_page(lines=[pin, strokes[0]],
                                        curves=circles, texts=[text]))

    def test_sloped_stroke_is_not_the_stem_of_a_port(self):
        pin, circles, (x, y) = self.hole("right")
        self.assert_no_port(altium_page(
            lines=[pin,
                   altium_line(self.ACCENT, x, y, x + 2.5, y + 1.0),
                   altium_line(self.ACCENT, x + 2.5, y, x + 2.5, y + 2.0)],
            curves=circles,
            texts=[altium_text("AUX", x + 3.0, y - 0.25, x + 8.0, y + 2.25,
                               self.ACCENT)],
        ))

    def test_stroke_that_a_part_has_taken_is_not_looked_at(self):
        # A pin, or a lead drawn inside a symbol.
        pin, circles, hot = self.hole("right")
        strokes, _curves, text = self.port(hot, "right")
        page = altium_page(lines=[pin, *strokes], curves=circles,
                           texts=[text])
        pdf_dump.normalize_altium_page(page)
        for taken, count in ((set(), 1), ({0}, 0)):
            with self.subTest(taken=taken):
                ports = pdf2kicad.decode_power_ports_altium(
                    page, [], [], set(), taken, set()
                )
                self.assertEqual(len(ports), count)

    def test_port_is_on_the_outer_end_of_a_pin(self):
        pin, circles, (x, y) = self.hole("right")
        border = altium_line("#000000", x, 40.0, x, 140.0)
        for name, lines, curves, hot, direction in (
            ("past its end", [pin], circles, (x + 0.5, y), "right"),
            ("beside its end", [pin], circles, (x, y + 0.5), "right"),
            ("its inner end", [pin], circles, (x - 5.0, y), "up"),
            ("its middle", [pin], circles, (x - 2.5, y), "down"),
            ("a drawn line", [{**pin, "color": "#008000"}], circles, (x, y),
             "right"),
            ("a line in the accent color", [{**pin, "color": self.ACCENT}],
             circles, (x, y), "right"),
            # Such as a dash, or a stroke over a text.
            ("a stroke by itself", [pin], [], (x, y), "right"),
            # Such as a tick of the sheet border.
            ("a stroke between others", [pin, border], circles, (x, y),
             "right"),
        ):
            with self.subTest(name):
                strokes, _curves, text = self.port(hot, direction)
                self.assert_no_port(altium_page(
                    lines=[*lines, *strokes], curves=curves, texts=[text],
                ))

    def test_body_art_in_the_accent_color_is_not_a_port(self):
        # It is on the inner end of the pin; nothing on the outer end is a
        # part's body.
        pin, _circles, hot = self.hole("right")
        x, y = hot[0] - 5.0, hot[1]
        for name, lines, curves in (
            ("nothing", [], []),
            ("another pin", [altium_line("#000000", *hot, hot[0], y + 5.0)],
             []),
            ("no-connect",
             [altium_line("#ff0000", hot[0] - 1.0, y - 1.0, hot[0] + 1.0,
                          y + 1.0, 0.042),
              altium_line("#ff0000", hot[0] - 1.0, y + 1.0, hot[0] + 1.0,
                          y - 1.0, 0.042)], []),
            ("wire", [altium_line("#000080", *hot, hot[0] + 20.0, y)], []),
            # Dots are drawn a little off the point they are for.
            ("junction dot", [], junction_dot_curves(hot[0] + 0.2, y)),
            ("accent junction dot", [],
             circle_curves(hot[0] + 0.3, y, 0.4, self.ACCENT, self.ACCENT,
                           0.254)),
        ):
            with self.subTest(name):
                self.assert_no_port(altium_page(
                    lines=[
                        pin,
                        altium_line(self.ACCENT, x, y, x - 2.5, y),
                        altium_line(self.ACCENT, x - 2.5, y - 2.5, x - 2.5,
                                    y + 2.5),
                        *lines,
                    ],
                    curves=curves,
                    texts=[altium_text("AUX", x - 8.0, y - 1.25, x - 3.0,
                                       y + 1.25, self.ACCENT)],
                ))

    def test_filled_port_shape_is_not_a_power_port(self):
        # An Altium port; a label stands where a power port has its name.
        pin, circles, (x, y) = self.hole("right")
        corners = [(x, y), (x + 9.0, y), (x + 9.0, y - 2.5), (x, y - 2.5),
                   (x, y)]
        self.assert_no_port(altium_page(
            lines=[pin, *(
                altium_line(self.ACCENT, *start, *end, width=0.042,
                            fill="#ffff80")
                for start, end in zip(corners, corners[1:])
            )],
            curves=circles,
            texts=[altium_text("AUX", x + 9.5, y - 1.25, x + 14.5, y + 1.25,
                               self.ACCENT)],
        ))


class AltiumWorksheetTests(unittest.TestCase):
    def test_title_block_fields(self):
        page = altium_page(texts=[
            altium_text("Title:", 200.0, 180.0, 206.0, 182.28, "#000000",
                        font="Arial"),
            altium_text("ALPHA", 202.0, 183.0, 214.0, 186.17, "#000080",
                        font="Arial", size=3.17),
            altium_text("Page", 230.0, 195.0, 235.0, 197.28, "#000000",
                        font="Arial"),
            altium_text("4", 236.0, 195.0, 237.3, 197.28, "#000080",
                        font="Arial"),
            altium_text("of", 239.0, 195.0, 241.0, 197.28, "#000000",
                        font="Arial"),
            altium_text("12", 242.0, 195.0, 244.6, 197.28, "#000080",
                        font="Arial"),
        ])
        worksheet = pdf_dump.decode_worksheet_altium(page)
        fields = worksheet["fields"]
        self.assertEqual(fields["title"], "ALPHA")
        self.assertEqual(fields["page_name"], "ALPHA")
        self.assertEqual(fields["sheet"], "4")
        self.assertEqual(fields["sheet_count"], "12")


class AltiumDuplicateReferenceTests(unittest.TestCase):
    def test_cross_page_duplicates_are_suffixed(self):
        first = {"components": [{"reference": "C5"}]}
        second = {"components": [{"reference": "C5"},
                                 {"reference": "L1"}]}
        renamed = pdf2kicad.rename_duplicate_references(
            [first, second], {}
        )
        self.assertEqual(second["components"][0]["reference"], "C5_2")
        self.assertEqual(
            second["components"][0]["source_reference"], "C5"
        )
        self.assertEqual(first["components"][0]["reference"], "C5")
        self.assertEqual(second["components"][1]["reference"], "L1")
        self.assertEqual(renamed, {"C5": 2})

    def test_part_with_pins_keeps_designator_over_earlier_pinless_box(self):
        # A block-diagram page draws J7 as a pinless box; the connector
        # itself, with its pins, is drawn on a later page.
        box = {"reference": "J7", "pins": []}
        header = {"reference": "J7", "pins": [
            {"number": "1", "hot": {"x": 40.0, "y": 60.0}},
            {"number": "2", "hot": {"x": 40.0, "y": 62.54}},
        ]}
        renamed = pdf2kicad.rename_duplicate_references(
            [{"components": [box]}, {"components": [header]}], {}
        )
        self.assertEqual(header["reference"], "J7")
        self.assertNotIn("source_reference", header)
        self.assertEqual(box["reference"], "J7_2")
        self.assertEqual(box["source_reference"], "J7")
        self.assertEqual(renamed, {"J7": 2})

    def test_parts_with_pins_are_numbered_in_page_order(self):
        # A pinless box on the first page ranks after both parts with
        # pins, which keep their page order between themselves.
        box = {"reference": "R18", "pins": []}
        pin = {"number": "1", "hot": {"x": 30.0, "y": 50.0}}
        first = {"reference": "R18", "pins": [pin]}
        second = {"reference": "R18", "pins": [pin]}
        renamed = pdf2kicad.rename_duplicate_references(
            [{"components": [box]}, {"components": [first]},
             {"components": [second]}], {}
        )
        self.assertEqual(
            [first["reference"], second["reference"], box["reference"]],
            ["R18", "R18_2", "R18_3"],
        )
        self.assertEqual(renamed, {"R18": 3})

    def test_multi_unit_members_keep_shared_reference(self):
        unit_a = {"reference": "U4", "unit": 1}
        unit_b = {"reference": "U4", "unit": 2}
        semantics = [{"components": [unit_a]}, {"components": [unit_b]}]
        pdf2kicad.rename_duplicate_references(
            semantics, {"U4": [unit_a, unit_b]}
        )
        self.assertEqual(unit_a["reference"], "U4")
        self.assertEqual(unit_b["reference"], "U4")

    def test_pinless_boxes_leave_base_designator_to_multi_unit_part(self):
        # Pinless boxes before and after the units print the bare base
        # designator of the part the units merge into.
        pin = {"number": "1", "hot": {"x": 20.0, "y": 35.0}}
        overview = {"reference": "U9", "pins": []}
        diagram = {"reference": "U9", "pins": []}
        unit_a = {"reference": "U9A", "pins": [pin], "value": "OPAMP"}
        unit_b = {"reference": "U9B", "pins": [pin], "value": "OPAMP"}
        semantics = [{"components": [overview]},
                     {"components": [unit_a, unit_b]},
                     {"components": [diagram]}]
        groups = pdf2kicad.detect_multi_units(semantics)
        renamed = pdf2kicad.rename_duplicate_references(semantics, groups)
        self.assertEqual(groups, {"U9": [unit_a, unit_b]})
        self.assertEqual(
            [(unit["reference"], unit["source_reference"])
             for unit in (unit_a, unit_b)],
            [("U9", "U9A"), ("U9", "U9B")],
        )
        self.assertEqual(
            [(box["reference"], box.get("source_reference"))
             for box in (overview, diagram)],
            [("U9_2", "U9"), ("U9_3", "U9")],
        )
        # The part counts once, however many units it has.
        self.assertEqual(renamed, {"U9": 3})

    def test_multi_unit_part_does_not_count_as_renamed_by_itself(self):
        pin = {"number": "1", "hot": {"x": 20.0, "y": 35.0}}
        unit_a = {"reference": "Q3A", "pins": [pin], "value": "DUAL"}
        unit_b = {"reference": "Q3B", "pins": [pin], "value": "DUAL"}
        other = {"reference": "Q4", "pins": [pin]}
        semantics = [{"components": [unit_a, unit_b, other]}]
        groups = pdf2kicad.detect_multi_units(semantics)
        renamed = pdf2kicad.rename_duplicate_references(semantics, groups)
        self.assertEqual(list(groups), ["Q3"])
        self.assertEqual(other["reference"], "Q4")
        self.assertEqual(renamed, {})

    def test_pinless_box_keeps_base_designator_of_unmerged_units(self):
        # Two channels repeat both unit designators, so the units are not
        # merged and only the box claims the bare one.
        pin = {"number": "1", "hot": {"x": 20.0, "y": 35.0}}
        box = {"reference": "U9", "pins": []}
        channels = [
            [{"reference": reference, "pins": [pin]}
             for reference in ("U9A", "U9B")]
            for _channel in range(2)
        ]
        semantics = [{"components": [box]}] + [
            {"components": units} for units in channels
        ]
        groups = pdf2kicad.detect_multi_units(semantics)
        pdf2kicad.rename_duplicate_references(semantics, groups)
        self.assertEqual(groups, {})
        self.assertEqual(box["reference"], "U9")
        self.assertEqual(
            [[unit["reference"] for unit in units] for units in channels],
            [["U9A", "U9B"], ["U9A_2", "U9B_2"]],
        )

    def test_part_with_pins_beside_lettered_parts_keeps_base_designator(self):
        # The bare designator's pins veto the merge, so the part with pins
        # ranks before the earlier pinless box as it does without units.
        pin = {"number": "1", "hot": {"x": 20.0, "y": 35.0}}
        box = {"reference": "U9", "pins": []}
        parts = [{"reference": reference, "pins": [pin]}
                 for reference in ("U9", "U9A", "U9B")]
        semantics = [{"components": [box]}, {"components": parts}]
        groups = pdf2kicad.detect_multi_units(semantics)
        renamed = pdf2kicad.rename_duplicate_references(semantics, groups)
        self.assertEqual(groups, {})
        self.assertEqual([part["reference"] for part in parts],
                         ["U9", "U9A", "U9B"])
        self.assertEqual(box["reference"], "U9_2")
        self.assertEqual(renamed, {"U9": 2})


class AltiumPageDecodeTests(unittest.TestCase):
    @staticmethod
    def _page():
        # A two-pin part: pin 1 on the left at y 42.5 is wired to a
        # junction with a branch, pin 2 on the right at y 47.5 carries a
        # no-ERC cross, and a net label sits on the pin 1 wire.
        return altium_page(
            lines=altium_fill_quad(60.0, 40.0, 75.0, 50.0) + [
                # pins
                altium_line("#000000", 54.9, 42.5, 60.0, 42.5),
                altium_line("#000000", 75.0, 47.5, 80.1, 47.5),
                # wire and two branches meeting at a junction
                altium_line("#000080", 45.0, 42.5, 54.9, 42.5),
                altium_line("#000080", 45.0, 32.5, 45.0, 42.5),
                altium_line("#000080", 38.0, 42.5, 45.0, 42.5),
                # no-ERC cross on the right pin
                altium_line("#ff0000", 79.08, 46.48, 81.12, 48.52,
                            width=0.042),
                altium_line("#ff0000", 79.08, 48.52, 81.12, 46.48,
                            width=0.042),
            ],
            curves=junction_dot_curves(45.0, 42.5),
            rectangles=[{
                "x0": 60.0, "y0": 40.0, "x1": 75.0, "y1": 50.0,
                "color": "#800000", "fill": None, "width": 0.254,
            }],
            texts=[
                altium_text("U5", 62.0, 36.0, 65.5, 38.28, "#000080"),
                altium_text("BUF", 62.0, 51.0, 67.0, 53.28, "#000080"),
                altium_text("1", 57.0, 40.7, 58.0, 42.0, "#000000",
                            font="Arial", size=1.3),
                altium_text("2", 77.0, 45.7, 78.0, 47.0, "#000000",
                            font="Arial", size=1.3),
                altium_text("SIG_A", 46.0, 40.0, 52.0, 42.28, "#800000"),
            ],
        )

    def test_full_page_decode(self):
        page = self._page()
        pdf_dump.normalize_altium_page(page)
        page["decoded"] = pdf_dump.decode_page(page)
        semantic = pdf2kicad.decode_page(page)

        components = semantic["components"]
        self.assertEqual(len(components), 1)
        component = components[0]
        self.assertEqual(component["reference"], "U5")
        self.assertEqual(component["value"], "BUF")
        self.assertEqual(
            sorted(pin.get("number") for pin in component["pins"]),
            ["1", "2"],
        )

        self.assertEqual(len(semantic["wires"]), 3)
        self.assertEqual(semantic["junctions"], [(45.0, 42.5)])
        self.assertEqual(semantic["no_connects"], [(80.1, 47.5)])
        self.assertEqual(semantic["local_labels"], [])
        self.assertEqual(len(semantic["global_labels"]), 1)
        self.assertEqual(semantic["global_labels"][0]["name"], "SIG_A")

    def test_render_page_emits_global_label(self):
        page = self._page()
        pdf_dump.normalize_altium_page(page)
        page["decoded"] = pdf_dump.decode_page(page)
        semantic = pdf2kicad.decode_page(page)
        rendered = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"altium-test"),
            page,
            semantic,
            pdf2kicad.coordinate_transform("A4"),
            "Altium test page",
            keep_graphics=True,
        )
        self.assertIn('(global_label "SIG_A"', rendered)
        self.assertIn('(property "Reference" "U5"', rendered)


class AltiumPinNumberTests(unittest.TestCase):
    @staticmethod
    def _dual_row_header(rows=4, x0=50.0, y0=40.0):
        # A 2xN header whose library prints each pin number inside the
        # body, on the pin's own row: odd numbers along the left edge, even
        # numbers along the right one.
        x1, y1 = x0 + 7.62, y0 + 2.54 * rows
        lines = body_fill_lines(x0, y0, x1, y1)
        texts = [altium_text("J7", x0, y0 - 2.3, x0 + 2.0, y0, "#000080")]
        for index in range(rows):
            row = y0 + 1.27 + 2.54 * index
            lines += [
                altium_line("#000000", x0 - 2.54, row, x0, row),
                altium_line("#000000", x1, row, x1 + 2.54, row),
            ]
            for number, left in ((2 * index + 1, True), (2 * index + 2, False)):
                width = 0.9 * len(str(number))
                tx0 = x0 + 1.3 if left else x1 - 1.2 - width
                texts.append(altium_text(str(number), tx0, row - 0.8,
                                         tx0 + width, row + 0.8, "#000000",
                                         font="Arial"))
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": "#800000", "fill": None, "width": 0.042}]
        return altium_page(lines=lines, rectangles=rectangles, texts=texts)

    def test_numbers_inside_the_body_stay_on_their_rows(self):
        # Pdf2KiCad-4ic: each left pin took the number of the row above it,
        # and the right column's numbers were never matched.
        semantic = decode_altium_page(self._dual_row_header())
        (header,) = semantic["components"]
        by_side = {}
        for pin in sorted(header["pins"], key=lambda pin: pin["hot"]["y"]):
            by_side.setdefault(pin["side"], []).append(pin.get("number"))
        self.assertEqual(by_side, {"left": ["1", "3", "5", "7"],
                                   "right": ["2", "4", "6", "8"]})

    def test_numbers_inside_the_body_follow_downward_pins(self):
        # A single-row header turned on its side, its pins leaving the
        # bottom edge and numbered right to left, each number printed inside
        # the body above its own pin.
        x0, y0, columns = 80.0, 30.0, 3
        x1, y1 = x0 + 2.54 * columns, y0 + 5.08
        lines = body_fill_lines(x0, y0, x1, y1)
        texts = [altium_text("J8", x0, y0 - 2.3, x0 + 2.0, y0, "#000080")]
        for index in range(columns):
            column = x0 + 1.27 + 2.54 * index
            lines.append(altium_line("#000000", column, y1, column,
                                     y1 + 2.54))
            texts.append(altium_text(str(columns - index), column - 0.45,
                                     y1 - 2.8, column + 0.45, y1 - 1.2,
                                     "#000000", font="Arial"))
        page = altium_page(lines=lines, texts=texts, rectangles=[{
            "x0": x0, "y0": y0, "x1": x1, "y1": y1,
            "color": "#800000", "fill": None, "width": 0.042,
        }])
        (header,) = decode_altium_page(page)["components"]
        self.assertEqual(
            [pin.get("number") for pin in
             sorted(header["pins"], key=lambda pin: pin["hot"]["x"])],
            ["3", "2", "1"],
        )


class AltiumNotFittedPartTests(unittest.TestCase):
    GRAY = "#bfbfbf"

    @classmethod
    def _header(cls, reference="J9", left=("2", "4", "6"),
                right=("1", "3", "5"), x0=60.0, y0=40.0):
        # A not-fitted two-row header as Altium prints it: a gray-filled
        # body, its hairline outline a gray rectangle, and gray stubs,
        # numbers, designator and value.  The even numbers are printed on
        # the left, so numbers given out by position would be wrong.
        rows = [y0 + 2.5 * (index + 1) for index in range(len(left))]
        x1, y1 = x0 + 5.0, y0 + 2.5 * (len(left) + 1)
        corners = [(x0, y0), (x0, y1), (x1, y1), (x1, y0), (x0, y0)]
        lines = [
            altium_line(None, *start, *end, width=0.0, fill=cls.GRAY)
            for start, end in zip(corners, corners[1:])
        ]
        texts = [
            altium_text(reference, x0, y0 - 2.5, x0 + 2.0, y0, cls.GRAY),
            altium_text("HDR-2x3", x0, y1, x0 + 7.0, y1 + 2.5, cls.GRAY),
        ]
        for row, left_number, right_number in zip(rows, left, right):
            lines += [
                altium_line(cls.GRAY, x0, row, x0 - 5.0, row),
                altium_line(cls.GRAY, x1, row, x1 + 5.0, row),
            ]
            texts += [
                altium_text(left_number, x0 - 3.2, row - 2.5, x0 - 2.0, row,
                            cls.GRAY, font="Arial"),
                altium_text(right_number, x1 + 2.0, row - 2.5, x1 + 3.2, row,
                            cls.GRAY, font="Arial"),
            ]
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": cls.GRAY, "fill": None, "width": 0.042}]
        return altium_page(lines=lines, rectangles=rectangles, texts=texts)

    @classmethod
    def _gray_colors(cls, strokes, rectangles=()):
        # The normalized color of each gray stroke.
        lines = [altium_line(cls.GRAY, *stroke) for stroke in strokes]
        page = altium_page(lines=lines, rectangles=[
            {"x0": x0, "y0": y0, "x1": x1, "y1": y1,
             "color": cls.GRAY, "fill": None, "width": 0.042}
            for x0, y0, x1, y1 in rectangles
        ])
        pdf_dump.normalize_altium_page(page)
        return [line["color"] for line in lines]

    def test_not_fitted_header_keeps_its_pins(self):
        # Pdf2KiCad-12r: the gray body rectangle was recolored before the
        # free ends were counted, so every stub hung free at both ends and
        # the header came out without pins.
        page = self._header()
        page["lines"] += [
            altium_line("#000080", 30.0, 42.5, 55.0, 42.5),
            altium_line("#000080", 70.0, 47.5, 90.0, 47.5),
        ]
        semantic = decode_altium_page(page)
        (header,) = semantic["components"]
        self.assertEqual(header["reference"], "J9")
        self.assertEqual(header["value"], "HDR-2x3")
        self.assertTrue(header["dnp"])
        hots = [(pin["hot"]["x"], pin["hot"]["y"]) for pin in header["pins"]]
        self.assertEqual(
            sorted(hots),
            [(x, row) for x in (55.0, 70.0) for row in (42.5, 45.0, 47.5)],
        )
        # Both wires end on a pin, and the stubs leave no stray graphics.
        wire_ends = {
            (wire[end]["x"], wire[end]["y"])
            for wire in semantic["wires"] for end in ("start", "end")
        }
        self.assertEqual(
            wire_ends & set(hots), {(55.0, 42.5), (70.0, 47.5)}
        )
        self.assertLessEqual(set(range(4, 10)), header["line_indexes"])

    def test_not_fitted_header_keeps_its_printed_numbers(self):
        # Pdf2KiCad-12r: the numbers are printed gray too, and only black
        # ones were looked at.
        page = self._header()
        semantic = decode_altium_page(page)
        (header,) = semantic["components"]
        by_side = {}
        for pin in sorted(header["pins"], key=lambda pin: pin["hot"]["y"]):
            by_side.setdefault(pin["side"], []).append(pin.get("number"))
        self.assertEqual(by_side, {"left": ["2", "4", "6"],
                                   "right": ["1", "3", "5"]})
        for text in page["texts"]:
            self.assertIn(
                pdf2kicad._text_key(text), semantic["consumed_texts"],
                text["text"],
            )

    def test_not_fitted_ball_names_are_pin_numbers(self):
        # Ball names shaped like designators (C1, D2).
        semantic = decode_altium_page(self._header(
            reference="U9", left=("C1", "D2", "E3"), right=("A1", "B2", "C3"),
        ))
        (part,) = semantic["components"]
        self.assertEqual(part["reference"], "U9")
        self.assertEqual(
            {(pin["side"], pin["number"]) for pin in part["pins"]},
            {("left", "C1"), ("left", "D2"), ("left", "E3"),
             ("right", "A1"), ("right", "B2"), ("right", "C3")},
        )

    def test_fitted_pin_leaves_a_gray_number_alone(self):
        # A gray number above a black pin belongs to another part.
        lines, rectangles, texts = altium_header("J4", "HDR-1x3", pins=3)
        for text in texts[:3]:
            text["color"] = self.GRAY
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))
        (header,) = semantic["components"]
        self.assertEqual(len(header["pins"]), 3)
        self.assertFalse(
            any(pin.get("number_text") for pin in header["pins"])
        )

    def test_gray_parameters_are_not_pin_numbers(self):
        # Gray designators and values are told from gray pin numbers by
        # their font alone.
        page = altium_page(texts=[
            altium_text("7", 60.0, 20.0, 62.0, 22.28, self.GRAY,
                        font="Arial"),
            altium_text("R12", 70.0, 20.0, 73.5, 22.28, self.GRAY),
            altium_text("220", 80.0, 20.0, 83.5, 22.28, self.GRAY),
            altium_text("4K7", 90.0, 20.0, 93.5, 22.28, self.GRAY,
                        font="Consolas"),
            # Over the title block, where normalization leaves texts alone.
            altium_text("330", 250.0, 190.0, 253.5, 192.28, self.GRAY),
        ])
        pdf_dump.normalize_altium_page(page)
        self.assertEqual(
            [text["text"] for text in pdf_dump._pin_number_candidates(
                page["texts"], "altium")],
            ["7"],
        )
        # Gray means not fitted on Altium sheets only.
        self.assertEqual(
            pdf_dump._pin_number_candidates(page["texts"][:1], None), []
        )

    def test_gray_stub_on_each_edge_of_the_rectangle_is_a_pin(self):
        colors = self._gray_colors(
            [(60.0, 45.0, 57.5, 45.0), (67.5, 45.0, 65.0, 45.0),
             (62.5, 40.0, 62.5, 37.5), (62.5, 52.5, 62.5, 50.0)],
            [(60.0, 40.0, 65.0, 50.0)],
        )
        self.assertEqual(colors, [pdf_dump.PIN_COLOR] * 4)

    def test_other_strokes_of_a_gray_rectangle_body_are_not_pins(self):
        # Only a stroke that leaves the rectangle square is a pin stub.
        # Other rectangles stand against its right edge and 5 mm below it.
        rectangles = [(60.0, 40.0, 65.0, 50.0), (65.0, 40.0, 70.0, 41.5),
                      (60.0, 55.0, 65.0, 60.0)]
        stub = (60.0, 42.5, 55.0, 42.5)
        for name, strokes in (
            ("into the body", [(60.0, 45.0, 62.5, 45.0)]),
            ("into the body, vertical", [(62.5, 50.0, 62.5, 47.0)]),
            ("across the body", [(60.0, 45.0, 65.0, 45.0)]),
            ("along the edge", [(65.0, 42.0, 65.0, 46.0)]),
            ("along the edge and past it", [(65.0, 47.0, 65.0, 53.0)]),
            ("tab", [(65.0, 43.0, 67.5, 43.0), (67.5, 43.0, 67.5, 47.0),
                     (67.5, 47.0, 65.0, 47.0)]),
            ("window", [(65.0, 44.0, 62.5, 44.0), (62.5, 44.0, 62.5, 47.0),
                        (62.5, 47.0, 65.0, 47.0)]),
            ("into the body beside", [(65.0, 40.75, 67.5, 40.75)]),
            ("between two bodies", [(62.5, 50.0, 62.5, 55.0)]),
        ):
            with self.subTest(name):
                colors = self._gray_colors([stub, *strokes], rectangles)
                self.assertEqual(colors[0], pdf_dump.PIN_COLOR)
                self.assertEqual(
                    colors[1:], [pdf_dump.BODY_COLOR] * len(strokes)
                )

    def test_wiper_of_a_gray_potentiometer_is_not_a_pin(self):
        # The shaft of the arrow on the body is held by the arrow's head at
        # one end and by the wiper's pin at the other.
        colors = self._gray_colors(
            [(65.0, 45.0, 67.5, 45.0), (65.0, 45.0, 65.75, 44.5),
             (65.0, 45.0, 65.75, 45.5), (67.5, 45.0, 70.0, 45.0)],
            [(63.5, 42.5, 65.0, 47.5)],
        )
        self.assertEqual(
            colors, [pdf_dump.BODY_COLOR] * 3 + [pdf_dump.PIN_COLOR]
        )

    def test_gray_body_drawn_as_strokes_keeps_its_edges(self):
        # No rectangle: four strokes, short enough to be pins, with a stub
        # on each side.
        colors = self._gray_colors([
            (60.0, 40.0, 65.0, 40.0), (65.0, 40.0, 65.0, 47.5),
            (65.0, 47.5, 60.0, 47.5), (60.0, 47.5, 60.0, 40.0),
            (60.0, 42.5, 57.5, 42.5), (65.0, 45.0, 67.5, 45.0),
        ])
        self.assertEqual(
            colors, [pdf_dump.BODY_COLOR] * 4 + [pdf_dump.PIN_COLOR] * 2
        )

    def test_stub_meeting_another_gray_pin_stays_a_pin(self):
        # A not-fitted resistor's pin meets the header's with no wire
        # between them, in line with it or square to it.
        for name, resistor in (
            ("in line", [(70.0, 45.0, 72.5, 45.0),
                         (72.5, 44.25, 77.5, 44.25),
                         (77.5, 44.25, 77.5, 45.75),
                         (77.5, 45.75, 72.5, 45.75),
                         (72.5, 45.75, 72.5, 44.25)]),
            ("square", [(70.0, 45.0, 70.0, 47.5),
                        (69.25, 47.5, 70.75, 47.5),
                        (70.75, 47.5, 70.75, 52.5),
                        (70.75, 52.5, 69.25, 52.5),
                        (69.25, 52.5, 69.25, 47.5)]),
        ):
            with self.subTest(name):
                colors = self._gray_colors(
                    [(65.0, 45.0, 70.0, 45.0), *resistor],
                    [(60.0, 40.0, 65.0, 50.0)],
                )
                self.assertEqual(colors[0], pdf_dump.PIN_COLOR)
                self.assertEqual(colors[2:], [pdf_dump.BODY_COLOR] * 4)


class AltiumNotFittedPinToPinTests(unittest.TestCase):
    """Not-fitted parts whose pins meet, so that both ends are held."""

    GRAY = "#bfbfbf"
    NODE = (100.0, 80.0)
    BODIES = ("box", "box, its ends in halves", "zigzag", "plates",
              "plates on short leads", "diode", "coil")

    @classmethod
    def _body(cls, kind):
        """``(pin length, strokes, arcs)`` of a body between the node's pin
        and one that ends 10 mm on."""

        def path(*points, closed=False):
            points = points + points[:1] if closed else points
            return [(*start, *end) for start, end in zip(points, points[1:])]

        def both(*strokes):
            return [*strokes, *((10.0 - u1, v1, 10.0 - u2, v2)
                                for u1, v1, u2, v2 in strokes)]

        if kind == "box":
            return 2.5, path((2.5, -0.75), (7.5, -0.75), (7.5, 0.75),
                             (2.5, 0.75), closed=True), []
        if kind == "box, its ends in halves":
            return 2.5, path((2.5, 0.0), (2.5, -1.5), (7.5, -1.5),
                             (7.5, 0.0), (7.5, 1.5), (2.5, 1.5),
                             closed=True), []
        if kind == "zigzag":
            return 2.5, path((2.5, 0.0), (2.9, -1.0), (3.7, 1.0),
                             (4.6, -1.0), (5.4, 1.0), (6.3, -1.0),
                             (7.1, 1.0), (7.5, 0.0)), []
        if kind == "plates":
            return 4.5, both((4.5, -1.75, 4.5, 1.75)), []
        if kind == "plates on short leads":
            return 3.75, both((4.5, -1.75, 4.5, 1.75),
                              (3.75, 0.0, 4.5, 0.0)), []
        if kind == "plates on long leads":
            return 2.5, both((4.5, -1.75, 4.5, 1.75),
                             (2.5, 0.0, 4.5, 0.0)), []
        if kind == "diode":
            return 3.75, [
                *path((3.75, -1.25), (6.25, 0.0), (3.75, 1.25), closed=True),
                (6.25, -1.25, 6.25, 1.25),
            ], []
        assert kind == "coil"
        return 2.5, [], [
            arc_points(3.125 + 1.25 * turn, 0.0, 0.625, 180, 360)
            for turn in range(4)
        ]

    @classmethod
    def _lines(cls, strokes, turned=()):
        # Around the node; the strokes ``turned`` are drawn from their other
        # end.
        x, y = cls.NODE
        return [
            altium_line(cls.GRAY, *(
                (x + x2, y + y2, x + x1, y + y1) if index in turned
                else (x + x1, y + y1, x + x2, y + y2)
            ))
            for index, (x1, y1, x2, y2) in enumerate(strokes)
        ]

    @classmethod
    def _part(cls, kind, way, inwards=False):
        """``(pins, body strokes, body curves)`` of a part on the node,
        whose pin there is drawn away from the body or ``inwards``."""
        length, strokes, arcs = cls._body(kind)

        def place(u, v):
            # ``u`` runs along the part, ``v`` across it.
            return {"left": (-u, -v), "right": (u, v),
                    "up": (v, -u), "down": (-v, u)}[way]

        pins, body = (
            cls._lines([(*place(u1, v1), *place(u2, v2))
                        for u1, v1, u2, v2 in drawn])
            for drawn in (
                [(0.0, 0.0, length, 0.0) if inwards
                 else (length, 0.0, 0.0, 0.0),
                 (10.0 - length, 0.0, 10.0, 0.0)],
                strokes,
            )
        )
        curves = [
            {"color": cls.GRAY, "fill": None, "width": 0.254,
             "points": [[cls.NODE[0] + x, cls.NODE[1] + y]
                        for x, y in (place(u, v) for u, v in arc)]}
            for arc in arcs
        ]
        return pins, body, curves

    def _check(self, parts, others=(), rectangles=(), body_first=False):
        """The pins of all ``parts`` are pins, their other strokes are not."""
        pins = [pin for part in parts for pin in part[0]]
        body = [stroke for part in parts for stroke in part[1]]
        page = altium_page(
            lines=[
                *(
                    line for part in parts for line in (
                        (*part[1], *part[0]) if body_first
                        else (*part[0], *part[1])
                    )
                ),
                *others,
            ],
            curves=[curve for part in parts for curve in part[2]],
            rectangles=list(rectangles),
        )
        pdf_dump.normalize_altium_page(page)
        self.assertEqual([line["color"] for line in pins],
                         [pdf_dump.PIN_COLOR] * len(pins))
        self.assertEqual([line["color"] for line in body],
                         [pdf_dump.BODY_COLOR] * len(body))

    def test_two_resistors_that_meet_keep_two_pins_each(self):
        # Pdf2KiCad-xhf: the two pins that meet were held at both ends and
        # became part of the bodies, which they joined into one part; it
        # took both far pins, and the other part had none.
        box = [(98.5, 85.0), (101.5, 85.0), (101.5, 90.0), (98.5, 90.0),
               (98.5, 85.0)]
        for name, lines, texts in (
            ("nothing", [], []),
            ("wire", [altium_line("#000080", 100.0, 80.0, 100.0, 95.0)], []),
            ("label", [altium_line("#000080", 100.0, 80.0, 100.0, 95.0)],
             [altium_text("FB_TAP", 97.7, 86.0, 100.0, 94.0, "#800000",
                          angle=90.0)]),
            ("port", [altium_line("#800000", 100.0, 80.0, 100.0, 82.5),
                      altium_line("#800000", 98.75, 82.5, 101.25, 82.5)],
             [altium_text("GND", 98.0, 82.7, 102.0, 85.0, "#800000")]),
            ("fitted part", [
                altium_line("#000000", 100.0, 85.0, 100.0, 80.0),
                altium_line("#000000", 100.0, 90.0, 100.0, 95.0),
                *(altium_line("#0000ff", *start, *end)
                  for start, end in zip(box, box[1:])),
             ], [altium_text("R73", 102.5, 85.0, 106.0, 87.3, "#000080"),
                 altium_text("47R", 102.5, 87.5, 106.0, 89.8, "#000080")]),
        ):
            with self.subTest(name):
                left = self._part("box", "left")
                right = self._part("box", "right")
                page = altium_page(
                    lines=[*left[0], *left[1], *right[0], *right[1], *lines],
                    texts=[
                        altium_text(text, x, 76.5, x + 3.5, 78.8, self.GRAY)
                        for text, x in (("R71", 90.5), ("3K9", 94.5),
                                        ("R72", 102.0), ("8K2", 106.0))
                    ] + texts,
                )
                parts = {
                    part["reference"]: part
                    for part in decode_altium_page(page)["components"]
                }
                self.assertEqual(
                    {
                        reference: sorted(
                            (pin["hot"]["x"], pin["hot"]["y"])
                            for pin in part["pins"]
                        )
                        for reference, part in parts.items()
                    },
                    {
                        "R71": [(90.0, 80.0), (100.0, 80.0)],
                        "R72": [(100.0, 80.0), (110.0, 80.0)],
                        **({"R73": [(100.0, 80.0), (100.0, 95.0)]}
                           if name == "fitted part" else {}),
                    },
                )
                for reference, value, indexes in (
                    ("R71", "3K9", range(6)), ("R72", "8K2", range(6, 12)),
                ):
                    part = parts[reference]
                    self.assertEqual((part["value"], part["dnp"]),
                                     (value, True))
                    self.assertEqual(part["line_indexes"], set(indexes))

    def test_parts_meet_in_line_at_a_corner_and_in_a_t(self):
        for ways in (("left", "right"), ("up", "down"), ("left", "down"),
                     ("up", "right"), ("left", "right", "down"),
                     ("up", "down", "left"),
                     ("left", "right", "up", "down")):
            with self.subTest(ways=ways):
                self._check([self._part("box", way) for way in ways])

    def test_bodies_of_every_kind_keep_the_pins_that_meet(self):
        # Whichever way the pins are drawn.
        for first, second in itertools.product(self.BODIES, repeat=2):
            for inwards in itertools.product((False, True), repeat=2):
                for body_first in (False, True):
                    with self.subTest(first=first, second=second,
                                      inwards=inwards,
                                      body_first=body_first):
                        self._check(
                            [self._part(first, "up", inwards[0]),
                             self._part(second, "down", inwards[1])],
                            body_first=body_first,
                        )

    @classmethod
    def _moved(cls, part, dx, dy=0.0):
        for line in (*part[0], *part[1]):
            for key, moved in (("x1", dx), ("x2", dx), ("y1", dy),
                               ("y2", dy)):
                line[key] += moved
        return part

    def test_resistors_in_a_row_keep_all_their_pins(self):
        # Whichever of them is printed first, and whichever way their pins
        # are drawn.
        for starts in itertools.permutations((0.0, 10.0, 20.0)):
            for inwards in (False, True):
                with self.subTest(starts=starts, inwards=inwards):
                    self._check([
                        self._moved(self._part("box", "right", inwards),
                                    start)
                        for start in starts
                    ])

    def test_resistors_in_a_ring_keep_all_their_pins(self):
        self._check([
            self._part("box", "right"),
            self._part("box", "down"),
            self._moved(self._part("box", "down"), 10.0),
            self._moved(self._part("box", "right"), 0.0, 10.0),
        ])

    def test_pin_that_meets_a_header_pin_is_a_pin_too(self):
        # The header's body is a rectangle.
        outline = {"x0": 90.0, "y0": 75.0, "x1": 95.0, "y1": 85.0,
                   "color": self.GRAY, "fill": None, "width": 0.042}
        for way in ("right", "down"):
            with self.subTest(way):
                pin = altium_line(self.GRAY, 95.0, 80.0, 100.0, 80.0)
                self._check([([pin], [], []), self._part("box", way)],
                            rectangles=[dict(outline)])

    def test_pins_across_the_outline_of_their_body_meet(self):
        # A bead drawn as a cylinder: a rectangle between two ellipses, in
        # the middle of which the pins start.
        outline = {"x0": 102.5, "y0": 78.75, "x1": 107.5, "y1": 81.25,
                   "color": self.GRAY, "fill": None, "width": 0.042}
        pins = self._lines([(2.5, 0.0, 0.0, 0.0), (7.5, 0.0, 10.0, 0.0)])
        curves = [
            {"color": self.GRAY, "fill": None, "width": 0.042,
             "points": [[x, 80.0 + 1.25 * step / 8 * side]
                        for step, x in enumerate(
                            middle + away * math.sqrt(1 - (step / 8) ** 2)
                            for step in range(9))]}
            for middle in (102.5, 107.5)
            for away in (-0.75, 0.75) for side in (-1, 1)
        ]
        self._check([(pins, [], curves), self._part("box", "left")],
                    rectangles=[outline])

    def test_part_with_a_single_pin_meets_another(self):
        # A ring, a plate and a rectangle.
        ring = {"color": self.GRAY, "fill": None, "width": 0.254,
                "points": arc_points(103.75, 80.0, 1.25, 180, 540, 24)}
        outline = {"x0": 102.5, "y0": 79.0, "x1": 104.5, "y1": 81.0,
                   "color": self.GRAY, "fill": None, "width": 0.042}
        for name, strokes, curves, rectangles in (
            ("ring", [], [ring], []),
            ("plate", [(2.5, -1.0, 2.5, 1.0)], [], []),
            ("rectangle", [], [], [outline]),
        ):
            for turned in ((), (0,)):
                with self.subTest(name, turned=turned):
                    self._check(
                        [(self._lines([(2.5, 0.0, 0.0, 0.0)], turned),
                          self._lines(strokes), copy.deepcopy(curves)),
                         self._part("box", "left")],
                        rectangles=copy.deepcopy(rectangles),
                    )

    def test_pin_that_meets_only_a_fitted_pin_is_a_pin(self):
        fitted = altium_line("#000000", 102.5, 80.0, 100.0, 80.0)
        self._check([self._part("box", "left"), ([fitted], [], [])])

    def test_pins_meet_in_the_grays_of_re_encoded_pages(self):
        for gray in ("#bebebe", "#c0c0c0"):
            with self.subTest(gray):
                parts = [self._part("box", "left"),
                         self._part("plates", "right")]
                for line in (line for part in parts
                             for line in (*part[0], *part[1])):
                    line["color"] = gray
                self._check(parts)

    def test_short_pins_meet_on_a_wire(self):
        # On a sheet left as printed, 1.27 mm pins at 0.72 of their size.
        def resistor(side):
            pins = [altium_line(self.GRAY, 100.0 + side * u1, 80.0,
                                100.0 + side * u2, 80.0, 0.183)
                    for u1, u2 in ((0.914, 0.0), (3.657, 4.571))]
            corners = [(100.0 + side * u, 80.0 + v) for u, v in (
                (0.914, -0.6), (3.657, -0.6), (3.657, 0.6), (0.914, 0.6),
                (0.914, -0.6),
            )]
            return pins, [altium_line(self.GRAY, *start, *end, 0.183)
                          for start, end in zip(corners, corners[1:])], []

        self._check(
            [resistor(-1), resistor(1)],
            [altium_line("#000080", 100.0, 80.0, 100.0, 90.0, 0.183),
             altium_line("#000080", 95.429, 80.0, 90.0, 80.0, 0.183),
             altium_line("#000080", 104.571, 80.0, 110.0, 80.0, 0.183)],
        )

    def test_pins_meet_on_a_rescaled_page(self):
        for scale in (0.5, 0.72, 0.9):
            with self.subTest(scale=scale):
                parts = [self._part("box", "left"),
                         self._part("plates on short leads", "right")]
                pins = [pin for part in parts for pin in part[0]]
                body = [stroke for part in parts for stroke in part[1]]
                page = altium_page(lines=[
                    line for part in parts for line in (*part[0], *part[1])
                ])
                for line in page["lines"]:
                    for key in ("x1", "y1", "x2", "y2", "width"):
                        line[key] = round(line[key] * scale, 3)
                pdf_dump.rescale_altium_page(page,
                                             pdf_dump.PrintScale(scale))
                pdf_dump.normalize_altium_page(page)
                self.assertEqual([line["color"] for line in pins],
                                 [pdf_dump.PIN_COLOR] * len(pins))
                self.assertEqual([line["color"] for line in body],
                                 [pdf_dump.BODY_COLOR] * len(body))

    def test_leads_as_long_as_pins_are_told_from_them(self):
        # Only pins are drawn towards the place where they meet.
        for other in ("plates on long leads", "box", "coil"):
            for body_first in (False, True):
                with self.subTest(other=other, body_first=body_first):
                    self._check([self._part("plates on long leads", "left"),
                                 self._part(other, "right")],
                                body_first=body_first)

    def test_edges_of_a_box_stay_body_however_they_are_drawn(self):
        # The box's pins meet those of other parts, on its edges and at its
        # corners.
        corners = [(2.5, 0.0), (7.5, 0.0), (7.5, 7.0), (2.5, 7.0)]
        edges = [(*start, *end)
                 for start, end in zip(corners, corners[1:] + corners[:1])]
        for row in (3.0, 0.0):
            pins = [(2.5, row, 0.0, row), (7.5, row, 10.0, row)]
            others = [
                (self._lines([(hot + side * 2.5, row, hot, row)]),
                 self._lines([(hot + side * 2.5, row - 1.5,
                               hot + side * 2.5, row + 1.5)]), [])
                for hot, side in ((0.0, -1), (10.0, 1))
            ]
            for count in range(5):
                for turned in itertools.combinations(range(4), count):
                    with self.subTest(row=row, turned=turned):
                        self._check(copy.deepcopy([
                            (self._lines(pins), self._lines(edges, turned),
                             []),
                            *others,
                        ]))

    def test_bent_leads_of_a_transistor_stay_body(self):
        # A MOSFET whose leads are bent and as long as pins; its drain meets
        # a resistor's pin, or nothing.
        pins = [(0.0, 2.5, 0.0, 0.0), (0.0, 10.0, 0.0, 12.5),
                (-5.0, 8.0, -7.5, 8.0)]
        leads = [
            # The drain's, the source's, and the one that ties the middle
            # of the channel to the source.
            (0.0, 2.5, 0.0, 4.5), (0.0, 4.5, -2.5, 4.5),
            (0.0, 10.0, 0.0, 8.0), (0.0, 8.0, -2.5, 8.0),
            (-2.5, 6.25, 0.0, 6.25), (0.0, 8.0, 0.0, 6.25),
        ]
        # The channel in three pieces, the gate and its lead.
        body = leads + [
            (-2.5, 4.0, -2.5, 5.0), (-2.5, 5.8, -2.5, 6.7),
            (-2.5, 7.5, -2.5, 8.5), (-3.0, 4.0, -3.0, 8.5),
            (-5.0, 8.0, -3.0, 8.0),
        ]
        for count in range(len(leads) + 1):
            for turned in itertools.combinations(range(len(leads)), count):
                for others in ([self._part("box", "up")], []):
                    with self.subTest(turned=turned, others=len(others)):
                        self._check([
                            (self._lines(pins), self._lines(body, turned),
                             []),
                            *others,
                        ])

    def test_bent_bar_of_a_diode_stays_body(self):
        # A Schottky diode's, in one stroke or in halves; its pins meet
        # other parts', or nothing.
        pins = [(0.0, 0.0, -2.5, 0.0), (10.0, 0.0, 12.5, 0.0)]
        triangle = [(2.5, 0.0, 5.0, -2.5), (5.0, -2.5, 5.0, 2.5),
                    (5.0, 2.5, 2.5, 0.0), (0.0, 0.0, 2.5, 0.0),
                    (5.0, 0.0, 10.0, 0.0)]
        hooks = [(2.5, -2.5, 1.2, -2.5), (1.2, -2.5, 1.2, -2.0),
                 (2.5, 2.5, 3.8, 2.5), (3.8, 2.5, 3.8, 2.0)]
        for bar, turns in (
            ([(2.5, -2.5, 2.5, 2.5)], ((), (5,), (6,), (8,), (5, 6))),
            ([(2.5, 0.0, 2.5, -2.5), (2.5, 0.0, 2.5, 2.5)],
             ((), (5,), (6,), (7,))),
        ):
            body = [*triangle, *bar, *hooks]
            for turned in turns:
                for others in ([self._moved(self._part("box", "left"), -2.5),
                                self._moved(self._part("box", "right"),
                                            12.5)], []):
                    for body_first in (False, True):
                        with self.subTest(bar=bar, turned=turned,
                                          others=len(others),
                                          body_first=body_first):
                            self._check(
                                [(self._lines(pins),
                                  self._lines(body, turned), []), *others],
                                body_first=body_first,
                            )

    def test_common_lead_of_a_resistor_network_stays_body(self):
        # Four boxes on one lead with a pin of its own; that pin meets
        # another part's.
        pins, body = [(2.0, 0.0, 0.0, 0.0)], [(2.0, -3.75, 2.0, 3.75)]
        for row in (-3.75, -1.25, 1.25, 3.75):
            pins.append((8.0, row, 10.5, row))
            corners = [(4.0, row - 0.6), (8.0, row - 0.6), (8.0, row + 0.6),
                       (4.0, row + 0.6), (4.0, row - 0.6)]
            body += [(2.0, row, 4.0, row),
                     *((*start, *end)
                       for start, end in zip(corners, corners[1:]))]
        # The common lead and those of the outer boxes.
        for count in range(4):
            for turned in itertools.combinations((0, 1, 16), count):
                for other in (self._part("box", "left"), ([], [], [])):
                    with self.subTest(turned=turned, other=len(other[0])):
                        self._check([
                            (self._lines(pins), self._lines(body, turned),
                             []),
                            other,
                        ])

    def test_strokes_drawn_on_from_one_another_are_not_pins(self):
        # The bars over the letters of a pin's name, and drawn lines.
        for name, points in (
            ("bars", [(60.0 - 1.5 * step, 40.0) for step in range(9)]),
            ("square wave", [
                (60.0, 40.0), (60.0, 42.0), (62.0, 42.0), (62.0, 40.0),
                (64.0, 40.0), (64.0, 42.0), (66.0, 42.0), (66.0, 40.0),
            ]),
            ("between sloped ends", [
                (59.0, 41.0), (60.0, 40.0), (65.0, 40.0), (65.0, 44.0),
                (66.0, 45.0),
            ]),
        ):
            with self.subTest(name):
                strokes = [
                    altium_line(self.GRAY, *start, *end)
                    for start, end in zip(points, points[1:])
                ]
                page = altium_page(lines=strokes)
                pdf_dump.normalize_altium_page(page)
                self.assertEqual(
                    [line["color"] for line in strokes[1:-1]],
                    [pdf_dump.BODY_COLOR] * (len(strokes) - 2),
                )

    def test_only_the_ends_of_pins_meet(self):
        # A resistor's pin ends on another part's stroke, which ends on
        # marks elsewhere.
        for name, *stroke in (
            ("passing by", 0.0, 3.0, 0.0, -3.0),
            ("sloped", 3.0, 2.0, 0.0, 0.0),
            ("too short", 0.6, 0.0, 0.0, 0.0),
            ("too long", 12.0, 0.0, 0.0, 0.0),
        ):
            with self.subTest(name):
                pins, body, _ = self._part("box", "left")
                marks = [
                    (x - 0.3, y - 2.0, x + 0.3, y + 2.0)
                    for x, y in (stroke[:2], stroke[2:]) if (x, y) != (0, 0)
                ]
                self._check([
                    (pins[1:], [pins[0], *body], []),
                    ([], self._lines([stroke, *marks]), []),
                ])
        with self.subTest("arc"):
            parts = []
            for way in ("left", "right"):
                pins, body, _ = self._part("box", way)
                parts.append((pins[1:], [pins[0], *body], []))
            arc = {"color": self.GRAY, "fill": None, "width": 0.254,
                   "points": arc_points(101.0, 80.0, 1.0, 180, 300)}
            self._check([*parts, ([], [], [arc])])

    def test_strokes_of_one_symbol_do_not_meet_as_pins(self):
        # Two leads that end in one place, printed between others of the
        # same symbol: a plate and its pin before them, the other after.
        plates = [(-4.0, -1.5, -4.0, 1.5), (-1.5, 6.0, 1.5, 6.0)]
        leads = [(-4.0, 0.0, 0.0, 0.0), (0.0, 6.0, 0.0, 0.0)]
        for order in itertools.permutations((*plates, *leads)):
            if order.index(leads[0]) - order.index(plates[0]) in (1, -1):
                continue
            with self.subTest(order=order):
                self._check([([], self._lines(order), [])])


class AltiumShortPinTests(unittest.TestCase):
    """Pin stubs a sheet printed scaled down leaves shorter than 1 mm."""

    GRAY = "#bfbfbf"

    @staticmethod
    def _resistor(factor, art="#0000ff", pin="#000000", text="#000080"):
        # A resistor with 1.27 mm pins between two wires, printed at
        # ``factor`` of the size it is drawn at.
        corners = [(110.0, 79.2), (113.81, 79.2), (113.81, 80.8),
                   (110.0, 80.8), (110.0, 79.2)]
        strokes = [
            ("#000080", 100.0, 80.0, 108.73, 80.0),
            ("#000080", 115.08, 80.0, 125.0, 80.0),
            (pin, 110.0, 80.0, 108.73, 80.0),
            (pin, 113.81, 80.0, 115.08, 80.0),
            *((art, *start, *end)
              for start, end in zip(corners, corners[1:])),
        ]
        lines = [
            altium_line(color, *(round(value * factor, 3) for value in ends),
                        width=round(0.254 * factor, 3))
            for color, *ends in strokes
        ]
        texts = [
            altium_text(value, *(round(edge * factor, 3) for edge in box),
                        text, size=round(2.28 * factor, 2))
            for value, *box in (("R815", 110.0, 74.0, 114.6, 76.3),
                                ("6K2", 110.0, 76.5, 113.6, 78.8))
        ]
        return altium_page(lines=lines, texts=texts)

    def _check_resistor(self, page):
        semantic = decode_altium_page(page)
        (resistor,) = semantic["components"]
        self.assertEqual(
            (resistor["reference"], resistor["value"]), ("R815", "6K2")
        )
        hots = {(pin["hot"]["x"], pin["hot"]["y"])
                for pin in resistor["pins"]}
        wire_ends = {
            (wire[end]["x"], wire[end]["y"])
            for wire in semantic["wires"] for end in ("start", "end")
        }
        # Each pin meets its own wire, and the part's strokes are all taken.
        self.assertEqual(len(resistor["pins"]), 2)
        self.assertEqual(len(hots & wire_ends), 2)
        self.assertEqual(resistor["line_indexes"], set(range(2, 8)))
        return resistor

    def test_resistor_keeps_its_pins_at_any_scale(self):
        # Pdf2KiCad-sxq: at 0.72 the pins are 0.91 mm long, taken for
        # drawing, and the resistor was its designator alone.
        for factor in (1.0, 0.72, 0.6):
            with self.subTest(factor=factor):
                self._check_resistor(self._resistor(factor))

    def test_not_fitted_resistor_keeps_its_pins_at_any_scale(self):
        for factor in (1.0, 0.72, 0.6):
            with self.subTest(factor=factor):
                resistor = self._check_resistor(
                    self._resistor(factor, self.GRAY, self.GRAY, self.GRAY)
                )
                self.assertTrue(resistor["dnp"])

    def test_capacitor_plates_join_when_snapping_parts_their_pins(self):
        # Two 0.926 mm pins that the 0.05 mm snap leaves 0.90 and 0.95 mm
        # long: the plates were not taken for one capacitor.
        page = altium_page(
            lines=[
                altium_line("#000080", 50.0, 30.0, 50.0, 39.137, 0.18),
                altium_line("#000080", 50.0, 42.426, 50.0, 50.0, 0.18),
                altium_line("#000000", 50.0, 40.063, 50.0, 39.137, 0.18),
                altium_line("#000000", 50.0, 41.5, 50.0, 42.426, 0.18),
                altium_line("#0000ff", 49.0, 40.063, 51.0, 40.063, 0.18),
                altium_line("#0000ff", 49.0, 41.5, 51.0, 41.5, 0.18),
            ],
            texts=[
                altium_text("C630", 51.5, 39.0, 54.5, 40.7, "#000080",
                            size=1.7),
                altium_text("47nF", 51.5, 41.0, 54.5, 42.7, "#000080",
                            size=1.7),
            ],
        )
        (capacitor,) = decode_altium_page(page)["components"]
        self.assertEqual(capacitor["reference"], "C630")
        self.assertEqual(
            sorted((pin["hot"]["x"], pin["hot"]["y"])
                   for pin in capacitor["pins"]),
            [(50.0, 39.15), (50.0, 42.45)],
        )

    def test_pins_of_unlike_length_are_not_symmetric(self):
        def symmetric(first, second):
            return pdf2kicad._has_symmetric_two_pin_geometry({"pins": [
                {"hot": {"x": 50.0, "y": 40.0 - first},
                 "other": {"x": 50.0, "y": 40.0}},
                {"hot": {"x": 50.0, "y": 41.0 + second},
                 "other": {"x": 50.0, "y": 41.0}},
            ]})

        self.assertTrue(symmetric(0.9, 0.95))
        self.assertFalse(symmetric(0.85, 0.95))
        self.assertTrue(symmetric(5.0, 4.8))
        self.assertFalse(symmetric(5.0, 4.7))

    @staticmethod
    def _colors(strokes, extra=()):
        # The normalized colors of ``strokes``, black unless given as lines,
        # beside a wire that ends at (40.0, 60.0), 0.8 mm short of a
        # symbol's blue body.
        corners = [(40.8, 59.0), (44.0, 59.0), (44.0, 61.0), (40.8, 61.0),
                   (40.8, 59.0)]
        lines = [
            stroke if isinstance(stroke, dict)
            else altium_line("#000000", *stroke)
            for stroke in strokes
        ]
        page = altium_page(lines=[
            *lines,
            altium_line("#000080", 20.0, 60.0, 40.0, 60.0),
            *(altium_line("#0000ff", *start, *end)
              for start, end in zip(corners, corners[1:])),
            *extra,
        ])
        pdf_dump.normalize_altium_page(page)
        return [line["color"] for line in page["lines"][:len(lines)]]

    def test_short_stroke_from_a_net_to_a_symbol_is_a_pin(self):
        for name, stroke, extra in (
            ("end of a wire", (40.0, 60.0, 40.8, 60.0), ()),
            ("drawn the other way", (40.8, 60.0, 40.0, 60.0), ()),
            ("wire passing by", (42.0, 58.2, 42.0, 59.0),
             [altium_line("#000080", 35.0, 58.2, 50.0, 58.2)]),
            ("power port", (44.8, 60.0, 44.0, 60.0),
             [altium_line("#800000", 44.8, 60.0, 47.3, 60.0)]),
            ("dimmed power port", (44.8, 60.0, 44.0, 60.0),
             [altium_line("#d0a2a2", 44.8, 60.0, 47.3, 60.0)]),
            ("filled body", (51.0, 70.0, 50.1, 70.0),
             [altium_line("#000080", 45.0, 70.0, 50.1, 70.0),
              *body_fill_lines(51.0, 68.0, 56.0, 72.0)]),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self._colors([stroke], extra), [pdf_dump.PIN_COLOR]
                )

    def test_only_a_rectangle_or_circle_of_a_symbol_has_short_pins(self):
        # The same two strokes and wires at the outline and the circle of a
        # symbol, and at a frame and a circle drawn on the sheet.
        for outline, circle, color in (
            ("#800000", "#0000ff", pdf_dump.PIN_COLOR),
            ("#000000", "#008000", "#000000"),
        ):
            with self.subTest(outline=outline, circle=circle):
                page = altium_page(
                    lines=[
                        altium_line("#000000", 60.0, 30.0, 60.8, 30.0),
                        altium_line("#000000", 60.0, 50.0, 60.8, 50.0),
                        altium_line("#000080", 50.0, 30.0, 60.0, 30.0),
                        altium_line("#000080", 50.0, 50.0, 60.0, 50.0),
                    ],
                    rectangles=[{"x0": 60.8, "y0": 28.5, "x1": 64.0,
                                 "y1": 31.5, "color": outline,
                                 "fill": None, "width": 0.042}],
                    curves=circle_curves(61.7, 50.0, 0.9, circle, None,
                                         0.18),
                )
                pdf_dump.normalize_altium_page(page)
                self.assertEqual(
                    [line["color"] for line in page["lines"][:2]],
                    [color] * 2,
                )

    def test_other_short_black_strokes_are_not_pins(self):
        stroke = (40.0, 60.0, 40.8, 60.0)
        for name, strokes, extra in (
            ("cross on a wire", [(39.55, 60.0, 40.45, 60.0),
                                 (40.0, 59.55, 40.0, 60.45)], ()),
            ("dash that ends on a wire", [(30.0, 60.0, 30.0, 60.8)], ()),
            ("dash across a wire", [(30.0, 59.6, 30.0, 60.4)], ()),
            ("arrow head", [(40.0, 60.0, 40.8, 59.6),
                            (40.0, 60.0, 40.8, 60.4)], ()),
            ("polarity mark", [(39.0, 58.0, 39.8, 58.0),
                               (39.4, 57.6, 39.4, 58.4)], ()),
            ("art between strokes of the body", [(42.5, 60.0, 43.3, 60.0)],
             [altium_line("#0000ff", 42.5, 59.0, 42.5, 61.0),
              altium_line("#0000ff", 43.3, 59.0, 43.3, 61.0)]),
            ("mark on the body", [(44.0, 60.0, 44.8, 60.0)], ()),
            ("lead from a pin to the body", [(44.8, 60.0, 44.0, 60.0)],
             [altium_line("#000000", 44.8, 60.0, 47.3, 60.0),
              altium_line("#000080", 47.3, 60.0, 55.0, 60.0)]),
            ("lead inside a filled body", [(51.0, 70.0, 51.8, 70.0)],
             [*body_fill_lines(51.0, 68.0, 56.0, 72.0),
              altium_line("#0000ff", 51.8, 69.0, 51.8, 71.0)]),
            ("on a hairline outline", [(44.8, 60.0, 44.0, 60.0)],
             [altium_line("#800000", 44.8, 60.0, 44.8, 64.0, 0.084)]),
            ("on the bar of a power port", [(44.8, 60.0, 44.0, 60.0)],
             [altium_line("#800000", 44.8, 58.7, 44.8, 61.3)]),
            ("far too short", [(40.55, 60.0, 40.8, 60.0)],
             [altium_line("#000080", 20.0, 60.0, 40.55, 60.0)]),
            ("dashed", [altium_line("#000000", *stroke, dashed=True)], ()),
            ("closed", [altium_line("#000000", *stroke, closed=True)], ()),
            ("hairline", [altium_line("#000000", *stroke, 0.084)], ()),
            ("heavy", [altium_line("#000000", *stroke, 0.6)], ()),
            ("on a dashed maroon line", [(44.8, 60.0, 44.0, 60.0)],
             [altium_line("#800000", 44.8, 60.0, 47.3, 60.0, dashed=True)]),
            ("on a hairline navy line", [(44.8, 60.0, 44.0, 60.0)],
             [altium_line("#000080", 44.8, 60.0, 55.0, 60.0, 0.042)]),
            ("on a dashed navy line", [(44.8, 60.0, 44.0, 60.0)],
             [altium_line("#000080", 44.8, 60.0, 55.0, 60.0, dashed=True)]),
            ("on a drawn navy box", [(44.8, 60.0, 44.0, 60.0)],
             [altium_line("#000080", 44.8, 60.0, 55.0, 60.0, closed=True)]),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self._colors(strokes, extra),
                    ["#000000"] * len(strokes),
                )

    def test_other_short_gray_strokes_are_not_pins(self):
        plate = altium_line(self.GRAY, 44.8, 69.0, 44.8, 71.0)
        for name, stroke, extra in (
            ("lead from a pin to a plate", (44.0, 70.0, 44.8, 70.0),
             [plate, altium_line(self.GRAY, 41.5, 70.0, 44.0, 70.0),
              altium_line("#000080", 30.0, 70.0, 41.5, 70.0)]),
            ("mark on a plate", (44.0, 70.0, 44.8, 70.0), [plate]),
            ("arrow head", (44.0, 70.4, 44.8, 70.0),
             [plate, altium_line("#000080", 30.0, 70.4, 44.0, 70.4)]),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self._colors([altium_line(self.GRAY, *stroke)], extra),
                    [pdf_dump.BODY_COLOR],
                )

    def test_part_among_short_black_art_keeps_its_own_pins(self):
        # A polarity mark, a cross and the dashes of a box round the part,
        # all as long as its pins.
        page = self._resistor(0.72)
        page["lines"] += [
            altium_line("#000000", *mark, width=0.183)
            for mark in (
                (78.4, 55.4, 79.3, 55.4), (78.85, 54.95, 78.85, 55.85),
                (74.55, 57.6, 75.45, 57.6), (75.0, 57.15, 75.0, 58.05),
                (77.0, 55.9, 77.0, 56.8), (77.0, 57.6, 77.0, 58.5),
                (84.5, 55.9, 84.5, 56.8), (84.5, 57.6, 84.5, 58.5),
            )
        ]
        self._check_resistor(page)


class AltiumTestPointTests(unittest.TestCase):
    @staticmethod
    def _page(count):
        # Test points stacked on a 2.54 mm pitch: a net label on a wire, a
        # pin, and a filled 2.54 mm circle, so neighbouring circles touch.
        lines, curves, texts = [], [], []
        for index in range(count):
            row = 30.0 + 2.54 * index
            lines += [
                altium_line("#000080", 20.0, row, 40.0, row),
                altium_line("#000000", 40.0, row, 45.1, row),
            ]
            curves += circle_curves(46.37, row, 1.27, "#0000ff",
                                    "#0000ff", 0.042)
            texts += [
                altium_text(f"TP{index + 1}", 47.9, row - 0.98, 51.7,
                            row + 1.3, "#000080"),
                altium_text(f"NET{index + 1}", 22.0, row - 2.25, 28.0,
                            row + 0.03, "#800000"),
            ]
        return altium_page(lines=lines, curves=curves, texts=texts)

    def _pins(self, count):
        semantic = decode_altium_page(self._page(count))
        return {
            c["reference"]: sorted((pin["hot"]["x"], pin["hot"]["y"])
                                   for pin in c["pins"])
            for c in semantic["components"]
        }

    def test_single_test_point_keeps_its_pin(self):
        self.assertEqual(self._pins(1), {"TP1": [(40.0, 30.0)]})

    def test_stacked_test_points_keep_their_pins(self):
        # Pin strokes snap to the 0.05 mm grid: the row at 32.54 reads 32.55.
        self.assertEqual(
            self._pins(2),
            {"TP1": [(40.0, 30.0)], "TP2": [(40.0, 32.55)]},
        )

    def test_column_of_test_points_keeps_every_pin(self):
        # The middle circle touches a neighbour above and below.
        self.assertEqual(
            self._pins(3),
            {"TP1": [(40.0, 30.0)], "TP2": [(40.0, 32.55)],
             "TP3": [(40.0, 35.1)]},
        )

    def test_stacked_test_points_take_only_their_own_circle(self):
        semantic = decode_altium_page(self._page(3))
        self.assertEqual(
            {c["reference"]: c.get("curve_indexes")
             for c in semantic["components"]},
            {"TP1": {0, 1, 2, 3}, "TP2": {4, 5, 6, 7},
             "TP3": {8, 9, 10, 11}},
        )

    def test_overlapping_circles_remain_one_body(self):
        # Closed outlines that overlap, rather than touch, are one glyph:
        # two circles drawn across each other with a pin on either side.
        lines = [
            altium_line("#000000", 60.0, 30.0, 65.1, 30.0),
            altium_line("#000000", 68.9, 30.0, 74.0, 30.0),
        ]
        curves = (circle_curves(66.37, 30.0, 1.27, "#0000ff", None, 0.254)
                  + circle_curves(67.63, 30.0, 1.27, "#0000ff", None,
                                  0.254))
        texts = [altium_text("T1", 65.1, 25.4, 67.6, 27.7, "#000080")]
        (component,) = decode_altium_page(altium_page(
            lines=lines, curves=curves, texts=texts
        ))["components"]
        self.assertEqual(component["reference"], "T1")
        self.assertEqual(
            sorted((pin["hot"]["x"], pin["hot"]["y"])
                   for pin in component["pins"]),
            [(60.0, 30.0), (74.0, 30.0)],
        )
        self.assertEqual(component["curve_indexes"], set(range(8)))


class AltiumClosedOutlineTests(unittest.TestCase):
    """Bodies drawn as one closed four-sided path, a quad to PyMuPDF."""

    @staticmethod
    def _decode(draw):
        # Draws a page in memory and reads it as an Altium sheet.
        mm = 72 / 25.4
        page = fitz.open().new_page(width=297 * mm, height=210 * mm)

        def stroke(points, color, width=0.254):
            shape = page.new_shape()
            shape.draw_polyline([(x * mm, y * mm) for x, y in points])
            shape.finish(color=color, width=width * mm, closePath=False)
            shape.commit()

        def text(value, x, y):
            page.insert_text((x * mm, y * mm), value, fontname="tiro",
                             fontsize=2.28 * mm, color=(0, 0, 0.502))

        draw(stroke, text)
        dumped = pdf_dump.dump_page(page, raw=False, decode=True,
                                    flavor="altium")
        return dumped, pdf2kicad.decode_page(dumped)

    @staticmethod
    def _box(x0, y0, x1, y1):
        return [(x0, y0), (x0, y1), (x1, y1), (x1, y0), (x0, y0)]

    def test_resistor_with_a_closed_body_has_its_pins(self):
        # Pdf2KiCad-2gk: the body was never extracted, so nothing joined
        # the two pin strokes and the resistor came out without pins.
        def draw(stroke, text):
            stroke([(60.0, 40.0), (60.0, 37.5)], (0, 0, 0))
            stroke([(60.0, 42.5), (60.0, 45.0)], (0, 0, 0))
            stroke(self._box(59.5, 40.0, 60.5, 42.5), (0, 0, 1))
            stroke([(60.0, 30.0), (60.0, 37.5)], (0, 0, 0.502))
            text("R27", 61.2, 41.0)
            text("6K2", 61.2, 43.6)

        _page, semantic = self._decode(draw)
        (resistor,) = semantic["components"]
        self.assertEqual(
            (resistor["reference"], resistor["value"]), ("R27", "6K2")
        )
        self.assertEqual(
            sorted((pin["hot"]["x"], pin["hot"]["y"])
                   for pin in resistor["pins"]),
            [(60.0, 37.5), (60.0, 45.0)],
        )
        # All strokes but the wire belong to the symbol.
        self.assertEqual(len(resistor["line_indexes"]), 6)

    def test_slanted_closed_outline_keeps_its_four_edges(self):
        corners = [(50.0, 60.0), (53.0, 70.0), (63.0, 72.0), (60.0, 60.0),
                   (50.0, 60.0)]
        page, _semantic = self._decode(
            lambda stroke, text: stroke(corners, (0, 0, 1))
        )
        self.assertEqual(
            {frozenset(((l["x1"], l["y1"]), (l["x2"], l["y2"])))
             for l in page["lines"]},
            {frozenset(edge) for edge in zip(corners, corners[1:])},
        )
        self.assertEqual(
            {(l["source_color"], l["width"]) for l in page["lines"]},
            {("#0000ff", 0.254)},
        )

    def test_navy_box_is_not_wiring(self):
        # A frame drawn in the wire colour around a block of the sheet.
        page, semantic = self._decode(
            lambda stroke, text: stroke(self._box(50.0, 60.0, 90.0, 80.0),
                                        (0, 0, 0.502))
        )
        self.assertEqual(semantic["wires"], [])
        self.assertEqual([l["color"] for l in page["lines"]],
                         ["#000080"] * 4)

    def test_black_box_edges_are_not_pins(self):
        # A small black outline whose edges are as long and as wide as pin
        # stubs; its left edge touches the body of the part beside it.
        def draw(stroke, text):
            stroke([(60.0, 40.0), (60.0, 37.5)], (0, 0, 0))
            stroke([(60.0, 42.5), (60.0, 45.0)], (0, 0, 0))
            stroke(self._box(59.5, 40.0, 60.5, 42.5), (0, 0, 1))
            stroke(self._box(61.0, 40.5, 63.5, 42.0), (0, 0, 0))
            text("R27", 61.2, 39.0)

        page, semantic = self._decode(draw)
        self.assertEqual(
            sum(l["color"] == pdf_dump.PIN_COLOR for l in page["lines"]), 2
        )
        self.assertEqual(
            [(c["reference"], len(c["pins"]))
             for c in semantic["components"]],
            [("R27", 2)],
        )


class AltiumInnerPinTests(unittest.TestCase):
    """Pins that start inside the symbol's outline instead of on it."""

    @staticmethod
    def _diode_lines(inner=119.9):
        # A horizontal diode: a filled triangle, its bar, and two pins that
        # meet inside the triangle, crossing its base and its tip.  With an
        # ``inner`` of None the pins end on the outline, as most symbols'.
        art, row = "#0000ff", 50.0
        left, right = (119.2, 120.5) if inner is None else (inner, inner)
        triangle = [(119.2, 49.0), (120.5, row), (119.2, 51.0),
                    (119.2, 49.0)]
        return [
            altium_line("#000080", 110.0, row, 117.4, row),
            altium_line("#000080", 122.4, row, 130.0, row),
            altium_line("#000000", left, row, 117.4, row),
            altium_line("#000000", right, row, 122.4, row),
            *(altium_line(art, *start, *end, fill=art)
              for start, end in zip(triangle, triangle[1:])),
            altium_line(art, 120.5, 49.0, 120.5, 51.0),
        ]

    @classmethod
    def _decode(cls, lines):
        return decode_altium_page(altium_page(lines=lines, texts=[
            altium_text("D7", 118.0, 45.4, 120.8, 47.7, "#000080"),
        ]))

    def _pins(self, lines):
        (diode,) = self._decode(lines)["components"]
        self.assertEqual(diode["reference"], "D7")
        return sorted((pin["hot"]["x"], pin["hot"]["y"])
                      for pin in diode["pins"])

    def test_diode_with_pins_on_its_outline_has_both(self):
        self.assertEqual(self._pins(self._diode_lines(inner=None)),
                         [(117.4, 50.0), (122.4, 50.0)])

    def test_diode_with_pins_meeting_inside_its_outline_has_both(self):
        # Pdf2KiCad-2gk: neither pin ended near a body stroke, so the diode
        # came out without pins and its wires unconnected.
        self.assertEqual(self._pins(self._diode_lines()),
                         [(117.4, 50.0), (122.4, 50.0)])

    def test_inner_pins_and_body_strokes_are_consumed(self):
        semantic = self._decode(self._diode_lines())
        # All but the two wires.
        self.assertEqual(semantic["semantic_lines"], set(range(2, 8)))

    def test_stroke_across_the_whole_outline_is_not_a_pin(self):
        lines = self._diode_lines()
        lines.append(altium_line("#000000", 119.4, 47.9, 119.4, 52.1))
        self.assertEqual(self._pins(lines),
                         [(117.4, 50.0), (122.4, 50.0)])

    def test_stroke_inside_the_outline_is_not_a_pin(self):
        # A polarity mark drawn inside a box of art, crossing none of it.
        art = "#0000ff"
        corners = [(60.0, 40.0), (61.8, 40.0), (61.8, 43.0), (60.0, 43.0),
                   (60.0, 40.0)]
        lines = [
            altium_line(art, *start, *end)
            for start, end in zip(corners, corners[1:])
        ] + [
            altium_line("#000000", 60.9, 40.0, 60.9, 37.4),
            altium_line("#000000", 60.9, 43.0, 60.9, 45.6),
            altium_line("#000000", 60.4, 41.5, 61.4, 41.5),
        ]
        page = altium_page(lines=lines)
        pdf_dump.normalize_altium_page(page)
        (cluster,) = pdf2kicad._geometry_clusters(page, set())
        self.assertEqual(len(cluster["pin_lines"]), 2)

    def test_pin_reaching_into_a_neighbour_stays_with_its_own_body(self):
        # The right pin of a resistor ends on the resistor's body and its
        # free end inside the outline of the diode beside it.
        art, row = "#0000ff", 50.0
        corners = [(114.0, 49.5), (116.6, 49.5), (116.6, 50.5),
                   (114.0, 50.5), (114.0, 49.5)]
        lines = [
            altium_line(art, *start, *end)
            for start, end in zip(corners, corners[1:])
        ] + [
            altium_line("#000000", 114.0, row, 111.4, row),
            altium_line("#000000", 116.6, row, 119.5, row),
            *self._diode_lines()[3:],
        ]
        page = altium_page(lines=lines)
        pdf_dump.normalize_altium_page(page)
        clusters = pdf2kicad._geometry_clusters(page, set())
        self.assertEqual(
            sorted((cluster["bbox"]["x0"], len(cluster["pin_lines"]))
                   for cluster in clusters),
            [(114.0, 2), (119.2, 1)],
        )


class AltiumCrystalTests(unittest.TestCase):
    """Crystals drawn as a box between two plates that stand off it."""

    WIRE, PIN, ART = "#000080", "#000000", "#0000ff"
    # At 0.75 the box is too small to be a body by itself.
    SCALES = [
        (factor, upright) for factor in (1.0, 0.75)
        for upright in (False, True)
    ]

    @staticmethod
    def _page(strokes, texts, factor=1.0, upright=False, rectangles=()):
        """A page drawn around (140, 90) and printed at ``factor``.

        Strokes, as (color, x1, y1, x2, y2), and rectangles are drawn
        lying, and an upright page swaps their axes.  Texts, as (value, x,
        y) of the left top corner, stay where they are.
        """
        def place(x, y):
            x, y = (y, x) if upright else (x, y)
            return round((140 + x) * factor, 3), round((90 + y) * factor, 3)

        width = round(0.254 * factor, 3)
        corners = [(*place(x0, y0), *place(x1, y1))
                   for x0, y0, x1, y1 in rectangles]
        return altium_page(
            lines=[
                altium_line(color, *place(x1, y1), *place(x2, y2), width)
                for color, x1, y1, x2, y2 in strokes
            ],
            rectangles=[
                {"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                 "color": "#800000", "fill": None, "width": width}
                for x0, y0, x1, y1 in corners
            ],
            texts=[
                altium_text(
                    value,
                    *(round(edge * factor, 3) for edge in (
                        140 + x, 90 + y,
                        140 + x + 1.1 * len(value), 90 + y + 2.28,
                    )),
                    "#000080", size=round(2.28 * factor, 2),
                )
                for value, x, y in texts
            ],
        )

    @classmethod
    def _box(cls, x0=-1.2, y0=-2.9, x1=1.2, y1=2.9):
        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        return [(cls.ART, *start, *end)
                for start, end in zip(corners, corners[1:])]

    @classmethod
    def _plates(cls, lead=0.6, x=2.1):
        # Two plates, by default 0.9 mm off the sides of the box, each with
        # a lead to its pin, or with the pin on the plate.
        strokes = []
        for side in (-1, 1):
            strokes += [
                (cls.PIN, side * 6.0, 0.0, side * (x + lead), 0.0),
                (cls.ART, side * x, -1.8, side * x, 1.8),
            ]
            if lead:
                strokes.append(
                    (cls.ART, side * (x + lead), 0.0, side * x, 0.0)
                )
        return strokes

    @classmethod
    def _wires(cls, inner=6.0):
        return [(cls.WIRE, -20.0, 0.0, -inner, 0.0),
                (cls.WIRE, inner, 0.0, 20.0, 0.0)]

    @staticmethod
    def _names(upright):
        if upright:
            return [("X41", 3.6, -2.9), ("19.2MHz", 3.6, -0.3)]
        return [("X41", -1.6, -8.1), ("19.2MHz", -1.6, -5.6)]

    def _check_crystal(self, strokes, factor, upright, rectangles=()):
        """The page's one part is X41, a pin on each wire, and all art."""
        page = self._page([*self._wires(), *strokes], self._names(upright),
                          factor, upright, rectangles)
        semantic = decode_altium_page(page)
        (crystal,) = semantic["components"]
        self.assertEqual(
            (crystal["reference"], crystal["value"]), ("X41", "19.2MHz")
        )
        # The inner ends of the wires, the left or upper one first.
        left, right = page["lines"][:2]
        self.assertEqual(
            [(pin["number"], pin["hot"]["x"], pin["hot"]["y"])
             for pin in crystal["pins"]],
            [("1", left["x2"], left["y2"]), ("2", right["x1"], right["y1"])],
        )
        self.assertEqual(crystal["line_indexes"],
                         set(range(2, len(page["lines"]))))
        self.assertEqual(semantic["semantic_rectangles"],
                         set(range(len(page["rectangles"]))))

    def test_crystal_has_both_pins_at_any_scale(self):
        # Pdf2KiCad-9dt: the box came out without pins, or, printed too
        # small for a body, one plate did with its own pin only.
        for factor, upright in self.SCALES:
            with self.subTest(factor=factor, upright=upright):
                self._check_crystal([*self._plates(), *self._box()],
                                    factor, upright)

    def test_crystal_with_pins_on_its_plates_has_both(self):
        for factor, upright in self.SCALES:
            with self.subTest(factor=factor, upright=upright):
                self._check_crystal([*self._plates(lead=0), *self._box()],
                                    factor, upright)

    def test_crystal_with_a_rectangle_for_its_box_has_both_pins(self):
        for factor, upright in self.SCALES:
            with self.subTest(factor=factor, upright=upright):
                self._check_crystal(self._plates(), factor, upright,
                                    [(-1.2, -2.9, 1.2, 2.9)])

    def test_not_fitted_crystal_has_both_pins(self):
        for factor, upright in self.SCALES:
            with self.subTest(factor=factor, upright=upright):
                self._check_crystal(
                    [("#bfbfbf", *stroke[1:])
                     for stroke in (*self._plates(), *self._box())],
                    factor, upright,
                )

    def test_crystal_keeps_a_designator_only_a_marker_tells(self):
        # The designator's prefix names a part at a body only.
        page = self._page([*self._plates(), *self._box()],
                          [("QZ41", -2.0, -5.6)])
        (text,) = page["texts"]
        page["component_markers"] = [
            {key: text[key] for key in ("text", "x", "y", "x1", "y1")}
        ]
        (crystal,) = decode_altium_page(page)["components"]
        self.assertEqual(
            (crystal["reference"], len(crystal["pins"])), ("QZ41", 2)
        )

    def test_crystal_of_another_program_is_left_as_it_is(self):
        page = self._page([*self._plates(), *self._box()], [], 0.75)
        pdf_dump.normalize_altium_page(page)
        for flavor, pins in (("altium", [2]), ("orcad", [1, 1])):
            page["flavor"] = flavor
            clusters = pdf2kicad._geometry_clusters(page, set())
            self.assertEqual(
                [len(cluster["pin_lines"]) for cluster in clusters], pins
            )

    @classmethod
    def _capacitor(cls, x, pin=2.0):
        # A lying capacitor around (x, 0), its pins on its plates.
        strokes = []
        for side in (-1, 1):
            strokes += [
                (cls.PIN, x + side * (0.4 + pin), 0.0, x + side * 0.4, 0.0),
                (cls.ART, x + side * 0.4, -1.4, x + side * 0.4, 1.4),
            ]
        return strokes

    def _parts(self, strokes, texts, factor):
        """Each part of a lying page by designator, with its pins' ends.

        The hot ends are as drawn, at full size, to 0.1 mm.
        """
        parts = {
            part["reference"]: part
            for part in decode_altium_page(
                self._page(strokes, texts, factor)
            )["components"]
        }
        for part in parts.values():
            part["ends"] = sorted(
                (round(pin["hot"]["x"] / factor - 140, 1),
                 round(pin["hot"]["y"] / factor - 90, 1))
                for pin in part["pins"]
            )
        return parts

    def _loaded_crystal(self, factor):
        # A crystal whose load capacitors are connected to it pin to pin.
        return self._parts(
            [(self.WIRE, -6.0, 0.0, -6.0, 9.0),
             (self.WIRE, 6.0, 0.0, 6.0, 9.0),
             *self._plates(), *self._box(),
             *self._capacitor(-8.4), *self._capacitor(8.4)],
            [*self._names(False), ("C42", -9.6, -4.2), ("C43", 7.4, -4.2)],
            factor,
        )

    def test_crystal_between_its_load_capacitors(self):
        for factor in (1.0, 0.75):
            with self.subTest(factor=factor):
                parts = self._loaded_crystal(factor)
                self.assertEqual(
                    {name: part["ends"] for name, part in parts.items()},
                    {"C42": [(-10.8, 0.0), (-6.0, 0.0)],
                     "X41": [(-6.0, 0.0), (6.0, 0.0)],
                     "C43": [(6.0, 0.0), (10.8, 0.0)]},
                )

    def test_crystal_is_no_stock_passive(self):
        for factor in (1.0, 0.75):
            with self.subTest(factor=factor):
                parts = self._loaded_crystal(factor)
                for part in parts.values():
                    pdf2kicad._enrich_component(
                        part, pdf2kicad.coordinate_transform("A4"),
                        infer_footprints=True, use_kicad_rcl=True,
                    )
                self.assertEqual(
                    {name: (len(part["pins"]), part.get("standard_lib_id"))
                     for name, part in parts.items()},
                    {"C42": (2, "Device:C"), "X41": (2, None),
                     "C43": (2, "Device:C")},
                )

    def test_capacitors_round_a_box_stay_capacitors(self):
        # A resistor between two capacitors, with pins of its own or with
        # the capacitors' pins on its body.
        names = [("C42", -5.6, -4.2), ("R44", -1.6, -5.4), ("C43", 3.4, -4.2)]
        pins = [(self.PIN, -2.6, 0.0, -1.2, 0.0),
                (self.PIN, 1.2, 0.0, 2.6, 0.0)]
        for factor in (1.0, 0.75):
            with self.subTest("own pins", factor=factor):
                parts = self._parts(
                    [*self._capacitor(-5.0), *self._capacitor(5.0), *pins,
                     *self._box()],
                    names, factor,
                )
                self.assertEqual(
                    {name: part["ends"] for name, part in parts.items()},
                    {"C42": [(-7.4, 0.0), (-2.6, 0.0)],
                     "R44": [(-2.6, 0.0), (2.6, 0.0)],
                     "C43": [(2.6, 0.0), (7.4, 0.0)]},
                )
            with self.subTest("capacitors' pins", factor=factor):
                parts = self._parts(
                    [*self._capacitor(-3.5, pin=1.9),
                     *self._capacitor(3.5, pin=1.9),
                     *self._box(-1.2, -0.9, 1.2, 0.9)],
                    names, factor,
                )
                self.assertEqual(
                    {name: parts[name]["ends"] for name in ("C42", "C43")},
                    {"C42": [(-5.8, 0.0), (-1.2, 0.0)],
                     "C43": [(1.2, 0.0), (5.8, 0.0)]},
                )

    def test_capacitors_beside_a_box_stay_capacitors(self):
        # Two capacitors stand left and right of a small box.
        strokes = [
            (color, y1 + x, x1, y2 + x, x2)
            for x in (-3.0, 3.0)
            for color, x1, y1, x2, y2 in self._capacitor(0.0)
        ]
        for factor in (1.0, 0.75):
            with self.subTest(factor=factor):
                parts = self._parts(
                    [*strokes, *self._box(-0.9, -0.9, 0.9, 0.9)],
                    [("C42", -7.9, -1.1), ("C43", 4.6, -1.1)], factor,
                )
                self.assertEqual(
                    {name: part["ends"] for name, part in parts.items()},
                    {"C42": [(-3.0, -2.4), (-3.0, 2.4)],
                     "C43": [(3.0, -2.4), (3.0, 2.4)]},
                )

    def _check_apart(self, strokes, rectangles=(), scales=SCALES):
        # A part drawn left of a box and one drawn right of it keep to
        # their own pins.
        for factor, upright in scales:
            with self.subTest(factor=factor, upright=upright):
                page = self._page(
                    strokes,
                    [("J61", 2.4, -6.0), ("J62", 2.4, 4.0)] if upright
                    else [("J61", -6.0, -4.4), ("J62", 3.0, -4.4)],
                    factor, upright, rectangles,
                )
                parts = decode_altium_page(page)["components"]
                self.assertTrue(parts)
                for part in parts:
                    self.assertLessEqual(len(part["pins"]), 1)

    def test_plates_round_a_box_with_a_pin_are_parts_of_their_own(self):
        pin = (self.PIN, 0.0, 2.9, 0.0, 6.0)
        strokes = [*self._wires(), *self._plates(), pin]
        self._check_apart([*strokes, *self._box()])
        self._check_apart(strokes, [(-1.2, -2.9, 1.2, 2.9)])
        # A body takes a pin that ends a little short of it.
        pin = (self.PIN, 0.0, 3.15, 0.0, 6.0)
        self._check_apart([*strokes[:-1], pin, *self._box()],
                          scales=self.SCALES[:2])

    def test_plates_off_the_middle_of_a_box_are_parts_of_their_own(self):
        strokes = [*self._wires(), *self._plates()]
        self._check_apart([*strokes, *self._box(x0=-0.7, x1=1.7)])
        self._check_apart([*strokes, *self._box(y0=-2.1, y1=3.7)])

    def test_plates_with_unlike_pins_are_parts_of_their_own(self):
        wires, (pin, *plates) = self._wires(), self._plates()
        self._check_apart([
            (self.WIRE, -20.0, 0.0, -4.5, 0.0), wires[1],
            (self.PIN, -4.5, *pin[2:]), *plates, *self._box(),
        ])

    def test_plates_round_a_mark_are_parts_of_their_own(self):
        corners = [(-1.2, -2.9), (1.2, 0.0), (-1.2, 2.9), (-1.2, -2.9)]
        self._check_apart([
            *self._wires(), *self._plates(),
            *((self.ART, *start, *end)
              for start, end in zip(corners, corners[1:])),
        ])

    def test_plates_inside_a_frame_are_parts_of_their_own(self):
        # The pins run out of the frame, which is too flat for a body.
        strokes = [*self._wires()]
        for side in (-1, 1):
            strokes += [
                (self.PIN, side * 6.0, 0.0, side * 2.7, 0.0),
                (self.ART, side * 2.7, 0.0, side * 2.1, 0.0),
                (self.ART, side * 2.1, -0.6, side * 2.1, 0.6),
            ]
        self._check_apart([*strokes, *self._box(-3.2, -0.9, 3.2, 0.9)])

    def test_plates_far_from_a_box_are_parts_of_their_own(self):
        self._check_apart([*self._wires(), *self._plates(x=3.4),
                           *self._box()])

    def test_plates_with_pins_towards_a_box_are_parts_of_their_own(self):
        # One pin, or both, end on the small box between them.
        for ends in ((-0.7, 0.7), (-3.5, 0.7), (-0.7, 3.5)):
            strokes = [*self._wires(inner=3.5)]
            for side, end in zip((-1, 1), ends):
                strokes += [
                    (self.PIN, side * 2.1, 0.0, end, 0.0),
                    (self.ART, side * 2.1, -1.4, side * 2.1, 1.4),
                ]
            with self.subTest(ends):
                self._check_apart(
                    [*strokes, *self._box(-0.7, -0.9, 0.7, 0.9)]
                )

    def test_arrow_heads_round_a_box_are_parts_of_their_own(self):
        for start, end in ((2.7, 2.1), (2.1, 2.7)):
            strokes = [*self._wires()]
            for side in (-1, 1):
                strokes += [
                    (self.PIN, side * 6.0, 0.0, side * 2.7, 0.0),
                    (self.ART, side * start, 0.0, side * end, 0.0),
                    (self.ART, side * 2.1, 0.0, side * 2.9, -0.9),
                    (self.ART, side * 2.1, 0.0, side * 2.9, 0.9),
                ]
            with self.subTest(start=start):
                self._check_apart([*strokes, *self._box()])

    def test_brackets_round_a_box_are_parts_of_their_own(self):
        # A pin leaves the end of either stroke instead of its middle.
        strokes = [*self._wires()]
        for side in (-1, 1):
            strokes += [
                (self.PIN, side * 6.0, 0.0, side * 2.1, 0.0),
                (self.ART, side * 2.1, 0.0, side * 2.1, 2.6),
            ]
        self._check_apart([*strokes, *self._box()])

    def test_battery_is_no_crystal(self):
        # Long thin and short thick plates in turn, the thick ones drawn as
        # boxes: no box stands in the middle between the outer plates.
        strokes = [
            (self.WIRE, -20.0, 0.0, -4.5, 0.0),
            (self.WIRE, 4.1, 0.0, 20.0, 0.0),
            (self.PIN, -4.5, 0.0, -1.5, 0.0),
            (self.ART, -1.5, -1.8, -1.5, 1.8),
            *self._box(-0.9, -0.9, -0.5, 0.9),
            (self.ART, 0.1, -1.8, 0.1, 1.8),
            *self._box(0.7, -0.9, 1.1, 0.9),
            (self.PIN, 1.1, 0.0, 4.1, 0.0),
        ]
        self._check_apart(strokes)

    def test_four_pin_crystal_in_a_case_keeps_its_pins(self):
        # The box and the plates are drawn inside the case, whose four pins
        # end on its outline.
        for factor, upright in self.SCALES:
            with self.subTest(factor=factor, upright=upright):
                page = self._page(
                    [*(stroke for stroke in self._plates()
                       if stroke[0] == self.ART),
                     *self._box(),
                     *((self.ART, side * 2.7, 0.0, side * 4.2, 0.0)
                       for side in (-1, 1)),
                     *self._box(-4.2, -4.2, 4.2, 4.2),
                     (self.PIN, -7.0, 0.0, -4.2, 0.0),
                     (self.PIN, 4.2, 0.0, 7.0, 0.0),
                     (self.PIN, 0.0, -7.0, 0.0, -4.2),
                     (self.PIN, 0.0, 4.2, 0.0, 7.0)],
                    [("X41", 5.0, -6.0)], factor, upright,
                )
                (crystal,) = decode_altium_page(page)["components"]
                self.assertEqual(crystal["reference"], "X41")
                self.assertEqual(len(crystal["pins"]), 4)
                self.assertEqual(crystal["line_indexes"],
                                 set(range(len(page["lines"]))))

    def test_ground_pins_of_a_crystal_stay_with_its_box(self):
        # Two more pins leave the box itself.
        for factor, upright in self.SCALES:
            with self.subTest(factor=factor, upright=upright):
                page = self._page(
                    [*self._wires(), *self._plates(), *self._box(),
                     (self.PIN, 0.0, -2.9, 0.0, -6.0),
                     (self.PIN, 0.0, 2.9, 0.0, 6.0)],
                    self._names(upright), factor, upright,
                )
                ground = {
                    (page["lines"][index]["x2"], page["lines"][index]["y2"])
                    for index in (-2, -1)
                }
                crystals = [
                    part for part in decode_altium_page(page)["components"]
                    if {(pin["hot"]["x"], pin["hot"]["y"])
                        for pin in part["pins"]} >= ground
                ]
                self.assertEqual(
                    [part["reference"] for part in crystals], ["X41"]
                )


class AltiumDesignatorPairingTests(unittest.TestCase):
    @staticmethod
    def _logo_box(x0, y0, x1, y1):
        # A pinless certification-mark box: the body fill, a short caption
        # above it, the overlay name below it and a note inside it.
        lines = body_fill_lines(x0, y0, x1, y1)
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": "#000000", "fill": None, "width": 0.042}]
        texts = [
            altium_text("MRK", x0, y0 - 2.3, x0 + 3.4, y0, "#000080"),
            altium_text("MRK-OVERLAY", x0, y1 + 0.3, x0 + 16.0, y1 + 2.6,
                        "#000080"),
            altium_text("Mark on overlay", x0 + 4.0, y0 + 2.6, x0 + 30.0,
                        y0 + 5.5, "#000080", font="Verdana", size=2.92),
        ]
        return lines, rectangles, texts

    def test_logo_box_does_not_take_a_neighbouring_designator(self):
        lines, rectangles, texts = altium_header("J2", "Header 1x5")
        lines += body_fill_lines(20.0, 88.0, 70.0, 96.0)
        rectangles.append({"x0": 20.0, "y0": 88.0, "x1": 70.0, "y1": 96.0,
                           "color": "#000000", "fill": None,
                           "width": 0.042})
        texts += [
            altium_text("ART", 20.0, 85.7, 23.4, 88.0, "#000080"),
            altium_text("ART-SILKSCREEN", 20.0, 96.3, 40.0, 98.6,
                        "#000080"),
            altium_text("Artwork on silkscreen", 26.0, 90.6, 62.0, 93.5,
                        "#000080", font="Verdana", size=2.92),
        ]
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))
        carriers = [c for c in semantic["components"]
                    if c.get("reference") == "J2"]
        self.assertEqual(len(carriers), 1)
        self.assertEqual(len(carriers[0]["pins"]), 5)

    def test_logo_box_overlay_name_is_not_the_designators_value(self):
        lines, rectangles, texts = altium_header("J2", "Header 1x5")
        box = self._logo_box(20.0, 88.0, 70.0, 96.0)
        semantic = decode_altium_page(altium_page(
            lines=lines + box[0], rectangles=rectangles + box[1],
            texts=texts + box[2],
        ))
        values = [c["value"] for c in semantic["components"]
                  if c["reference"] == "J2"]
        self.assertTrue(values)
        self.assertNotIn("MRK-OVERLAY", values)

    def test_logo_box_nearer_the_designator_still_yields_it(self):
        # The header's designator floats 1 mm above its body, and the logo
        # box ends half a millimetre short of the designator: the box is
        # nearer, but the designator names the part with pins.
        lines, rectangles, texts = altium_header("J2", "Header 1x5")
        texts[-2] = altium_text("J2", 80.0, 96.7, 82.0, 99.0, "#000080")
        box = self._logo_box(20.0, 88.0, 79.5, 96.7)
        semantic = decode_altium_page(altium_page(
            lines=lines + box[0], rectangles=rectangles + box[1],
            texts=texts + box[2],
        ))
        self.assertEqual(
            [(c["reference"], len(c["pins"]))
             for c in semantic["components"]],
            [("J2", 5)],
        )

    def test_nearest_of_two_pinless_boxes_keeps_a_shared_designator(self):
        # Two pinless boxes stacked 4 mm apart, a designator printed on top
        # of the lower one in place of its caption; it is the nearest
        # designator to both boxes.
        upper = self._logo_box(40.0, 60.0, 90.0, 68.0)
        lower = self._logo_box(40.0, 74.3, 90.0, 82.3)
        texts = [altium_text("H4", 40.0, 72.0, 43.0, 74.3, "#000080")]
        semantic = decode_altium_page(altium_page(
            lines=upper[0] + lower[0], rectangles=upper[1] + lower[1],
            texts=texts + upper[2] + lower[2][1:],
        ))
        self.assertEqual(
            [(c["reference"], c["bbox"]["y0"])
             for c in semantic["components"]],
            [("H4", 74.3)],
        )

    def test_pinless_box_keeps_its_own_designator_beside_a_header(self):
        lines, rectangles, texts = altium_header("J2", "Header 1x5")
        box = self._logo_box(20.0, 88.0, 70.0, 96.0)
        box[2][0] = altium_text("H3", 20.0, 85.7, 23.0, 88.0, "#000080")
        semantic = decode_altium_page(altium_page(
            lines=lines + box[0], rectangles=rectangles + box[1],
            texts=texts + box[2],
        ))
        self.assertEqual(
            sorted((c["reference"], len(c["pins"]))
                   for c in semantic["components"]),
            [("H3", 0), ("J2", 5)],
        )


class NeighbourDesignatorTests(unittest.TestCase):
    """A part whose name is no designator, beside a part that has one.

    Pdf2KiCad-6d4: the first took the designator of the second and kept it
    although the pin count did not fit; the second was not recovered.
    """

    # Body, pin, wire and text.
    COLORS = {
        "altium": ("#0000ff", "#000000", "#000080", "#000080"),
        None: (pdf2kicad.BODY_COLOR, pdf2kicad.PIN_COLOR,
               pdf2kicad.WIRE_COLOR, "#000000"),
    }

    def _text(self, value, x, y, flavor="altium"):
        return altium_text(value, x, y, x + 1.4 * len(value), y + 2.3,
                           self.COLORS[flavor][3])

    def _resistor(self, reference, value, x=100.0, y=60.0, height=1.5,
                  flavor="altium"):
        """A lying resistor, its names above it: lines, rectangles, texts."""
        art, pin, _wire, _text = self.COLORS[flavor]
        x1, y1, row = x + 7.6, y + height, y + height / 2
        corners = [(x, y), (x1, y), (x1, y1), (x, y1), (x, y)]
        return [
            *(altium_line(art, *start, *end)
              for start, end in zip(corners, corners[1:])),
            altium_line(pin, x, row, x - 5.1, row),
            altium_line(pin, x1, row, x1 + 5.1, row),
        ], [], [
            self._text(reference, x - 0.1, y - 2.8, flavor),
            self._text(value, x + 4.0, y - 2.8, flavor),
        ]

    def _module(self, name, value, x=103.0, y=67.0, flavor="altium"):
        """A box with four numbered pins, its name above, its value below."""
        _art, pin, _wire, _text = self.COLORS[flavor]
        x1, y1 = x + 5.0, y + 12.7
        rows = [y + 2.54 * index for index in range(1, 5)]
        lines = [altium_line(pin, x, row, x - 5.1, row) for row in rows]
        box = {"x0": x, "y0": y, "x1": x1, "y1": y1,
               "color": pdf2kicad.BODY_COLOR, "fill": None, "width": 0.25}
        if flavor == "altium":
            lines = body_fill_lines(x, y, x1, y1) + lines
            box.update(color="#800000", width=0.042)
        return lines, [box], [
            *(altium_text(str(number), x + 1.5, row - 1.2, x + 2.6,
                          row + 1.1, "#000000")
              for number, row in enumerate(rows, 1)),
            self._text(name, x, y - 2.5, flavor),
            self._text(value, x - 4.0, y1 + 0.3, flavor),
        ]

    def _diode(self, reference, x, y):
        """A lying diode, its designator above it."""
        corners = [(x, y - 1.2), (x + 2.4, y), (x, y + 1.2), (x, y - 1.2)]
        return [
            *(altium_line("#0000ff", *start, *end)
              for start, end in zip(corners, corners[1:])),
            altium_line("#0000ff", x + 2.4, y - 1.2, x + 2.4, y + 1.2),
            altium_line("#000000", x, y, x - 2.5, y),
            altium_line("#000000", x + 2.4, y, x + 4.9, y),
        ], [], [self._text(reference, x, y - 3.8)]

    def _page(self, *parts, flavor="altium", **extra):
        page = altium_page(
            lines=[stroke for part in parts for stroke in part[0]],
            rectangles=[box for part in parts for box in part[1]],
            texts=[text for part in parts for text in part[2]],
        )
        for key, primitives in extra.items():
            page[key] = page.get(key, []) + primitives
        if flavor is None:
            del page["flavor"]
        return copy.deepcopy(page)

    def _decode(self, page):
        if page.get("flavor") == "altium":
            return decode_altium_page(page)
        page["decoded"] = pdf_dump.decode_page(page)
        return pdf2kicad.decode_page(page)

    def _parts(self, *parts, **extra):
        return [
            (part["reference"], part["value"], len(part["pins"]))
            for part in self._decode(self._page(*parts, **extra))["components"]
        ]

    def test_unnamed_part_leaves_a_resistor_its_designator(self):
        for flavor in self.COLORS:
            for height in (1.5, 2.6):
                # The higher one is as high as the body of an IC.
                with self.subTest(flavor=flavor, height=height):
                    resistor = self._resistor(
                        "R41", "2.74K", y=61.5 - height, height=height,
                        flavor=flavor,
                    )
                    module = self._module("GLOW", "PX-88", flavor=flavor)
                    self.assertEqual(
                        self._parts(resistor, module, flavor=flavor),
                        [("R41", "2.74K", 2)],
                    )

    def test_resistor_is_on_its_nets(self):
        wires = [(94.9, 60.75, 94.9, 69.54), (94.9, 69.54, 97.9, 69.54)]
        semantic = self._decode(self._page(
            self._resistor("R41", "2.74K"), self._module("GLOW", "PX-88"),
            lines=[
                *(altium_line("#000080", *wire) for wire in wires),
                altium_line("#800000", 112.7, 60.75, 115.2, 60.75),
                altium_line("#800000", 115.2, 59.5, 115.2, 62.0),
            ],
            texts=[altium_text("2V8", 115.6, 59.5, 120.0, 62.0, "#800000")],
        ))
        (resistor,) = semantic["components"]
        self.assertEqual(
            sorted((round(pin["hot"]["x"], 2), round(pin["hot"]["y"], 2))
                   for pin in resistor["pins"]),
            [(94.9, 60.75), (112.7, 60.75)],
        )
        self.assertEqual(
            [(port["name"], tuple(round(at, 2) for at in port["point"]))
             for port in semantic["power_ports"]],
            [("2V8", (112.7, 60.75))],
        )
        self.assertIn(
            (94.9, 60.75),
            [(round(wire[end]["x"], 2), round(wire[end]["y"], 2))
             for wire in semantic["wires"] for end in ("start", "end")],
        )

    def test_part_left_out_stays_drawn(self):
        for flavor in self.COLORS:
            with self.subTest(flavor=flavor):
                resistor = self._resistor("R41", "2.74K", flavor=flavor)
                module = self._module("GLOW", "PX-88", flavor=flavor)
                page = self._page(resistor, module, flavor=flavor)
                semantic = self._decode(page)
                self.assertEqual(semantic["semantic_lines"],
                                 set(range(len(resistor[0]))))
                self.assertEqual(semantic["semantic_rectangles"], set())
                self.assertEqual(
                    sorted(text["text"] for text in page["texts"]
                           if pdf2kicad._text_key(text)
                           not in semantic["consumed_texts"]),
                    ["1", "2", "3", "4", "GLOW", "PX-88"],
                )

    def test_pin_between_the_part_left_out_and_another_is_the_others(self):
        # The pins of a header end at the body of the part.
        resistor = self._resistor("R41", "2.74K")
        module = self._module("GLOW", "PX-88")
        header = {**module[1][0], "x0": 85.0, "x1": 97.9}
        semantic = self._decode(self._page(
            resistor, module,
            lines=body_fill_lines(85.0, 67.0, 97.9, 79.7),
            rectangles=[header], texts=[self._text("J6", 85.0, 64.5)],
        ))
        self.assertEqual(
            [(part["reference"], len(part["pins"]))
             for part in semantic["components"]],
            [("J6", 4), ("R41", 2)],
        )
        first = len(resistor[0]) + 4
        self.assertLessEqual(set(range(first, first + 4)),
                             semantic["semantic_lines"])

    def test_pin_names_of_the_part_left_out_are_no_values(self):
        # The resistor's value is not printed; a pin name of the part below
        # is the text nearest to its designator.
        lines, rectangles, texts = self._resistor("R41", "2.74K")
        module = self._module("GLOW", "PX-88", y=62.5)
        module[2][4:] = [self._text("PX-88", 99.0, 75.5)]
        self.assertEqual(
            self._parts((lines, rectangles, texts[:1]), module,
                        texts=[altium_text("DIN", 103.8, 63.6, 106.5, 65.9,
                                           "#000000", font="Courier New")]),
            [("R41", "R", 2)],
        )

    def test_port_on_a_pin_of_the_part_left_out_is_kept(self):
        row = 67.0 + 4 * 2.54
        semantic = self._decode(self._page(
            self._resistor("R41", "2.74K"), self._module("GLOW", "PX-88"),
            lines=[
                altium_line("#800000", 97.9, row, 95.4, row),
                altium_line("#800000", 95.4, row - 1.25, 95.4, row + 1.25),
            ],
            texts=[altium_text("VSS", 90.2, row - 1.25, 95.0, row + 1.25,
                               "#800000")],
        ))
        self.assertEqual(
            [(port["name"], round(port["point"][0], 1))
             for port in semantic["power_ports"]],
            [("VSS", 97.9)],
        )

    def test_order_of_the_drawing_does_not_matter(self):
        parts = [self._resistor("R41", "2.74K"),
                 self._resistor("R42", "910", x=142.0, height=2.6),
                 self._module("GLOW", "PX-88"),
                 self._module("SHINE", "PX-89", x=145.0),
                 self._diode("D43", 118.0, 71.0)]
        expected = [("D43", "D", 2), ("R41", "2.74K", 2), ("R42", "910", 2)]
        for order in itertools.permutations(parts):
            self.assertEqual(self._parts(*order), expected)

    def test_several_unnamed_parts_beside_one_resistor(self):
        self.assertEqual(
            self._parts(self._module("GLOW", "PX-88", x=96.0),
                        self._resistor("R41", "2.74K"),
                        self._module("SHINE", "PX-88", x=108.0)),
            [("R41", "2.74K", 2)],
        )

    def test_four_terminal_resistor_keeps_its_designator(self):
        shunt = self._module("R41", "R005")
        for name, neighbours in (
            ("alone", []),
            ("above", [self._resistor("R42", "2.74K")]),
            # Its body is nearer to R41 than the four-terminal one.
            ("close", [self._resistor("R42", "2.74K", x=101.0, y=62.9)]),
            ("wide", [self._resistor("R42", "2.74K", height=2.6)]),
        ):
            with self.subTest(name):
                self.assertEqual(
                    [part[::2] for part in self._parts(*neighbours, shunt)],
                    [("R41", 4), *[("R42", 2)] * len(neighbours)],
                )
        with self.subTest("below"):
            # R41 is printed between the two and nearer to the resistor
            # than the resistor's own designator.
            shunt = self._module("", "", y=45.0)
            shunt[2][-2:] = [self._text("R41", 103.0, 58.0)]
            resistor = self._resistor("R42", "2.74K", y=60.5)
            resistor[2][:] = [self._text("R42", 109.0, 58.0)]
            self.assertEqual(
                [part[::2] for part in self._parts(resistor, shunt)],
                [("R41", 4), ("R42", 2)],
            )

    def test_four_terminal_resistor_beside_a_nameless_part(self):
        # A symbol without a designator stands further away from R41 or as
        # far, or is nearer but has another number of pins than a resistor.
        shunt = self._module("R41", "R005")
        for at, count in (((100.0, 59.5), 6), ((100.0, 62.8), 6),
                          ((101.0, 62.9), 5)):
            with self.subTest(at=at):
                lines = self._resistor("", "", *at)[0][:count]
                self.assertEqual(
                    [part[::2] for part in self._parts((lines, [], []),
                                                       shunt)],
                    [("R41", 4)],
                )
        with self.subTest("another part has taken R41"):
            lines = self._resistor("", "", 100.0, 59.5)[0]
            self.assertEqual(
                [part[::2] for part in self._parts(
                    (lines, [], []), shunt,
                    self._module("GLOW", "PX-88", x=122.0),
                )],
                [("R41", 4), ("R41", 4)],
            )

    def test_designator_of_two_bodies_stays_with_the_nearest_that_fits(self):
        # The resistor's body is as high as that of an IC.  The gaps are
        # those from R41 to the resistor above it and to the part below.
        for gaps, pins in (((0.3, 0.8), [2]), ((0.5, 0.5), [2, 4]),
                           ((0.8, 0.3), [2, 4])):
            with self.subTest(gaps=gaps):
                resistor = self._resistor("R41", "2.74K", height=2.6)
                resistor[2][:] = [self._text("R41", 103.0, 62.6 + gaps[0])]
                below = self._module("GLOW", "PX-88",
                                     y=64.9 + gaps[0] + gaps[1])
                for parts in ((resistor, below), (below, resistor)):
                    self.assertEqual(
                        sorted(part[2] for part in self._parts(*parts)
                               if part[0] == "R41"),
                        pins,
                    )

    def test_far_body_loses_a_designator_to_a_resistor_between(self):
        # Of two parts with too many pins, one is nearer to R41 than the
        # resistor is and one is not.
        resistor = self._resistor("R41", "2.74K", height=2.6)
        resistor[2][:] = [self._text("R41", 103.0, 63.4)]
        self.assertEqual(
            sorted(part[::2] for part in self._parts(
                resistor, self._module("GLOW", "PX-88", y=66.0),
                self._module("SHINE", "PX-89", x=120.0, y=66.0),
            )),
            [("R41", 2), ("R41", 4)],
        )

    def test_bodies_that_fit_alike_share_a_designator(self):
        # Two resistors as high as an IC, the designator of the lower one
        # missing; and two parts with too many pins.
        upper = self._resistor("R41", "2.74K", height=2.6)
        lower = self._resistor("", "", y=65.0, height=2.6)
        self.assertEqual(
            [part[::2] for part in self._parts(upper, (*lower[:2], []))],
            [("R41", 2), ("R41", 2)],
        )
        self.assertEqual(
            [part[::2] for part in self._parts(
                self._module("R41", "R005"),
                self._module("GLOW", "PX-88", x=122.0),
            )],
            [("R41", 4), ("R41", 4)],
        )

    def test_designator_of_two_bodies_goes_to_no_third_symbol(self):
        resistor = self._resistor("R41", "2.74K", height=2.6)
        resistor[2][:] = [self._text("R41", 103.0, 63.4)]
        nameless = self._resistor("", "", x=95.0, y=63.6)[0]
        self.assertEqual(
            sorted(part[::2] for part in self._parts(
                resistor, self._module("GLOW", "PX-88", y=66.4),
                (nameless, [], []),
            )),
            [("R41", 2), ("R41", 4)],
        )

    def test_designator_printed_twice_goes_to_one_symbol(self):
        # Two symbols are near it; only one is its own.
        lines, _boxes, texts = self._resistor("R41", "2.74K")
        nameless = self._resistor("", "", y=53.5)[0]
        self.assertEqual(
            self._parts((lines, [], [*texts, texts[0]]), (nameless, [], []),
                        self._module("GLOW", "PX-88")),
            [("R41", "2.74K", 2)],
        )

    def test_marked_name_of_the_part(self):
        # One without a number is no designator, whatever marks it.
        for name, expected in (
            ("GLOW", [("R41", "2.74K", 2)]),
            ("GLOW7", [("GLOW7", "PX-88", 4), ("R41", "2.74K", 2)]),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self._parts(
                        self._resistor("R41", "2.74K"),
                        self._module(name, "PX-88"),
                        component_markers=[{"text": name, "x": 102.5,
                                            "y": 64.0, "x1": 112.0,
                                            "y1": 67.0}],
                    ),
                    expected,
                )

    def test_unnamed_part_leaves_a_capacitor_its_designator(self):
        # Plates in two pieces, each with its pin.
        plates = [
            altium_line("#0000ff", 104.0, 59.5, 104.0, 63.0),
            altium_line("#0000ff", 105.0, 59.5, 105.0, 63.0),
            altium_line("#000000", 104.0, 61.25, 100.0, 61.25),
            altium_line("#000000", 105.0, 61.25, 109.0, 61.25),
        ]
        texts = [self._text("C41", 103.0, 57.0),
                 self._text("22n", 107.5, 57.0)]
        self.assertEqual(
            self._parts((plates, [], texts), self._module("GLOW", "PX-88")),
            [("C41", "22n", 2)],
        )

    def test_unnamed_part_leaves_a_testpoint_its_designator(self):
        curves = circle_curves(104.0, 62.5, 0.5, "#0000ff", None, 0.254)
        pin = altium_line("#000000", 104.0, 62.0, 104.0, 59.5)
        texts = [self._text("TP41", 105.0, 61.0)]
        self.assertEqual(
            [(reference, pins) for reference, _value, pins in self._parts(
                ([pin], [], texts), self._module("GLOW", "PX-88", y=68.0),
                curves=curves,
            )],
            [("TP41", 1)],
        )

    def test_unnamed_part_takes_no_other_designator_instead(self):
        # A diode's designator is the next one at hand.
        self.assertEqual(
            self._parts(self._resistor("R41", "2.74K"),
                        self._module("GLOW", "PX-88"),
                        self._diode("D43", 118.0, 71.0)),
            [("D43", "D", 2), ("R41", "2.74K", 2)],
        )

    def test_part_with_a_designator_of_its_own_keeps_it(self):
        # The resistor's designator is nearer to the top edge than J6 below
        # the body.  The diode beside J6 has none, or one further away.
        resistor = self._resistor("R41", "2.74K", y=62.0)
        module = self._module("", "")
        module[2][-2:] = [self._text("J6", 103.0, 80.2)]
        diode = self._diode("D43", 109.0, 84.5)
        self.assertEqual(
            self._parts(resistor, module, (*diode[:2], [])),
            [("J6", "J", 4), ("R41", "2.74K", 2)],
        )
        self.assertEqual(
            self._parts(resistor, module, self._diode("D43", 118.0, 71.0)),
            [("D43", "D", 2), ("J6", "J", 4), ("R41", "2.74K", 2)],
        )

    def test_nearer_symbol_takes_no_designator_that_fits(self):
        # The designator is its part's own, 3 mm above it; a diode without
        # one stands right beside it.
        module = self._module("J6", "PX-88")
        module[2][-2] = self._text("J6", 103.0, 61.7)
        diode = self._diode("", 106.5, 63.0)
        self.assertEqual(
            [part[::2] for part in self._parts(module, (*diode[:2], []))],
            [("J6", 4)],
        )

    def test_designator_goes_to_the_nearest_part_that_lacks_one(self):
        # J6 names the right box, but is within reach of the left one too.
        # Both have a resistor's designator nearer to their top edge.
        left = self._module("GLOW", "PX-88", x=101.0, y=66.0)
        right = self._module("", "", x=114.0)
        right[2][-2:] = [self._text("J6", 114.0, 80.2)]
        for number in ("R40", "R44"):
            with self.subTest(number):
                self.assertEqual(
                    self._parts(self._resistor("R42", "2.74K", x=94.0),
                                self._resistor(number, "910R0", x=113.0,
                                               y=62.0),
                                left, right),
                    sorted([("J6", "J", 4), (number, "910R0", 2),
                            ("R42", "2.74K", 2)]),
                )


class AltiumLikeBodyDesignatorTests(unittest.TestCase):
    """Like parts in a column or row, each with its designator beside it.

    Pdf2KiCad-usj: a body took the designator of the one next to it where
    that was the nearer one, and the last designator was left over.
    """

    # Extent along the pins and across them.
    LENGTH, DEPTH = 6.1, 2.4

    def _part(self, reference, x, y, place="below", gap=1.3):
        """A body with a pin at either end: lines, rectangles, texts."""
        lying = place in ("below", "above")
        width, height = (
            (self.LENGTH, self.DEPTH) if lying else (self.DEPTH, self.LENGTH)
        )
        x1, y1 = x + width, y + height
        if lying:
            row = y + height / 2
            pins = [altium_line("#000000", x, row, x - 5.1, row),
                    altium_line("#000000", x1, row, x1 + 5.1, row)]
        else:
            column = x + width / 2
            pins = [altium_line("#000000", column, y, column, y - 5.1),
                    altium_line("#000000", column, y1, column, y1 + 5.1)]
        size = 1.3 * len(reference or "")
        left, top = {
            "below": (x - 0.1, y1 + gap),
            "above": (x - 0.1, y - gap - 2.3),
            "right": (x1 + gap, y + 0.4),
            "left": (x - gap - size, y + 0.4),
        }[place]
        return (
            body_fill_lines(x, y, x1, y1) + pins,
            [{"x0": x, "y0": y, "x1": x1, "y1": y1, "color": "#800000",
              "fill": None, "width": 0.042}],
            [altium_text(reference, left, top, left + size, top + 2.3,
                         "#000080")] if reference else [],
        )

    def _parts(self, references, place="below", pitch=None, gap=1.3):
        """Like parts one after the other; None is one without a name."""
        lying = place in ("below", "above")
        if pitch is None:
            pitch = 6.6 if lying else 9.2
        return [
            self._part(reference, 60.0 + (0.0 if lying else pitch * index),
                       40.0 + (pitch * index if lying else 0.0), place, gap)
            for index, reference in enumerate(references)
        ]

    @staticmethod
    def _page(parts, **extra):
        return copy.deepcopy(altium_page(
            lines=[line for part in parts for line in part[0]],
            rectangles=[box for part in parts for box in part[1]],
            texts=[text for part in parts for text in part[2]],
            **extra,
        ))

    @staticmethod
    def _names(semantic, parts):
        """The designator of each part, by where its pins end."""
        found = []
        for part in parts:
            ends = {(round(line["x2"], 2), round(line["y2"], 2))
                    for line in part[0] if line["color"] == "#000000"}
            found.append("+".join(sorted(
                component["reference"]
                for component in semantic["components"]
                if ends & {(round(pin["hot"]["x"], 2),
                            round(pin["hot"]["y"], 2))
                           for pin in component["pins"]}
            )) or None)
        return found

    def _decoded(self, parts, *others, **extra):
        return self._names(
            decode_altium_page(self._page([*parts, *others], **extra)), parts
        )

    @staticmethod
    def _resistor(reference, x, y, text_x, text_y, standing=False):
        """A resistor and its designator."""
        strokes = [(0.0, 0.0, 7.0, 0.0), (7.0, 0.0, 7.0, 1.5),
                   (7.0, 1.5, 0.0, 1.5), (0.0, 1.5, 0.0, 0.0),
                   (0.0, 0.75, -5.1, 0.75), (7.0, 0.75, 12.1, 0.75)]
        if standing:
            strokes = [(y1, x1, y2, x2) for x1, y1, x2, y2 in strokes]
        return [
            altium_line("#0000ff" if index < 4 else "#000000",
                        x + x1, y + y1, x + x2, y + y2)
            for index, (x1, y1, x2, y2) in enumerate(strokes)
        ], [], [altium_text(reference, text_x, text_y, text_x + 2.6,
                            text_y + 2.3, "#000080")]

    @staticmethod
    def _block(reference, x, y, text_x=0.0, text_y=0.0):
        """A body with four pins on its right."""
        return body_fill_lines(x, y, x + 10.0, y + 12.5) + [
            altium_line("#000000", x + 10.0, y + row, x + 15.1, y + row)
            for row in (1.5, 4.0, 6.5, 9.0)
        ], [{"x0": x, "y0": y, "x1": x + 10.0, "y1": y + 12.5,
             "color": "#800000", "fill": None, "width": 0.042}], [
            altium_text(reference, text_x, text_y, text_x + 5.2,
                        text_y + 2.3, "#000080")
        ] if reference else []

    @staticmethod
    def _diode(reference, x, y, text_x, text_y):
        """A lying diode and its designator."""
        return [
            altium_line("#0000ff" if index < 4 else "#000000",
                        x + x1, y + y1, x + x2, y + y2)
            for index, (x1, y1, x2, y2) in enumerate((
                (0.0, 0.0, 2.4, 1.2), (2.4, 1.2, 0.0, 2.4),
                (0.0, 2.4, 0.0, 0.0), (2.4, 0.0, 2.4, 2.4),
                (0.0, 1.2, -2.5, 1.2), (2.4, 1.2, 4.9, 1.2),
            ))
        ], [], [altium_text(reference, text_x, text_y, text_x + 2.6,
                            text_y + 2.3, "#000080")]

    def test_each_has_its_own_designator(self):
        names = ["JP8", "JP9", "JP10", "JP11"]
        for place, pitch, gap in (("below", 6.6, 0.5), ("below", 6.6, 1.3),
                                  ("above", 10.2, 4.6),
                                  ("right", 8.7, 1.5), ("left", 8.7, 1.5)):
            for count in (2, 3, 4):
                with self.subTest(place=place, gap=gap, count=count):
                    parts = self._parts(names[:count], place, pitch, gap)
                    self.assertEqual(self._decoded(parts), names[:count])

    def test_designators_past_the_corner_of_their_bodies(self):
        # Printed below the bodies of a row, further right than they reach.
        parts = self._parts(["JP8", "JP9", "JP10"], "right", 8.7)
        for _lines, _boxes, (text,) in parts:
            text.update(x=text["x"] + 0.1, x1=text["x1"] + 0.1,
                        y=text["y"] + 6.8, y1=text["y1"] + 6.8)
        self.assertEqual(self._decoded(parts), ["JP8", "JP9", "JP10"])

    def test_rotated_designators(self):
        # Reading up, between the bodies of a row, nearer to the next one.
        parts = self._parts(["JP8", "JP9", "JP10"], "right", 7.4)
        for _lines, (box,), (text,) in parts:
            size = text["x1"] - text["x"]
            text.update(x=box["x1"] + 1.5, x1=box["x1"] + 3.8,
                        y=box["y1"] - size, y1=box["y1"], angle=90.0)
        self.assertEqual(self._decoded(parts), ["JP8", "JP9", "JP10"])

    def test_centered_designators(self):
        parts = self._parts(["JP8", "JP9", "JP10", "JP11"])
        for _lines, (box,), (text,) in parts:
            size = text["x1"] - text["x"]
            text["x"] = (box["x0"] + box["x1"] - size) / 2
            text["x1"] = text["x"] + size
        self.assertEqual(self._decoded(parts),
                         ["JP8", "JP9", "JP10", "JP11"])

    def test_order_of_drawing_does_not_matter(self):
        names = ["JP8", "JP9", "JP10"]
        for place in ("below", "right"):
            parts = self._parts(names, place, 8.7 if place == "right" else 6.6)
            for order in itertools.permutations(range(3)):
                for text_order in itertools.permutations(range(3)):
                    with self.subTest(place=place, order=order,
                                      texts=text_order):
                        page = self._page([parts[index] for index in order])
                        page["texts"] = [
                            copy.deepcopy(parts[index][2][0])
                            for index in text_order
                        ]
                        self.assertEqual(
                            self._names(decode_altium_page(page), parts),
                            names,
                        )

    def test_uneven_column(self):
        names = ["JP8", "JP9", "JP10", "JP11"]
        parts = [
            self._part(name, 60.0, y, gap=0.5)
            for name, y in zip(names, (40.0, 47.0, 52.4, 58.4))
        ]
        self.assertEqual(self._decoded(parts), names)

    def test_texts_not_printed_quite_in_the_same_place(self):
        names = ["JP8", "JP9", "JP10", "JP11"]
        parts = self._parts(names)
        for part, shift in zip(parts, (0.06, -0.05, 0.02, -0.06)):
            for edge in ("x", "y", "x1", "y1"):
                part[2][0][edge] += shift
        self.assertEqual(self._decoded(parts), names)

    def test_marked_designators_of_an_unknown_prefix(self):
        names = ["LNK3", "LNK4", "LNK5"]
        parts = self._parts(names)
        markers = [
            {"text": text["text"], "x": text["x"] - 0.1, "y": text["y"],
             "x1": text["x1"], "y1": text["y1"]}
            for part in parts for text in part[2]
        ]
        self.assertEqual(self._decoded(parts, component_markers=markers),
                         names)

    def test_two_kinds_of_part_drawn_alike(self):
        names = ["JP8", "F1", "JP9", "F2"]
        self.assertEqual(self._decoded(self._parts(names)), names)

    def test_lettered_units_have_their_own_designators(self):
        names = ["K4A", "K4B", "K4C"]
        self.assertEqual(self._decoded(self._parts(names)), names)

    def test_every_designator_is_consumed(self):
        parts = self._parts(["JP8", "JP9", "JP10"])
        semantic = decode_altium_page(self._page(parts))
        self.assertEqual(
            sorted((part["reference"], part["reference_text"]["text"],
                    len(part["pins"])) for part in semantic["components"]),
            [("JP10", "JP10", 2), ("JP8", "JP8", 2), ("JP9", "JP9", 2)],
        )
        self.assertLessEqual({"JP8", "JP9", "JP10"},
                             {key[0] for key in semantic["consumed_texts"]})

    def test_one_without_a_designator(self):
        # Those beyond it have their own.  It keeps the one it took, and so
        # do those on the other side of it, which may be of either part.
        names = ["JP8", "JP9", "JP10", "JP11", "JP12"]
        for place, pitch, gap in (("below", 6.6, 1.3), ("right", 8.7, 1.5),
                                  ("above", 10.2, 4.6), ("left", 8.7, 1.5)):
            first = place in ("below", "right")
            for missing in range(5):
                with self.subTest(place=place, missing=missing):
                    kept = [None if index == missing else name
                            for index, name in enumerate(names)]
                    parts = self._parts(kept, place, pitch, gap)
                    found = self._decoded(parts)
                    with mock.patch.object(
                        pdf2kicad, "_repair_neighbour_references"
                    ):
                        before = self._decoded(parts)
                    beyond = (slice(missing + 1, None) if first
                              else slice(missing))
                    self.assertEqual(found[beyond], names[beyond])
                    rest = (slice(missing + 1) if first
                            else slice(missing, None))
                    self.assertEqual(found[rest], before[rest])

    def test_designators_between_parts_may_be_those_of_either(self):
        # Four like parts and three designators between them: those below
        # the parts, or above them.  They stay as they were.
        self.assertEqual(
            self._decoded(self._parts(["JP8", "JP9", "JP10", None])),
            ["JP8", "JP8", "JP9", "JP10"],
        )

    def test_parts_between_two_designators_each(self):
        # Those on their left, or those on their right.  A resistor's is
        # nearer to the first one.
        parts = self._parts(["JP8", "JP9"], "right", 8.7, 1.5)
        parts.append(([], [], [altium_text("JP7", 55.2, 40.4, 59.1, 42.7,
                                           "#000080")]))
        parts.append(self._resistor("R5", 60.0, 22.0, 60.2, 37.2,
                                    standing=True))
        self.assertEqual(self._decoded(parts)[:2], ["R5", "JP8"])

    def test_designator_of_other_letters_is_not_taken(self):
        # The last designator is missing; a resistor's stands in its place.
        parts = [*self._parts(["JP8", "JP9", "JP10", None]),
                 self._resistor("R5", 59.0, 67.5, 59.9, 63.5)]
        self.assertEqual(self._decoded(parts),
                         ["JP8", "JP8", "JP9", "JP10", "R5"])

    def test_row_beside_another_part(self):
        # A resistor's designator is nearer to the first part of the row.
        names = ["JP18", "JP19", "JP20"]
        parts = self._parts(names, "right", 10.0, 1.5)
        resistor = self._resistor("R5", 54.0, 40.0, 55.9, 40.4, standing=True)
        self.assertEqual(self._decoded([*parts, resistor]), [*names, "R5"])

    def test_part_with_a_moved_designator_keeps_it(self):
        # The third one's is inside its body.
        names = ["JP8", "JP9", "JP10", "JP11"]
        parts = self._parts(names)
        parts[2][2][0].update(x=60.5, x1=65.7, y=53.3, y1=55.6)
        self.assertEqual(self._decoded(parts), names)

    def test_no_designator_is_given_up_for_another(self):
        # The third one's is inside its body, and that of something else is
        # where it would be.
        parts = self._parts(["JP8", "JP9", "JP30", "JP11"])
        other = altium_text("JP10", 60.5, 53.3, 65.7, 55.6, "#000080")
        self.assertEqual(self._decoded(parts, ([], [], [other])),
                         ["JP8", "JP8", "JP10", "JP30"])

    def test_column_below_a_part_with_a_moved_designator(self):
        # All are right, although there is another one where that of the
        # last part would be if designators were printed below the bodies.
        names = ["JP8", "JP9", "JP10"]
        parts = self._parts(names, "above", 6.6, 1.0)
        parts[0][2][0].update(x=62.0, x1=65.9)
        other = self._part("JP11", 60.0, 59.8, "above", 1.0)
        self.assertEqual(self._decoded(parts, ([], [], other[2])), names)

    def test_row_beside_a_part_with_a_moved_designator(self):
        # The fourth one has none.  That of the third one is where it would
        # be if the designators were printed left of the bodies.
        parts = [
            self._part(name, x, 40.0, "right", 1.0)
            for name, x in (("JP18", 60.0), ("JP19", 74.0), ("JP20", 88.0),
                            (None, 101.2))
        ]
        for edge, shift in (("x", -0.8), ("x1", -0.8), ("y", 0.2),
                            ("y1", 0.2)):
            parts[2][2][0][edge] += shift
        self.assertEqual(self._decoded(parts),
                         ["JP18", "JP19", "JP20", "JP20"])

    def test_unlike_parts_keep_the_designators_they_have(self):
        # A wider one, and one with four pins.
        first = self._part("JP8", 60.0, 40.0)
        other = self._part("JP9", 60.0, 46.6)
        wide = (
            body_fill_lines(60.0, 46.6, 68.1, 49.0)
            + [altium_line("#000000", 60.0, 47.8, 54.9, 47.8),
               altium_line("#000000", 68.1, 47.8, 73.2, 47.8)],
            [{"x0": 60.0, "y0": 46.6, "x1": 68.1, "y1": 49.0,
              "color": "#800000", "fill": None, "width": 0.042}],
            other[2],
        )
        four = (other[0] + [altium_line("#000000", x, 46.6, x, 45.0)
                            for x in (61.5, 64.5)], *other[1:])
        for part in (wide, four):
            self.assertEqual(self._decoded([first, part]), ["JP8", "JP8"])

    def test_bodies_of_one_part_share_its_designator(self):
        for place, at in (("below", (0.0, 6.6)), ("below", (18.0, 0.0)),
                          ("above", (0.0, 6.6)), ("right", (8.2, 0.0))):
            with self.subTest(place=place, at=at):
                one = self._part("K4", 60.0, 40.0, place)
                two = self._part(None, 60.0 + at[0], 40.0 + at[1], place)
                self.assertEqual(self._decoded([one, two]), ["K4", "K4"])
                # Beside like parts of one body and of two.
                three = self._part("K5", 130.0, 40.0, place)
                self.assertEqual(self._decoded([one, two, three]),
                                 ["K4", "K4", "K5"])
                four = self._part(None, 130.0 + at[0], 40.0 + at[1], place)
                self.assertEqual(self._decoded([one, two, three, four]),
                                 ["K4", "K4", "K5", "K5"])

    def test_bodies_of_one_part_in_a_column_share_its_designator(self):
        parts = [
            self._part(name, 60.0, y, "above", 0.8)
            for name, y in (("K3", 40.0), ("K4", 48.0), (None, 52.0),
                            ("K5", 60.0), ("K6", 68.0))
        ]
        self.assertEqual(self._decoded(parts),
                         ["K3", "K4", "K4", "K5", "K6"])

    def test_bodies_spaced_as_the_parts_share_a_designator(self):
        # The second body of K4 is where a part of its own would be.
        parts = self._parts(["K4", None, "K5", "K6"], "right", 8.7, 1.5)
        self.assertEqual(self._decoded(parts), ["K4", "K4", "K5", "K6"])

    def test_body_below_a_row_shares_a_designator_of_the_row(self):
        # The designators of the row are nearer to the next ones.
        parts = self._parts(["K3", "K4", "K5", "K6"], "right", 8.7, 2.0)
        parts.append(self._part(None, 70.0, 58.0, "right"))
        self.assertEqual(self._decoded(parts),
                         ["K3", "K4", "K5", "K6", "K4"])

    def test_bodies_of_one_part_leave_a_diode_its_designator(self):
        # D5 is printed above a diode below them.
        one = self._part("D4", 60.0, 40.0)
        two = self._part(None, 60.0, 46.6)
        diode = self._diode("D5", 62.0, 56.0, 62.0, 53.4)
        self.assertEqual(self._decoded([one, two, diode]),
                         ["D4", "D4", "D5"])

    def test_designator_of_another_kind_of_body_is_not_free(self):
        # A four-pin body below the column has the last designator.
        parts = [*self._parts(["JP8", "JP9", "JP10"]),
                 self._block(None, 58.0, 59.5)]
        self.assertEqual(self._decoded(parts),
                         ["JP8", "JP8", "JP9", "JP10"])

    def test_body_that_lacks_a_designator_leaves_the_column_its_last(self):
        # The four-pin body below has that of a resistor, which cannot be
        # its own; the last one of the column is the next one at hand.
        names = ["JP8", "JP9", "JP10"]
        block = self._block("R5", 58.0, 60.5, 60.0, 60.7)
        block[2][0]["x1"] = 62.6
        self.assertEqual(self._decoded([*self._parts(names), block])[:3],
                         names)

    def test_pinless_box_has_no_designator_of_the_column(self):
        names = ["JP8", "JP9", "JP10"]
        lines, rectangles, _texts = self._block(None, 58.0, 59.5)
        lines = [line for line in lines if line["color"] != "#000000"]
        self.assertEqual(
            self._decoded(self._parts(names), (lines, rectangles, [])), names
        )

    def _companions(self, xs):
        """A resistor above each part of a row, its designator below it."""
        return [
            self._resistor(f"R{5 + index}", x - 6.5, 26.0, x - 5.0, 34.0,
                           standing=True)
            for index, x in enumerate(xs)
        ]

    def test_companions_have_designators_in_one_place_too(self):
        # One part has no designator and took that of its companion.  The
        # others keep their own.
        for missing in range(4):
            names = ["JP18", "JP19", "JP20", "JP21"]
            names[missing] = None
            parts = self._parts(names, "right", 14.0, 1.5)
            others = self._companions((60.0, 74.0, 88.0, 102.0))
            names[missing] = f"R{5 + missing}"
            with self.subTest(missing=missing):
                self.assertEqual(
                    self._decoded([*parts, *others])[:4], names
                )

    def test_designator_of_a_companion_is_left_to_it(self):
        # Two of three parts took those of their companions.
        parts = self._parts([None, "JP19", None], "right", 14.0, 1.5)
        others = self._companions((60.0, 74.0, 88.0))
        self.assertEqual(self._decoded([*parts, *others]),
                         ["R5", "JP19", "R7", None, "R6", None])

    def test_two_parts_and_their_companions(self):
        # The first part took the designator of the other one's companion.
        parts = self._parts([None, "JP19"], "right", 14.0, 1.5)
        others = self._companions((57.5, 71.5))
        self.assertEqual(self._decoded([*parts, *others])[:2],
                         ["R6", "JP19"])

    def test_two_bodies_of_one_part_and_their_companions(self):
        # The third part took the designator of its companion.
        parts = self._parts([None] * 3, "right", 14.0)
        parts[0][2].append(altium_text("JP19", 66.2, 38.9, 70.1, 41.2,
                                       "#000080"))
        others = self._companions((60.0, 74.0, 88.0))
        self.assertEqual(self._decoded([*parts, *others])[:3],
                         ["JP19", "JP19", "R7"])

    def test_row_beside_another_body(self):
        # Its designator is nearer to the first part of the row, which is
        # the only one that took another's or took the next one's, too.
        for names, pitch in ((["JP18", "JP19", "JP20"], 14.0),
                             (["JP18", "JP19"], 8.7)):
            with self.subTest(names=names):
                parts = self._parts(names, "right", pitch, 1.5)
                block = self._block("U5", 44.0, 42.0, 56.5, 38.0)
                block[2][0]["x1"] = 58.9
                with mock.patch.object(
                    pdf2kicad, "_repair_neighbour_references"
                ):
                    before = self._decoded([*parts, block])
                self.assertEqual([before[0], before[-1]], ["U5", "U5"])
                self.assertEqual(self._decoded([*parts, block]),
                                 [*names, "U5"])


class CaptureLikeBodyDesignatorTests(unittest.TestCase):
    """Like parts in a column or row of a Capture sheet (Pdf2KiCad-8hi)."""

    G = 2.54

    @staticmethod
    def _text(value, x, y, **extra):
        return {"text": value, "x": x, "y": y, "x1": x + 1.1 * len(value),
                "y1": y + 1.9, "size": 1.7, "angle": 0, "color": "#000000",
                **extra}

    def _box(self, x0, y0, x1, y1, pins, strokes=False):
        """A body with pins, each given by its side and offset."""
        lines = [
            line(pdf2kicad.PIN_COLOR, *{
                "left": (x0, y0 + offset, x0 - self.G, y0 + offset),
                "right": (x1, y0 + offset, x1 + self.G, y0 + offset),
                "top": (x0 + offset, y0, x0 + offset, y0 - self.G),
                "bottom": (x0 + offset, y1, x0 + offset, y1 + self.G),
            }[side])
            for side, offset in pins
        ]
        if not strokes:
            return lines, [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                            "color": pdf2kicad.BODY_COLOR, "fill": None,
                            "width": 0.2}]
        return lines + [
            line(pdf2kicad.BODY_COLOR, *stroke)
            for stroke in ((x0, y0, x1, y0), (x1, y0, x1, y1),
                           (x1, y1, x0, y1), (x0, y1, x0, y0))
        ], []

    def _part(self, reference, x, y, place="below", gap=0.9, **box):
        """A body with a pin at either end: lines, rectangles, texts."""
        lying = place in ("below", "above")
        width, height = (3 * self.G, self.G) if lying else (self.G, 3 * self.G)
        lines, rectangles = self._box(
            x, y, x + width, y + height,
            [(side, self.G / 2)
             for side in (("left", "right") if lying else ("top", "bottom"))],
            **box,
        )
        size = 1.1 * len(reference or "")
        at = {
            "below": (x, y + height + gap),
            "above": (x, y - gap - 1.9),
            "right": (x + width + gap, y + self.G),
            "left": (x - gap - size, y + self.G),
        }[place]
        return (lines, rectangles,
                [self._text(reference, *at)] if reference else [])

    def _parts(self, references, place="below", pitch=None, gap=0.9, **box):
        """Like parts one after the other; None is one without a name."""
        lying = place in ("below", "above")
        pitch = pitch or (7.62 if lying else 10.16)
        return [
            self._part(reference, 60.0 + (0.0 if lying else pitch * index),
                       40.0 + (pitch * index if lying else 0.0), place, gap,
                       **box)
            for index, reference in enumerate(references)
        ]

    def _resistor(self, reference, x, y, text_x, text_y):
        """A standing resistor, drawn in strokes, and its designator."""
        points = [(x, y + 2.5), (x + 0.8, y + 3.2), (x - 0.8, y + 4.5),
                  (x + 0.8, y + 5.8), (x - 0.8, y + 7.0), (x, y + 7.6)]
        return [
            line(pdf2kicad.PIN_COLOR, x, y, x, y + 2.5),
            line(pdf2kicad.PIN_COLOR, x, y + 7.6, x, y + 10.1),
            *(line(pdf2kicad.BODY_COLOR, *start, *end)
              for start, end in zip(points, points[1:])),
        ], [], [self._text(reference, text_x, text_y)]

    @staticmethod
    def _semantic(parts, *others):
        page = copy.deepcopy({
            "width": 297.0, "height": 210.0, "curves": [],
            "lines": [line for part in (*parts, *others) for line in part[0]],
            "rectangles": [box for part in (*parts, *others)
                           for box in part[1]],
            "texts": [text for part in (*parts, *others) for text in part[2]],
        })
        page["decoded"] = pdf_dump.decode_page(page)
        return pdf2kicad.decode_page(page)

    @staticmethod
    def _components(semantic, parts):
        """The component of each part, by where its pins end."""
        found = []
        for part in parts:
            ends = {(round(stroke["x2"], 2), round(stroke["y2"], 2))
                    for stroke in part[0]
                    if stroke["color"] == pdf2kicad.PIN_COLOR}
            found.append(next((
                component for component in semantic["components"]
                if ends & {(round(pin["hot"]["x"], 2),
                            round(pin["hot"]["y"], 2))
                           for pin in component["pins"]}
            ), None))
        return found

    def _decoded(self, parts, *others):
        return [
            component and component["reference"]
            for component in self._components(
                self._semantic(parts, *others), parts
            )
        ]

    def test_each_has_its_own_designator(self):
        names = ["JSW8", "JSW9", "JSW10", "JSW11"]
        for place, pitch, gap in (("below", 7.62, 0.9), ("above", 10.16, 4.2),
                                  ("right", 10.16, 1.3), ("left", 10.16, 1.3)):
            for count in (2, 3, 4):
                for strokes in (False, True):
                    with self.subTest(place=place, count=count,
                                      strokes=strokes):
                        self.assertEqual(
                            self._decoded(self._parts(
                                names[:count], place, pitch, gap,
                                strokes=strokes,
                            )),
                            names[:count],
                        )

    def test_rotated_designators(self):
        # Reading up, between the bodies of a row, nearer to the next one.
        parts = self._parts(["JSW8", "JSW9", "JSW10"], "right", 7.62)
        for _lines, (box,), (text,) in parts:
            size = text["x1"] - text["x"]
            text.update(x=box["x1"] + 1.8, x1=box["x1"] + 3.7,
                        y=box["y1"] - size, y1=box["y1"], angle=90)
        self.assertEqual(self._decoded(parts), ["JSW8", "JSW9", "JSW10"])

    def test_printed_small(self):
        # An A1 sheet on A4.
        names = [f"JSW{index}" for index in range(8, 20)]
        parts = self._parts(names)
        for lines, boxes, texts in parts:
            for shape in (*lines, *boxes, *texts):
                for key in ("x", "y", "x0", "y0", "x1", "y1", "x2", "y2"):
                    if key in shape:
                        shape[key] = round(0.85 * shape[key], 3)
        self.assertEqual(self._decoded(parts), names)

    def test_values_go_with_the_designators(self):
        names = ["JSW8", "JSW9", "JSW10"]
        values = ["HDR-21P", "HDR-34P", "HDR-55P"]
        parts = self._parts(names, pitch=8.5)
        for (_lines, _boxes, texts), value in zip(parts, values):
            texts.append(self._text(value, texts[0]["x"], texts[0]["y1"]))
        components = self._components(self._semantic(parts), parts)
        self.assertEqual(
            [(part["reference"], part["value"]) for part in components],
            list(zip(names, values)),
        )

    def test_every_designator_is_consumed(self):
        names = ["JSW8", "JSW9", "JSW10"]
        semantic = self._semantic(self._parts(names))
        self.assertEqual(
            sorted((part["reference"], part["reference_text"]["text"],
                    len(part["pins"])) for part in semantic["components"]),
            [("JSW10", "JSW10", 2), ("JSW8", "JSW8", 2), ("JSW9", "JSW9", 2)],
        )
        self.assertLessEqual(set(names),
                             {key[0] for key in semantic["consumed_texts"]})

    def test_pins_are_not_numbered_with_the_designator(self):
        # They have no printed numbers, and the designator is left of the
        # lower pin.
        names = ["F2", "F3", "F4"]
        parts = []
        for index, name in enumerate(names):
            y = 40.0 + 13.97 * index
            lines, rectangles, _texts = self._part(None, 60.0, y, "right")
            parts.append((lines, rectangles,
                          [self._text(name, 58.8, y + 7.9)]))
        components = self._components(self._semantic(parts), parts)
        self.assertEqual(
            [(part["reference"],
              sorted((pin["number"], pin.get("number_text"))
                     for pin in part["pins"]))
             for part in components],
            [(name, [("1", None), ("2", None)]) for name in names],
        )

    def test_sections_of_one_part(self):
        names = ["U4A", "U4B", "U4C"]
        semantic = self._semantic(self._parts(names))
        self.assertEqual(
            sorted(part["reference"] for part in semantic["components"]),
            names,
        )
        groups = pdf2kicad.detect_multi_units([semantic])
        self.assertEqual(
            [member["unit"] for member in groups["U4"]], [1, 2, 3]
        )

    def test_sections_that_repeat_the_designator(self):
        names = ["U4", "U4", "U5", "U5"]
        self.assertEqual(self._decoded(self._parts(names)), names)

    def test_boxes_of_one_part_share_its_designator(self):
        # Connectors drawn as a box for each pin, with the designator above
        # the first one.
        parts = []
        for index in range(9):
            y = 40.0 + 2.54 * (index + 4 * (index // 3))
            lines, rectangles = self._box(60.0, y, 62.54, y + 2.54,
                                          [("left", 1.27)])
            texts = [] if index % 3 else [
                self._text(f"J{4 + index // 3}", 60.0, y - 2.4)
            ]
            parts.append((lines, rectangles, texts))
        self.assertEqual(self._decoded(parts),
                         ["J4"] * 3 + ["J5"] * 3 + ["J6"] * 3)

    def test_bodies_of_one_part_share_its_designator(self):
        for place, at in (("below", (0.0, 7.62)), ("above", (0.0, 7.62)),
                          ("right", (10.16, 0.0))):
            with self.subTest(place=place):
                one = self._part("U4", 60.0, 40.0, place)
                two = self._part(None, 60.0 + at[0], 40.0 + at[1], place)
                three = self._part("U5", 130.0, 40.0, place)
                self.assertEqual(self._decoded([one, two, three]),
                                 ["U4", "U4", "U5"])

    def test_pin_numbers_like_designators_are_not_taken(self):
        # Two boxes of one part, whose pins are numbered as the balls of a
        # package are.
        parts = []
        for x, number in ((60.0, "U7"), (77.8, "U9")):
            lines, rectangles = self._box(x, 40.0, x + 12.7, 52.7,
                                          [("left", 10.2), ("right", 10.2)])
            parts.append((lines, rectangles,
                          [self._text(number, x - 2.4, 48.0)]))
        parts[0][2].append(self._text("U4", 70.5, 37.5))
        self.assertEqual(self._decoded(parts), ["U4", "U4"])

    def test_one_without_a_designator(self):
        # The others are right, or as they were.
        names = ["JSW8", "JSW9", "JSW10", "JSW11", "JSW12"]
        for missing in range(5):
            with self.subTest(missing=missing):
                parts = self._parts([
                    None if index == missing else name
                    for index, name in enumerate(names)
                ])
                found = self._decoded(parts)
                with mock.patch.object(
                    pdf2kicad, "_repair_neighbour_references"
                ):
                    before = self._decoded(parts)
                self.assertEqual(found[missing + 1:], names[missing + 1:])
                self.assertEqual(found[:missing + 1], before[:missing + 1])

    def test_row_beside_a_resistor(self):
        # Its designator is nearer to the first part of the row.
        names = ["JSW18", "JSW19", "JSW20"]
        parts = self._parts(names, "right", 10.16, 1.3)
        resistor = self._resistor("R5", 55.0, 40.0, 56.2, 41.6)
        self.assertEqual(self._decoded([*parts, resistor]), [*names, "R5"])

    def test_companions_have_designators_in_one_place_too(self):
        # A resistor above each part of a row, its designator below it.  One
        # part has no designator and took that of its resistor.  The others
        # keep their own.
        for missing in range(4):
            names = ["JSW18", "JSW19", "JSW20", "JSW21"]
            names[missing] = None
            parts = self._parts(names, "right", 13.5)
            others = [
                self._resistor(f"R{5 + index}", x - 5.5, 24.0, x - 4.5, 35.0)
                for index, x in enumerate((60.0, 73.5, 87.0, 100.5))
            ]
            names[missing] = f"R{5 + missing}"
            with self.subTest(missing=missing):
                self.assertEqual(
                    self._decoded([*parts, *others])[:4], names
                )


class AltiumPinLabelTests(unittest.TestCase):
    NAMES = ("C3A", "C3B", "VIO", "D4", "D5", "NRST")

    @staticmethod
    def _module(reference, names=NAMES, x0=150.0, y0=40.0):
        # A display module drawn as one Altium part: pins on the left,
        # numbers above the stubs, and the pin names inside the body in
        # black Times New Roman, several of them shaped like designators.
        # The navy designator sits below the body, further from its top
        # edge than the first pin names.  A wire leaves the first pin.
        x1, y1 = x0 + 11.4, y0 + 2.54 * (len(names) + 1)
        lines = body_fill_lines(x0, y0, x1, y1) + [
            altium_line("#000080", x0 - 12.0, y0 + 2.54, x0 - 5.1,
                        y0 + 2.54),
        ]
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": "#800000", "fill": None, "width": 0.042}]
        texts = [altium_text(reference, x0, y1 + 0.4, x0 + 3.4, y1 + 2.7,
                             "#000080")]
        for index, name in enumerate(names):
            row = y0 + 2.54 * (index + 1)
            lines.append(altium_line("#000000", x0 - 5.1, row, x0, row))
            texts.append(altium_text(str(index + 1), x0 - 3.0, row - 2.3,
                                     x0 - 1.7, row, "#000000"))
            texts.append(altium_text(name, x0 + 1.8, row - 1.0,
                                     x0 + 1.8 + 1.3 * len(name), row + 1.3,
                                     "#000000"))
        return lines, rectangles, texts

    def test_designator_shaped_pin_labels_stay_text(self):
        # The pin names C3A, C3B, D4 and D5 were read as designators: the
        # module took one of them as its own and the others became parts
        # without pins (Pdf2KiCad-8k5).
        lines, rectangles, texts = self._module("J6")
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))
        self.assertEqual(
            [(c["reference"], len(c["pins"]))
             for c in semantic["components"]],
            [("J6", 6)],
        )
        self.assertEqual(
            sorted(int(p["number"])
                   for p in semantic["components"][0]["pins"]),
            [1, 2, 3, 4, 5, 6],
        )
        for label in texts:
            if label["text"] in self.NAMES:
                self.assertNotIn(pdf2kicad._text_key(label),
                                 semantic["consumed_texts"], label["text"])

    def test_capacitor_beside_the_module_keeps_its_designator(self):
        # A decoupling capacitor above and left of the module.  Its navy
        # designator is nearer the module's top edge than the module's
        # own, so the module takes it first, cannot keep a C designator
        # with six pins, and must then fall back on its own designator,
        # not on a pin name inside its body.
        lines, rectangles, texts = self._module("J6")
        row, left, right = 37.0, 144.0, 145.05
        lines += [
            altium_line("#000000", left, row, left - 2.0, row),
            altium_line("#000000", right, row, right + 2.0, row),
            altium_line("#0000ff", left, row - 1.0, left, row + 1.0),
            altium_line("#0000ff", right, row - 1.0, right, row + 1.0),
        ]
        texts += [
            altium_text("C8", 143.0, 33.0, 146.0, 35.28, "#000080"),
            altium_text("1uF", 138.0, 33.0, 141.5, 35.28, "#000080"),
        ]
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))
        self.assertEqual(
            sorted((c["reference"], len(c["pins"]))
                   for c in semantic["components"]),
            [("C8", 2), ("J6", 6)],
        )

    def test_navy_designator_inside_the_body_still_names_the_part(self):
        # Only a text printed black inside a body is a pin name; a
        # designator moved inside the body is still printed navy.
        lines, rectangles, texts = self._module("J6")
        texts[0] = altium_text("J6", 156.0, 40.3, 159.4, 42.0, "#000080")
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))
        self.assertEqual(
            [(c["reference"], len(c["pins"]))
             for c in semantic["components"]],
            [("J6", 6)],
        )


class AltiumConnectorDesignatorTests(unittest.TestCase):
    ROWS = 4
    NUMBERS = sorted([f"A{row}" for row in range(1, ROWS + 1)]
                     + [f"B{row + 8}" for row in range(1, ROWS + 1)])

    @classmethod
    def _connector(cls, reference, x0=80.0, y0=60.0):
        # A USB-C receptacle: contacts A1.. down the left side and B12..
        # down the right one, each number in black Times New Roman on its
        # pin stub, the pin names inside the body.  The navy designator
        # stands on the top edge, the navy part number under the bottom
        # right corner.  B12 is nearer the top edge than the designator.
        x1, y1 = x0 + 22.8, y0 + 2.54 * (cls.ROWS + 1)
        lines = body_fill_lines(x0, y0, x1, y1)
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": "#800000", "fill": None, "width": 0.042}]
        texts = [
            altium_text(reference, x0, y0 - 2.3, x0 + 1.4 * len(reference),
                        y0, "#000080"),
            altium_text("MJ-4TC", x1 - 4.0, y1 + 0.4, x1 + 5.0, y1 + 2.7,
                        "#000080"),
        ]
        for index in range(cls.ROWS):
            row = y0 + 2.54 * (index + 1)
            left, right = f"A{index + 1}", f"B{12 - index}"
            lines += [
                altium_line("#000000", x0 - 7.6, row, x0, row),
                altium_line("#000000", x1, row, x1 + 7.6, row),
            ]
            texts += [
                altium_text(left, x0 - 4.8, row - 2.25, x0 - 2.0, row + 0.03,
                            "#000000"),
                altium_text(right, x1 + 2.1, row - 2.25,
                            x1 + 2.1 + 1.3 * len(right), row + 0.03,
                            "#000000"),
                altium_text("DP", x0 + 1.8, row - 1.0, x0 + 4.8, row + 1.3,
                            "#000000"),
                altium_text("DN", x1 - 4.8, row - 1.0, x1 - 1.8, row + 1.3,
                            "#000000"),
            ]
        # A wire leaves the first left contact.
        lines.append(altium_line("#000080", x0 - 20.0, y0 + 2.54, x0 - 7.6,
                                 y0 + 2.54))
        return lines, rectangles, texts

    @classmethod
    def _decode(cls, reference, extra_lines=(), extra_texts=()):
        lines, rectangles, texts = cls._connector(reference)
        return decode_altium_page(altium_page(
            lines=lines + list(extra_lines), rectangles=rectangles,
            texts=texts + list(extra_texts),
        ))

    def test_usb_connector_takes_its_own_designator_and_value(self):
        # Pdf2KiCad-2gk: the contact number B12 named the connector.
        (connector,) = self._decode("USB4")["components"]
        self.assertEqual(
            (connector["reference"], connector["value"]), ("USB4", "MJ-4TC")
        )
        self.assertEqual(
            sorted(pin["number"] for pin in connector["pins"]), self.NUMBERS
        )

    def test_pin_number_never_names_a_part(self):
        # A connector whose designator has an unknown prefix: no contact
        # number may stand in for it, nor become a part of its own.
        semantic = self._decode("QZX4")
        self.assertEqual([c["reference"] for c in semantic["components"]],
                         [])

    def test_pin_number_never_replaces_an_impossible_designator(self):
        # A resistor's designator, the nearest to the connector's top edge,
        # cannot name a part of eight pins.
        semantic = self._decode("QZX4", extra_texts=[
            altium_text("R61", 88.0, 56.0, 91.0, 58.3, "#000080"),
        ])
        self.assertNotIn(
            "B", {c["reference"][0] for c in semantic["components"]}
        )

    def test_usb_designator_replaces_an_impossible_one(self):
        # The same, with the connector's own designator to fall back on.
        row, art = 56.5, "#0000ff"
        corners = [(87.0, 56.0), (87.0, 57.0), (84.4, 57.0), (84.4, 56.0),
                   (87.0, 56.0)]
        semantic = self._decode("USB4", extra_lines=[
            altium_line("#000000", 84.4, row, 81.8, row),
            altium_line("#000000", 87.0, row, 89.6, row),
            *(altium_line(art, *start, *end)
              for start, end in zip(corners, corners[1:])),
        ], extra_texts=[
            altium_text("R61", 88.0, 57.9, 91.0, 60.2, "#000080"),
        ])
        self.assertEqual(
            [(c["reference"], len(c["pins"]))
             for c in semantic["components"]],
            [("R61", 2), ("USB4", 8)],
        )

    def test_designator_printed_over_a_pin_stub_still_names_its_part(self):
        # A resistor's designator stands on its left pin just as a pin
        # number does, but is printed navy.
        row, art = 100.0, "#0000ff"
        corners = [(60.0, 99.5), (62.6, 99.5), (62.6, 100.5), (60.0, 100.5),
                   (60.0, 99.5)]
        semantic = self._decode("USB4", extra_lines=[
            altium_line("#000000", 60.0, row, 57.4, row),
            altium_line("#000000", 62.6, row, 65.2, row),
            *(altium_line(art, *start, *end)
              for start, end in zip(corners, corners[1:])),
        ], extra_texts=[
            altium_text("R8", 57.6, 97.77, 59.9, 100.03, "#000080"),
        ])
        self.assertEqual(
            [(c["reference"], len(c["pins"]))
             for c in semantic["components"]],
            [("R8", 2), ("USB4", 8)],
        )

    def test_black_designator_beside_the_pins_still_names_the_part(self):
        # A sheet whose designators were made black: one standing on the
        # body, not on a pin stub, is not taken for a pin number even where
        # the first pin below it prints none.
        lines, rectangles, texts = self._connector("J4")
        texts[0] = altium_text("J4", 80.0, 58.5, 82.8, 60.8, "#000000")
        texts = [text for text in texts if text["text"] != "A1"]
        (connector,) = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))["components"]
        self.assertEqual(connector["reference"], "J4")

    def test_usb_net_label_stays_a_label(self):
        semantic = self._decode(
            "J4",
            extra_lines=[altium_line("#000080", 30.0, 100.0, 45.0, 100.0)],
            extra_texts=[altium_text("USB2", 31.0, 97.8, 37.0, 100.03,
                                     "#800000")],
        )
        self.assertEqual([c["reference"] for c in semantic["components"]],
                         ["J4"])
        self.assertEqual([label["name"]
                          for label in semantic["global_labels"]], ["USB2"])

    def test_usb_pin_name_stays_text(self):
        lines, rectangles, texts = self._connector("J4")
        for text in texts:
            if text["text"] == "DP":
                text["text"] = "USB3"
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts
        ))
        self.assertEqual([c["reference"] for c in semantic["components"]],
                         ["J4"])

    def test_usb_note_away_from_the_body_does_not_name_it(self):
        semantic = self._decode("QZX4", extra_texts=[
            altium_text("USB2", 112.0, 50.0, 118.0, 52.3, "#000080"),
        ])
        self.assertEqual(semantic["components"], [])

    def test_usb_note_is_not_a_part(self):
        # Navy notes naming an interface, one fused with the next word.
        semantic = self._decode("J4", extra_texts=[
            altium_text("USB2", 150.0, 120.0, 156.0, 122.3, "#000080"),
            altium_text("USB3 hub", 150.0, 130.0, 160.0, 132.3, "#000080"),
        ])
        self.assertEqual([c["reference"] for c in semantic["components"]],
                         ["J4"])


class AltiumComponentMarkerTests(unittest.TestCase):
    """Altium prints an invisible "CO" + designator over each designator."""

    @staticmethod
    def _controller(reference="MCX2", marker=True, x0=100.0, y0=60.0):
        # A controller whose designator has a prefix no list knows, printed
        # below the bottom left corner, and its marker.
        x1, y1 = x0 + 30.0, y0 + 10.16
        lines = body_fill_lines(x0, y0, x1, y1)
        texts = [altium_text(reference, x0, y1 + 0.4,
                             x0 + 1.4 * len(reference), y1 + 2.7, "#000080")]
        for index in range(3):
            row = y0 + 2.54 * (index + 1)
            lines += [
                altium_line("#000000", x0 - 5.1, row, x0, row),
                altium_line("#000000", x1, row, x1 + 5.1, row),
            ]
            texts += [
                altium_text(str(index + 1), x0 - 3.0, row - 2.25, x0 - 1.7,
                            row + 0.03, "#000000"),
                altium_text(str(6 - index), x1 + 1.7, row - 2.25, x1 + 3.0,
                            row + 0.03, "#000000"),
            ]
        lines.append(altium_line("#000080", x0 - 20.0, y0 + 2.54, x0 - 5.1,
                                 y0 + 2.54))
        markers = [{"text": reference, "x": x0 - 0.1, "y": y1 - 0.6,
                    "x1": x0 + 1.5 * len(reference), "y1": y1 + 2.5}]
        return altium_page(
            lines=lines, texts=texts,
            rectangles=[{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                         "color": "#800000", "fill": None, "width": 0.042}],
            **({"component_markers": markers} if marker else {}),
        )

    @staticmethod
    def _parts(page):
        return [(c["reference"], len(c["pins"]))
                for c in decode_altium_page(page)["components"]]

    def test_marked_designator_names_a_part_whatever_its_prefix(self):
        # Pdf2KiCad-2gk: the controller decoded with no designator and was
        # left out.
        self.assertEqual(self._parts(self._controller()), [("MCX2", 6)])

    def test_unmarked_text_with_an_unknown_prefix_names_no_part(self):
        self.assertEqual(self._parts(self._controller(marker=False)), [])

    def test_marker_names_only_the_text_it_lies_over(self):
        # The marker of a part of that name lies elsewhere on the sheet.
        for axis in ("x", "y"):
            page = self._controller()
            page["component_markers"][0][axis] += 30.0
            page["component_markers"][0][axis + "1"] += 30.0
            self.assertEqual(self._parts(page), [], axis)

    def test_marker_names_only_a_text_it_spells(self):
        page = self._controller()
        page["component_markers"][0]["text"] = "MCX21"
        self.assertEqual(self._parts(page), [])

    def test_part_named_like_a_pin_number_leaves_the_number_alone(self):
        # A part A1 elsewhere on the sheet; the controller's top right pin
        # is numbered A1 too.
        page = self._controller()
        for text in page["texts"]:
            if text["text"] == "6":
                text["text"] = "A1"
        page["texts"].append(
            altium_text("A1", 200.0, 50.0, 203.0, 52.3, "#000080")
        )
        page["component_markers"].append(
            {"text": "A1", "x": 199.9, "y": 49.2, "x1": 203.3, "y1": 52.0}
        )
        (controller,) = decode_altium_page(page)["components"]
        self.assertEqual(controller["reference"], "MCX2")
        self.assertIn("A1", [pin["number"] for pin in controller["pins"]])

    def test_marked_name_without_a_number_is_no_designator(self):
        self.assertEqual(self._parts(self._controller("MARK")), [])

    def test_marked_part_takes_the_value_below_its_body(self):
        # Two overlay boxes one above the other: the value under the upper
        # one is nearer the lower one's designator than its own value is.
        lines, rectangles, texts, markers = [], [], [], []
        for reference, value, y0 in (("MECH3", "PLATE UPPER", 60.0),
                                     ("ART2", "PLATE LOWER", 74.0)):
            x0, x1, y1 = 100.0, 132.0, y0 + 7.6
            lines += body_fill_lines(x0, y0, x1, y1)
            rectangles.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                               "color": "#800000", "fill": None,
                               "width": 0.042})
            texts += [
                altium_text(reference, x0, y0 - 2.3, x0 + 7.0, y0,
                            "#000080"),
                altium_text(value, x0, y1 + 0.3, x0 + 16.0, y1 + 2.6,
                            "#000080"),
            ]
            markers.append({"text": reference, "x": x0 - 0.1,
                            "y": y0 - 3.0, "x1": x0 + 7.5, "y1": y0 - 0.1})
        semantic = decode_altium_page(altium_page(
            lines=lines, rectangles=rectangles, texts=texts,
            component_markers=markers,
        ))
        self.assertEqual(
            {c["reference"]: c["value"]
             for c in semantic["components"]}["ART2"],
            "PLATE LOWER",
        )

    def test_marked_part_takes_the_value_on_its_designators_row(self):
        page = self._controller()
        page["texts"].append(
            altium_text("PLX-77", 109.0, 70.56, 118.0, 72.86, "#000080")
        )
        (controller,) = decode_altium_page(page)["components"]
        self.assertEqual(controller["value"], "PLX-77")

    def test_second_line_below_a_marked_body_is_not_its_value(self):
        # The first line, a part number in a colour of its own, is not
        # recognized; the second is the package.
        page = self._controller()
        page["texts"] += [
            altium_text("PLX-77", 116.0, 70.56, 125.0, 72.86, "#0000ff"),
            altium_text("QFX24", 116.0, 73.1, 125.0, 75.4, "#000080"),
        ]
        (controller,) = decode_altium_page(page)["components"]
        self.assertEqual(controller["value"], "MCX")

    def test_marked_designator_is_not_a_value(self):
        # The designator of another part stands under a header, where a
        # header's value is printed.
        lines, rectangles, texts = altium_header("J2", "Header 1x5")
        texts[-1] = altium_text("MCX2", 80.0, 113.0, 85.5, 115.3, "#000080")
        page = altium_page(
            lines=lines, rectangles=rectangles, texts=texts,
            component_markers=[{"text": "MCX2", "x": 79.9, "y": 112.2,
                                "x1": 86.0, "y1": 115.0}],
        )
        self.assertEqual(
            [c["value"] for c in decode_altium_page(page)["components"]
             if c["reference"] == "J2"],
            ["J"],
        )

    def test_markers_are_read_from_the_page(self):
        mm = 72 / 25.4
        page = fitz.open().new_page(width=297 * mm, height=210 * mm)
        page.insert_text((100 * mm, 60 * mm), "MCX2", fontname="tiro",
                         fontsize=2.28 * mm, color=(0, 0, 0.502))
        for value, y in (("COMCX2 ", 60.0), ("PIMCX201 ", 70.0)):
            page.insert_text((100 * mm, y * mm), value, fontname="cour",
                             fontsize=3 * mm, render_mode=3)
        dumped = pdf_dump.dump_page(page, raw=False, flavor="altium")
        self.assertEqual([text["text"] for text in dumped["texts"]],
                         ["MCX2"])
        self.assertEqual(
            [marker["text"] for marker in dumped["component_markers"]],
            ["MCX2"],
        )
        self.assertTrue(pdf_dump.is_reference_text(
            dumped["texts"][0], "altium", at_body=True
        ))
        # Other tools print no such markers.
        self.assertNotIn("component_markers",
                         pdf_dump.dump_page(page, raw=False))


class AltiumTallBodyTests(unittest.TestCase):
    @staticmethod
    def _tall_part(designator, x0=100.0, y0=40.0, height=76.2):
        # A controller on a tall body with six pins on its left side; the
        # designator text is given by the test.
        x1, y1 = x0 + 30.0, y0 + height
        lines = body_fill_lines(x0, y0, x1, y1)
        texts = [designator]
        for index in range(6):
            row = y0 + 2.54 * (index + 1)
            lines.append(altium_line("#000000", x0 - 5.1, row, x0, row))
            texts.append(altium_text(str(index + 1), x0 - 3.0, row - 2.25,
                                     x0 - 1.7, row + 0.03, "#000000"))
        rectangles = [{"x0": x0, "y0": y0, "x1": x1, "y1": y1,
                       "color": "#800000", "fill": None, "width": 0.042}]
        return lines, rectangles, texts

    BELOW = altium_text("U7", 100.0, 116.6, 103.0, 118.9, "#000080")
    ABOVE = altium_text("U7", 100.0, 37.7, 103.0, 40.0, "#000080")

    @staticmethod
    def _two_terminal(reference, x, y):
        # A small part, a box with a pin on either side, with its
        # designator above it.
        art = "#0000ff"
        corners = [(x, y - 0.5), (x + 2.6, y - 0.5), (x + 2.6, y + 0.5),
                   (x, y + 0.5), (x, y - 0.5)]
        lines = [
            altium_line("#000000", x, y, x - 2.6, y),
            altium_line("#000000", x + 2.6, y, x + 5.2, y),
            *(altium_line(art, *start, *end)
              for start, end in zip(corners, corners[1:])),
        ]
        return lines, [altium_text(reference, x, y - 2.9, x + 2.4, y - 0.6,
                                   "#000080")]

    def _parts(self, designator, neighbours=()):
        lines, rectangles, texts = self._tall_part(
            copy.deepcopy(designator)
        )
        for extra_lines, extra_texts in neighbours:
            lines += extra_lines
            texts += extra_texts
        return [(c["reference"], len(c["pins"]))
                for c in decode_altium_page(altium_page(
                    lines=lines, rectangles=rectangles, texts=texts,
                ))["components"]]

    def test_designator_above_a_tall_body_names_it(self):
        self.assertEqual(self._parts(self.ABOVE), [("U7", 6)])

    def test_designator_below_a_tall_body_names_it(self):
        # Pdf2KiCad-2gk: the distance to a designator was measured from
        # the top edge alone, so below a tall body it was out of reach.
        self.assertEqual(self._parts(self.BELOW), [("U7", 6)])

    def test_designator_at_a_tall_body_beats_one_near_its_top_edge(self):
        # A diode's designator 12 mm to the right of the top edge is nearer
        # that edge than the body's own designator, but not at the body.
        lines, texts = self._two_terminal("D3", 142.0, 43.0)
        self.assertEqual(self._parts(self.BELOW, [(lines, texts)]),
                         [("D3", 2), ("U7", 6)])

    def test_designator_beside_a_tall_body_does_not_name_it(self):
        # A diode beside the body, 38 mm below its top edge and 5 mm clear
        # of its right side.
        lines, texts = self._two_terminal("D3", 138.0, 80.0)
        self.assertEqual(self._parts(self.BELOW, [(lines, texts)]),
                         [("D3", 2), ("U7", 6)])

    def test_note_deep_inside_a_tall_body_does_not_name_it(self):
        note = altium_text("U9", 110.0, 89.0, 113.0, 91.3, "#000080")
        below = copy.deepcopy(self.BELOW)
        self.assertEqual(self._parts(note, [([], [below])]), [("U7", 6)])

    def test_designator_farther_below_a_tall_body_does_not_name_it(self):
        # The body's own designator has an unknown prefix; a diode stands
        # some way below the body.
        lines, texts = self._two_terminal("D5", 110.0, 124.0)
        self.assertEqual(
            self._parts({**self.BELOW, "text": "QZX7"}, [(lines, texts)]),
            [("D5", 2)],
        )

    def test_designator_below_a_body_stays_with_the_part_it_names(self):
        # The designator of the diode under the body lies nearer the
        # body's bottom edge than the body's own does to the top edge.
        lines, texts = self._two_terminal("D5", 110.0, 119.4)
        above = {**self.ABOVE, "y": 35.0, "y1": 37.3}
        self.assertEqual(self._parts(above, [(lines, texts)]),
                         [("D5", 2), ("U7", 6)])


class AltiumInversionBubbleTests(unittest.TestCase):
    @staticmethod
    def _page(bubble, clearance=0.0):
        # A triangle with two inputs and two outputs.  Each output leaves
        # the triangle through a short body-art line from its slanted edge;
        # with a bubble, the upper output's line starts at an inversion
        # circle instead.  A clearance moves that circle, and the start of
        # the line on it, to the right, off the edge.
        art = "#0000ff"
        left, top, width, height = 50.0, 60.0, 17.78, 20.32
        apex = (left + width, top + height / 2)
        upper, lower = top + 5.08, top + 15.24
        edge = left + width / 2      # the slanted edges at both rows
        inner = edge + 3.81          # the output pins' inner ends
        lines = [
            altium_line(art, left, top + height, *apex),
            altium_line(art, left, top, *apex),
            altium_line(art, left, top + height, left, top),
            altium_line("#000000", left, upper, left - 5.08, upper),
            altium_line("#000000", left, lower, left - 5.08, lower),
            altium_line(art, edge, lower, inner, lower),
            altium_line("#000000", inner, lower, inner + 5.08, lower),
            altium_line(art, edge + 1.82 + clearance if bubble else edge,
                        upper, inner, upper),
            altium_line("#000000", inner, upper, inner + 5.08, upper),
        ]
        curves = (circle_curves(edge + 1.31 + clearance, upper, 0.51, art,
                                "#fff0ff", 0.254)
                  if bubble else [])
        texts = [altium_text("U3A", left - 0.25, top - 2.5, left + 4.2,
                             top - 0.2, "#000080")]
        for number, x, y in (("1", left - 3.0, upper - 2.25),
                             ("2", left - 3.0, lower - 2.25),
                             ("3", inner + 2.0, upper - 2.25),
                             ("4", inner + 2.0, lower - 2.25)):
            texts.append(altium_text(number, x, y, x + 1.3, y + 2.3,
                                     "#000000", font="Arial"))
        return altium_page(lines=lines, curves=curves, texts=texts)

    @classmethod
    def _decode(cls, bubble):
        return decode_altium_page(cls._page(bubble))

    @classmethod
    def _amplifier(cls, bubble):
        return [sorted(pin.get("number") for pin in c["pins"])
                for c in cls._decode(bubble)["components"]]

    def test_output_pin_without_a_bubble_is_kept(self):
        self.assertEqual(self._amplifier(bubble=False),
                         [["1", "2", "3", "4"]])

    def test_output_pin_behind_an_inversion_bubble_is_kept(self):
        self.assertEqual(self._amplifier(bubble=True),
                         [["1", "2", "3", "4"]])

    def test_inverted_output_ends_where_the_plain_one_does(self):
        def ends(bubble):
            (amplifier,) = self._decode(bubble)["components"]
            return {pin["number"]: (pin["hot"]["x"], pin["hot"]["y"])
                    for pin in amplifier["pins"]}

        self.assertEqual(ends(bubble=True), ends(bubble=False))

    def test_bubble_and_inverted_output_strokes_are_consumed(self):
        # The four quarter curves of the bubble, the art line and the pin
        # stroke all belong to the symbol; none is left as graphics.
        semantic = self._decode(bubble=True)
        (amplifier,) = semantic["components"]
        self.assertEqual(amplifier["curve_indexes"], {0, 1, 2, 3})
        self.assertEqual(semantic["semantic_curves"], {0, 1, 2, 3})
        self.assertEqual(semantic["semantic_lines"], set(range(9)))

    def test_circle_clear_of_the_edge_does_not_join_the_body(self):
        # A circle that does not touch the slanted edge is no bubble on it:
        # the art line starting on it, and its pin, stay a cluster apart.
        page = self._page(bubble=True, clearance=1.0)
        pdf_dump.normalize_altium_page(page)
        clusters = pdf2kicad._geometry_clusters(page, set())
        self.assertEqual(
            sorted(len(cluster["pin_lines"]) for cluster in clusters),
            [1, 3],
        )


# A PDF/A re-encoder (3-Heights, TE0725LP schematic) moves every channel of
# the Altium palette by an LSB or two, as observed in that file.
PDFA_SHIFTED_COLORS = {
    "#000080": "#000081",
    "#800000": "#810000",
    "#ffffb0": "#feffb1",
    "#ff0000": "#fe0000",
    "#0000ff": "#0000fe",
    "#4b4b94": "#4c4c95",
    "#bfbfbf": "#c0c0c0",
    "#d0a2a2": "#d1a4a4",
}


def shift_page_colors(page):
    for key in ("lines", "curves", "rectangles", "texts"):
        for primitive in page[key]:
            for field in ("color", "fill"):
                color = primitive.get(field)
                if color in PDFA_SHIFTED_COLORS:
                    primitive[field] = PDFA_SHIFTED_COLORS[color]
    return page


class AltiumShiftedPaletteTests(unittest.TestCase):
    def test_near_palette_colors_snap_to_the_altium_palette(self):
        page = altium_page(
            lines=[
                altium_line("#000081", 10.0, 10.0, 20.0, 10.0),
                altium_line("#0000fe", 30.0, 10.0, 32.0, 12.0),
                altium_line("#d1a4a4", 40.0, 10.0, 42.0, 12.0),
            ],
            rectangles=[{
                "x0": 100.0, "y0": 100.0, "x1": 110.0, "y1": 110.0,
                "color": None, "fill": "#feffb1", "width": 0.0,
            }],
            texts=[
                altium_text("2V5_AUX", 50.0, 50.0, 53.0, 52.3, "#810000"),
                altium_text("R27", 30.0, 30.0, 34.0, 32.3, "#c0c0c0"),
            ],
        )
        pdf_dump.normalize_altium_page(page)
        wire, graphic, dimmed = page["lines"]
        self.assertEqual(wire["color"], pdf_dump.WIRE_COLOR)
        self.assertEqual(graphic["color"], pdf_dump.BODY_COLOR)
        self.assertEqual(dimmed["color"], pdf_dump.ALTIUM_ACCENT_COLOR)
        self.assertEqual(page["rectangles"][0]["color"], pdf_dump.BODY_COLOR)
        net_label, dnp_ref = page["texts"]
        self.assertEqual(net_label["color"], pdf_dump.ALTIUM_ACCENT_COLOR)
        self.assertTrue(dnp_ref["dnp"])

    def test_snapped_color_is_not_a_recoloring(self):
        # Pin-number recovery skips recolored texts; a snapped navy span must
        # decode exactly as the unshifted one would.
        arial_navy = altium_text("13", 250.0, 100.0, 252.0, 102.3, "#000081",
                                 font="Arial")
        page = altium_page(texts=[arial_navy])
        pdf_dump.normalize_altium_page(page)
        self.assertEqual(arial_navy["color"], pdf_dump.ALTIUM_TEXT_COLOR)
        self.assertNotIn("source_color", arial_navy)

    def test_distant_colors_are_left_alone(self):
        sheet_text = altium_text("B15", 50.0, 50.0, 53.0, 52.3, "#00008c",
                                 font="Arial")
        port_line = altium_line("#990000", 10.0, 10.0, 20.0, 10.0)
        page = altium_page(lines=[port_line], texts=[sheet_text])
        pdf_dump.normalize_altium_page(page)
        self.assertEqual(sheet_text["color"], "#00008c")
        self.assertEqual(port_line["color"], "#990000")

    def test_navy_junction_dot_recolors(self):
        page = altium_page(
            curves=junction_dot_curves(85.0, 105.0, color="#000081"),
        )
        pdf_dump.normalize_altium_page(page)
        for curve in page["curves"]:
            self.assertEqual(curve["color"], "#ff0000")
            self.assertEqual(curve["fill"], "#ff0000")

    def test_full_page_decode_survives_pdfa_color_shift(self):
        page = shift_page_colors(AltiumPageDecodeTests._page())
        pdf_dump.normalize_altium_page(page)
        page["decoded"] = pdf_dump.decode_page(page)
        semantic = pdf2kicad.decode_page(page)

        self.assertEqual(
            [component["reference"] for component in semantic["components"]],
            ["U5"],
        )
        self.assertEqual(semantic["components"][0]["value"], "BUF")
        self.assertEqual(len(semantic["wires"]), 3)
        self.assertEqual(semantic["junctions"], [(45.0, 42.5)])
        self.assertEqual(semantic["no_connects"], [(80.1, 47.5)])
        self.assertEqual(
            [label["name"] for label in semantic["global_labels"]], ["SIG_A"]
        )


class AltiumPrintScaleTests(unittest.TestCase):
    """The scale a sheet was printed at, told from its border and wires."""

    def page(self, *borders, lines=(), rectangles=(), **overrides):
        return altium_page(
            lines=[*lines,
                   *(side for border in borders for side in border[0])],
            rectangles=[*rectangles,
                        *(box for border in borders for box in border[1])],
            **overrides,
        )

    def wired(self, border, xs, ys, **stroke):
        """An A4 sheet with its border at scale ``border``, and wires."""
        return self.page(altium_border(border),
                         lines=altium_wires(xs, ys, **stroke))

    def estimate(self, page):
        before = copy.deepcopy(page)
        printed = pdf_dump.estimate_print_scale(page)
        self.assertEqual(page, before)
        return printed

    def assert_scale(self, page, scale, delta=0.001, phase=False):
        printed = self.estimate(page)
        self.assertAlmostEqual(printed.scale, scale, delta=delta)
        self.assertIsNotNone(printed.border)
        self.assertEqual(printed.phase is not None, phase)
        return printed

    def assert_as_printed(self, page):
        self.assertEqual(self.estimate(page), pdf_dump.PrintScale(1.0))

    def assert_fit(self, values, pitch, fit):
        self.assertAlmostEqual(
            abs(pdf_dump._grid_mean(values, pitch)), fit, delta=0.005
        )

    def test_every_sheet_style_gives_its_scale(self):
        for name, style in ALTIUM_SHEETS.items():
            for scale in (0.94, 0.733, 0.5, 0.31):
                grid = printed_grid(14, scale, start=20.0, step=5)
                wires = altium_wires(grid, grid)
                with self.subTest(name, scale=scale):
                    border = altium_border(scale, style)
                    self.assert_scale(self.page(border), scale)
                    self.assert_scale(self.page(border, lines=wires), scale,
                                      phase=True)
                    for drawn in (("lines", "lines"), ("outline", "outline"),
                                  ("rectangle", "lines")):
                        border = altium_border(scale, style, drawn=drawn)
                        self.assert_scale(self.page(border), scale)

    def test_full_size_and_enlarged_sheets_stay_as_printed(self):
        for name, style in ALTIUM_SHEETS.items():
            for scale in (0.97, 1.0, 1.1, 1.41, 2.0):
                grid = printed_grid(14, scale, start=20.0, step=5)
                wires = altium_wires(grid, grid)
                with self.subTest(name, scale=scale):
                    for drawn in ("rectangle", "lines", "outline"):
                        page = self.page(
                            altium_border(scale, style, drawn=(drawn, drawn))
                        )
                        self.assertTrue(pdf_dump._altium_borders(page))
                        self.assert_as_printed(page)
                        page["lines"] += wires
                        self.assert_as_printed(page)

    def test_the_outer_border_is_given_as_printed(self):
        for drawn in ("rectangle", "lines", "outline"):
            page = self.page(altium_border(0.5, drawn=(drawn, drawn)))
            with self.subTest(drawn=drawn):
                self.assertEqual(
                    self.estimate(page),
                    pdf_dump.PrintScale(
                        0.5, (75.475, 56.74, 221.525, 153.26), None
                    ),
                )

    def test_sides_and_corners_may_be_given_in_any_order(self):
        for drawn in ("rectangle", "lines", "outline"):
            page = self.page(altium_border(0.5, drawn=(drawn, drawn)))
            page["lines"].reverse()
            page["rectangles"].reverse()
            for side in page["lines"]:
                side["x1"], side["x2"] = side["x2"], side["x1"]
                side["y1"], side["y2"] = side["y2"], side["y1"]
            for box in page["rectangles"]:
                box["x0"], box["x1"] = box["x1"], box["x0"]
                box["y0"], box["y1"] = box["y1"], box["y0"]
            with self.subTest(drawn=drawn):
                self.assert_scale(page, 0.5)

    def test_sides_drawn_over_each_other_are_one_rectangle(self):
        page = self.page(altium_border(0.5, drawn=("lines", "lines")))
        page["lines"] += [
            altium_line("#ff0000", side["x2"], side["y2"], side["x1"],
                        side["y1"])
            for side in page["lines"]
        ]
        self.assertEqual(len(pdf_dump._large_rectangles(page)), 2)
        self.assert_scale(page, 0.5)

    def test_lines_of_a_border_meet_at_its_corners(self):
        # Each end of each side, drawn back from its corner.
        for index in range(8):
            for end in "12":
                for gap in (0.09, 0.12):
                    page = self.page(
                        altium_border(0.5, drawn=("lines", "lines"))
                    )
                    side = page["lines"][index]
                    level = side["y1"] == side["y2"]
                    key = ("x" if level else "y") + end
                    middle = 148.5 if level else 105.0
                    side[key] += math.copysign(gap, middle - side[key])
                    with self.subTest(index=index, end=end, gap=gap):
                        if gap < 0.1:
                            self.assert_scale(page, 0.5)
                        else:
                            self.assert_as_printed(page)

    def test_pages_without_a_border_stay_as_printed(self):
        outer, inner = altium_border(0.5)[1]
        for name, page in (
            ("empty", self.page()),
            ("portrait", self.page(altium_border(0.5, (760, 1150)))),
            ("custom size", self.page(altium_border(0.5, (1250, 760)))),
            ("outer rectangle", self.page(rectangles=[outer])),
            ("inner rectangle", self.page(rectangles=[inner])),
            ("outer one twice", self.page(rectangles=[outer, outer])),
        ):
            with self.subTest(name):
                self.assert_as_printed(page)

    def test_range_of_scales(self):
        for scale in (0.305, 0.945):
            with self.subTest(scale=scale):
                self.assert_scale(self.page(altium_border(scale)), scale)
        for scale in (0.295, 0.955):
            page = self.page(altium_border(scale))
            with self.subTest(scale=scale):
                self.assertEqual(len(pdf_dump._altium_borders(page)), 1)
                self.assert_as_printed(page)

    def test_width_and_height_agree(self):
        for too_wide in (0.004, -0.004):
            with self.subTest(too_wide=too_wide):
                border = altium_border(0.5, too_wide=too_wide)
                self.assert_scale(self.page(border), 0.5, delta=0.0001)
        for too_wide in (0.006, -0.006):
            with self.subTest(too_wide=too_wide):
                border = altium_border(0.5, too_wide=too_wide)
                self.assert_as_printed(self.page(border))

    def test_the_inner_border_lies_at_the_margin(self):
        for further_in in (0.09, -0.09):
            with self.subTest(further_in=further_in):
                border = altium_border(0.5, further_in=further_in)
                self.assert_scale(self.page(border), 0.5)
        for further_in in (0.12, -0.12):
            with self.subTest(further_in=further_in):
                border = altium_border(0.5, further_in=further_in)
                self.assert_as_printed(self.page(border))
        # 2 % of the margin, 0.203 mm, where that is more than 0.1 mm.
        for further_in, found in (
            (0.15, 1), (0.2, 1), (-0.2, 1), (0.21, 0), (-0.21, 0),
        ):
            with self.subTest(further_in=further_in, scale=2.0):
                border = altium_border(2.0, further_in=further_in)
                self.assertEqual(
                    len(pdf_dump._altium_borders(self.page(border))), found
                )

    def test_the_inner_border_lies_at_the_margin_on_every_side(self):
        for key in ("x0", "y0", "x1", "y1"):
            page = self.page(altium_border(0.5))
            page["rectangles"][1][key] += 0.2
            with self.subTest(key=key):
                self.assert_as_printed(page)

    def test_the_size_filter_keeps_the_smallest_border(self):
        for drawn in ("rectangle", "lines"):
            page = self.page(altium_border(
                0.301, ALTIUM_SHEETS["A"], too_wide=0.004,
                further_in=0.099, drawn=(drawn, drawn),
            ))
            with self.subTest(drawn=drawn):
                self.assert_scale(page, 0.301)
                x0, y0, x1, y1 = pdf_dump._large_rectangles(page)[1]
                self.assertAlmostEqual(x1 - x0, 69.52, delta=0.005)
                self.assertAlmostEqual(y1 - y0, 53.97, delta=0.005)

    def test_the_size_filter_takes_nothing_smaller(self):
        level = [altium_line("#000000", 10.0, 10.0, 10.0 + length, 10.0)
                 for length in (67.9, 68.1)]
        upright = [altium_line("#000000", 10.0, 10.0 + length, 10.0, 10.0)
                   for length in (52.9, 53.1)]
        sloped = [altium_line("#000000", 10.0, 10.0, 100.0, 10.1),
                  altium_line("#000000", 10.0, 10.0, 10.1, 100.0)]
        boxes = [drawn_rectangle(10.0, 10.0, 10.0 + width, 10.0 + height)
                 for width, height in ((67.9, 60.0), (80.0, 52.9),
                                       (68.1, 53.1))]
        page = self.page(*boxes, lines=level + upright + sloped)
        self.assertEqual(pdf_dump._large_sides(page), (level[1:], upright[1:]))
        self.assertEqual(pdf_dump._large_rectangles(page),
                         [(10.0, 10.0, 78.1, 63.1)])

    def test_several_sheets_on_a_page_stay_as_printed(self):
        for middles in (
            ((75.0, 105.0), (225.0, 105.0)),
            ((225.0, 105.0), (75.0, 105.0)),
            ((148.5, 55.0), (148.5, 155.0)),
            ((148.5, 155.0), (148.5, 55.0)),
        ):
            page = self.page(*(altium_border(0.5, middle=middle)
                               for middle in middles))
            with self.subTest(middles=middles):
                self.assertEqual(len(pdf_dump._altium_borders(page)), 2)
                self.assert_as_printed(page)

    def test_the_widest_of_nearly_equal_borders_counts(self):
        for scale, other in ((0.5, 0.504), (0.504, 0.5)):
            page = self.page(altium_border(scale), altium_border(other))
            with self.subTest(scale=scale, other=other):
                self.assert_scale(page, 0.504, delta=0.0001)
        for scale, other in (
            (0.5, 0.506), (0.506, 0.5), (0.5, 1.0), (1.0, 0.5),
        ):
            page = self.page(altium_border(scale), altium_border(other))
            with self.subTest(scale=scale, other=other):
                self.assert_as_printed(page)

    def test_any_border_near_full_size_leaves_the_page_as_printed(self):
        # An A3 border around an A4 one.
        wide = altium_border(0.945, ALTIUM_SHEETS["A3"])
        narrow = altium_border(0.952)
        self.assert_scale(self.page(wide), 0.945)
        self.assert_as_printed(self.page(wide, narrow))

    def test_a_box_like_a_tiny_border_is_ignored(self):
        # Large enough for the size filter but below the range, inside the
        # border or beside it.
        for middle in ((148.5, 105.0), (148.5, 200.0)):
            page = self.page(altium_border(0.5),
                             altium_border(0.295, middle=middle))
            with self.subTest(middle=middle):
                self.assertEqual(len(pdf_dump._altium_borders(page)), 2)
                self.assert_scale(page, 0.5)

    def test_fill_and_outline_of_a_body_are_no_border(self):
        fill = drawn_rectangle(20.0, 20.0, 30.16, 27.62, color=None,
                               fill="#ffffb0")
        outline = drawn_rectangle(19.98, 19.98, 30.18, 27.64, color="#800000")
        self.assert_scale(self.page(fill, outline, altium_border(0.5)), 0.5)

    def test_fill_and_outline_of_a_border_are_one_sheet(self):
        outline = altium_border(0.78)
        fill = altium_border(0.78, inwards=0.2)
        for borders in ((outline, fill), (fill, outline)):
            page = self.page(*borders)
            self.assertEqual(len(pdf_dump._altium_borders(page)), 2)
            printed = self.assert_scale(page, 0.78)
            wide = outline[1][0]
            self.assertEqual(printed.border,
                             (wide["x0"], wide["y0"], wide["x1"], wide["y1"]))

    def test_wires_refine_the_scale(self):
        xs = printed_grid(40, 0.733, start=40.4, step=3)
        ys = printed_grid(40, 0.733, start=24.93, step=3)
        for too_large in (1.004, 1.009, 0.991):
            with self.subTest(too_large=too_large):
                printed = self.assert_scale(
                    self.wired(0.733 * too_large, xs, ys), 0.733,
                    delta=0.00005, phase=True,
                )
                # 40.4 is 32 * 1.27 - 0.24, and 24.93 is 20 * 1.27 - 0.47.
                self.assertAlmostEqual(printed.phase[0], -0.24, delta=0.01)
                self.assertAlmostEqual(printed.phase[1], -0.47, delta=0.01)

    def test_phase_is_that_of_the_wires(self):
        printed = self.assert_scale(
            self.wired(0.733 * 1.004, printed_grid(40, 0.733, start=0.4),
                       printed_grid(40, 0.733, start=-0.2)),
            0.733, delta=0.00005, phase=True,
        )
        self.assertAlmostEqual(printed.phase[0], 0.4, delta=0.01)
        self.assertAlmostEqual(printed.phase[1], -0.2, delta=0.01)

    def test_wires_refine_by_up_to_one_percent(self):
        # The border is 1.5 % off.  Even 1 % closer the ends, spread over
        # 120 steps of the grid, fit it badly: the border's scale holds.
        grid = printed_grid(40, 0.733, start=20.0, step=3)
        self.assert_scale(self.wired(0.733 * 1.015, grid, grid),
                          0.733 * 1.015, delta=0.0001)

    def test_few_wires_do_not_refine(self):
        dozen = printed_grid(12, 0.498, start=20.0, step=5)
        fewer = dozen[:11]
        self.assert_scale(self.wired(0.5, dozen, dozen), 0.498, delta=0.0001,
                          phase=True)
        for xs, ys in ((fewer, dozen), (dozen, fewer)):
            page = self.wired(0.5, xs, ys)
            # More wires, but none at another place.
            page["lines"] += altium_wires(xs[::-1], ys)
            self.assert_scale(page, 0.5, delta=0.0001)

    def test_wires_off_the_grid_give_no_phase(self):
        grids = {
            moved: printed_grid(40, 0.733, start=20.0, step=2, moved=moved)
            for moved in (7, 9)
        }
        self.assert_fit(grids[7], 1.27 * 0.733, 0.65)
        self.assert_fit(grids[9], 1.27 * 0.733, 0.55)
        for x_moved, y_moved in ((7, 7), (9, 9), (7, 9), (9, 7)):
            with self.subTest(x_moved=x_moved, y_moved=y_moved):
                self.assert_scale(
                    self.wired(0.733, grids[x_moved], grids[y_moved]), 0.733,
                    delta=0.0001, phase=x_moved == y_moved == 7,
                )

    def test_wires_on_the_full_size_grid_contradict_the_border(self):
        grids = {
            moved: printed_grid(40, 1.0, start=20.0, moved=moved)
            for moved in (3, 5)
        }
        self.assert_fit(grids[3], 1.27, 0.85)
        self.assert_fit(grids[5], 1.27, 0.75)
        self.assert_as_printed(self.wired(0.75, grids[3], grids[3]))
        for xs, ys in (
            (grids[5], grids[5]), (grids[3], grids[5]), (grids[5], grids[3]),
            # Too few to tell.
            (grids[3][:11], grids[3]),
        ):
            self.assert_scale(self.wired(0.75, xs, ys), 0.75, delta=0.0001)

    def test_wires_on_another_grid_do_not_contradict_the_border(self):
        grid = printed_grid(40, 0.75, start=20.0, pitch=1.0)
        self.assert_scale(self.wired(0.75, grid, grid), 0.75, delta=0.0001)

    def test_wires_on_both_grids_do_not_contradict_the_border(self):
        # Drawn on every second line of the grid and printed at half size.
        grid = printed_grid(40, 0.5, start=20.0, step=2)
        self.assert_fit(grid, 1.27, 1.0)
        self.assert_scale(self.wired(0.5, grid, grid), 0.5, delta=0.0001,
                          phase=True)

    def test_strokes_that_are_wires(self):
        grid = printed_grid(12, 0.498, start=20.0, step=5)
        for stroke in ({"color": "#000081"}, {"width": 0.052}):
            with self.subTest(**stroke):
                self.assert_scale(self.wired(0.5, grid, grid, **stroke),
                                  0.498, delta=0.0001, phase=True)
        with self.subTest("upright"):
            upright = [
                altium_line("#000080", y1, x1, y2, x2)
                for (x1, y1), (x2, y2) in map(
                    pdf_dump._line_points, altium_wires(grid, grid)
                )
            ]
            self.assert_scale(self.page(altium_border(0.5), lines=upright),
                              0.498, delta=0.0001, phase=True)

    def test_strokes_that_are_not_wires(self):
        grid = printed_grid(12, 0.498, start=20.0, step=5)
        for stroke in (
            {"dashed": True}, {"closed": True}, {"color": "#0000ff"},
            {"color": "#000000"}, {"color": None, "fill": "#000080"},
            {"width": 0.048}, {"width": 0}, {"width": None},
        ):
            with self.subTest(**stroke):
                self.assert_scale(self.wired(0.5, grid, grid, **stroke), 0.5,
                                  delta=0.0001)
        page = self.wired(0.5, grid, grid)
        for stroke in page["lines"]:
            stroke["y2"] += 1.27 * 0.498
        with self.subTest("sloped"):
            self.assert_scale(page, 0.5, delta=0.0001)
        page = self.wired(0.5, grid, grid)
        for stroke in page["lines"]:
            del stroke["width"]
        with self.subTest("without a width"):
            self.assert_scale(page, 0.5, delta=0.0001)

    def test_texts_and_strokes_do_not_tell_a_scale(self):
        for points, length, pitch in ((8, 2.0, 1.0), (5, 1.27, 2.54)):
            size = round(points * 25.4 / 72, 2)
            grid = printed_grid(30, 1.0, start=20.0, pitch=pitch)
            page = self.page(
                lines=altium_wires(grid, grid) + [
                    altium_line("#800000", at - length / 2, at,
                                at + length / 2, at)
                    for at in grid
                ],
                texts=[
                    altium_text(f"NET{index}", at, at - size, at + 3 * size,
                                at, "#800000", size=size)
                    for index, at in enumerate(grid)
                ],
            )
            with self.subTest(points=points):
                self.assert_as_printed(page)

    def test_only_large_lines_and_rectangles_are_compared(self):
        boxes, strokes = [], []
        for index in range(4000):
            x, y = index % 80 * 3.0, index // 80 * 3.0
            boxes += drawn_rectangle(x, y, x + 20.0, y + 15.0)[1]
            strokes += [altium_line("#000000", x, y, x + 40.0, y),
                        altium_line("#000000", x, y, x, y + 40.0)]
        page = self.page(altium_border(0.5, drawn=("lines", "lines")),
                         lines=strokes, rectangles=boxes)
        border = page["lines"][-8:]
        self.assertEqual(
            pdf_dump._large_sides(page),
            ([side for side in border if side["y1"] == side["y2"]],
             [side for side in border if side["x1"] == side["x2"]]),
        )
        self.assertEqual(len(pdf_dump._large_rectangles(page)), 2)
        self.assert_scale(page, 0.5)


class AltiumRescaleTests(unittest.TestCase):
    """Pages printed scaled down, brought back to their own size."""

    @staticmethod
    def full_size(value, digits=3):
        return round(value / 0.733, digits)

    def every_primitive(self):
        """A page with every kind of primitive, as extracted."""
        return altium_page(
            lines=[
                altium_line("#000080", 10.123, 20.457, 30.789, 40.012, 0.186),
                altium_line(None, 11.1, 12.2, 13.3, 14.4, 0.021,
                            fill="#ffffb0", dashed=True, closed=True),
            ],
            curves=[
                {"points": [[50.001, 60.002], [51.503, 61.004],
                            [53.005, 60.006]],
                 "control_points": [[50.001, 60.002], [51.007, 61.508],
                                    [52.009, 61.51], [53.005, 60.006]],
                 "color": "#4b4b94", "fill": "#4b4b94", "width": 0.037},
                {"points": [[70.123, 80.456], [71.234, 81.567]],
                 "color": "#0000ff", "fill": None, "width": 0.186},
            ],
            rectangles=[{"x0": 90.001, "y0": 100.002, "x1": 110.003,
                         "y1": 115.004, "color": "#800000",
                         "fill": "#ffffb0", "width": 0.031}],
            texts=[{**altium_text("R815", 120.1, 130.2, 124.3, 133.4,
                                  "#000080", size=1.67, angle=90.0),
                    "bold": False, "italic": False}],
            component_markers=[{"text": "R815", "x": 120.01, "y": 130.02,
                                "x1": 124.03, "y1": 133.04}],
        )

    def test_every_measure_is_divided_by_the_scale(self):
        page = self.every_primitive()
        expected = copy.deepcopy(page)
        for records, keys in (
            ([expected], ("width", "height")),
            (expected["lines"], ("x1", "y1", "x2", "y2", "width")),
            (expected["curves"], ("width",)),
            (expected["rectangles"], ("x0", "y0", "x1", "y1", "width")),
            (expected["texts"], ("x", "y", "x1", "y1")),
            (expected["component_markers"], ("x", "y", "x1", "y1")),
        ):
            for record in records:
                for key in keys:
                    record[key] = self.full_size(record[key])
        for curve in expected["curves"]:
            for key in {"points", "control_points"} & curve.keys():
                curve[key] = [[self.full_size(x), self.full_size(y)]
                              for x, y in curve[key]]
        expected["texts"][0]["size"] = self.full_size(1.67, 2)
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(
            0.733, (40.1234, 35.5678, 254.2345, 177.0987), (0.4, -0.2)
        ))
        self.assertEqual(page, {
            **expected,
            "print_scale": 0.733,
            "sheet_border": {
                "x0": self.full_size(40.1234), "y0": self.full_size(35.5678),
                "x1": self.full_size(254.2345),
                "y1": self.full_size(177.0987),
            },
            "grid_phase": (0.4, -0.2),
        })
        # The values above, worked out once by hand.
        self.assertEqual(page["lines"][0]["x1"], 13.81)
        self.assertEqual(page["lines"][0]["y1"], 27.909)
        self.assertEqual(page["lines"][0]["width"], 0.254)
        self.assertEqual(page["texts"][0]["size"], 2.28)

    def test_widths_of_nothing_stay(self):
        page = altium_page(
            lines=[altium_line("#000080", 10.0, 10.0, 20.0, 10.0, width)
                   for width in (0, 0.0, None)],
            curves=[{"points": [[1.0, 2.0], [3.0, 4.0]], "width": 0}],
            rectangles=[{"x0": 0, "y0": 0, "x1": 8.0, "y1": 6.0}],
        )
        bare = altium_line("#000080", 10.0, 30.0, 20.0, 30.0)
        del bare["width"]
        page["lines"].append(bare)
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.5))
        self.assertEqual(
            page["lines"],
            [altium_line("#000080", 20.0, 20.0, 40.0, 20.0, width)
             for width in (0, 0.0, None)]
            + [{"color": "#000080", "x1": 20.0, "y1": 60.0, "x2": 40.0,
                "y2": 60.0}],
        )
        self.assertEqual(
            page["curves"],
            [{"points": [[2.0, 4.0], [6.0, 8.0]], "width": 0}],
        )
        self.assertEqual(
            page["rectangles"],
            [{"x0": 0, "y0": 0, "x1": 16.0, "y1": 12.0}],
        )

    def test_pages_without_primitives(self):
        page = altium_page()
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.5))
        self.assertEqual(page, {**altium_page(width=594.0, height=420.0),
                                "print_scale": 0.5})
        pdf_dump.normalize_altium_page(page)
        self.assertEqual(pdf_dump.decode_page(page)["components"], [])
        page = {"width": 297.0, "height": 210.0}
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.5))
        self.assertEqual(
            page, {"width": 594.0, "height": 420.0, "print_scale": 0.5}
        )

    def test_border_and_phase_are_given_if_found(self):
        border = (10.0, 20.0, 60.0, 70.0)
        found = {
            "sheet_border": {"x0": 20.0, "y0": 40.0, "x1": 120.0,
                             "y1": 140.0},
            "grid_phase": (0.4, 0.0),
        }
        for printed, keys in (
            (pdf_dump.PrintScale(0.5), ()),
            (pdf_dump.PrintScale(0.5, border), ("sheet_border",)),
            # Without a border a scale the user gave can still have a phase.
            (pdf_dump.PrintScale(0.5, None, (0.4, 0.0)), ("grid_phase",)),
            (pdf_dump.PrintScale(0.5, border, (0.4, 0.0)), tuple(found)),
        ):
            page = altium_page()
            pdf_dump.rescale_altium_page(page, printed)
            with self.subTest(keys=keys):
                self.assertEqual(page, {
                    **altium_page(width=594.0, height=420.0),
                    "print_scale": 0.5,
                    **{key: found[key] for key in keys},
                })
                pdf_dump.normalize_altium_page(page)

    def test_the_phase_is_rounded(self):
        for phase, expected in (
            ((0.33 + 1e-9, -0.2 - 1e-9), (0.33, -0.2)),
            ((0.1234564, -0.1234566), (0.123456, -0.123457)),
            # Zero, not minus zero.
            ((1e-15, -1e-15), (0.0, 0.0)),
        ):
            page = altium_page()
            pdf_dump.rescale_altium_page(
                page, pdf_dump.PrintScale(0.733, None, phase)
            )
            with self.subTest(phase=phase):
                self.assertEqual(json.dumps(page["grid_phase"]),
                                 json.dumps(expected))

    def test_full_size_page_stays_as_it_is(self):
        for printed in (
            pdf_dump.PrintScale(),
            pdf_dump.PrintScale(1.0, (2.45, 8.48, 294.55, 201.52),
                                (0.4, -0.2)),
        ):
            page = self.every_primitive()
            pdf_dump.rescale_altium_page(page, printed)
            with self.subTest(printed=printed):
                self.assertEqual(
                    page, {**self.every_primitive(), "print_scale": 1.0}
                )

    @staticmethod
    def drawn_sheet(scale, left=0.0, top=0.0):
        """An A4 sheet printed at ``scale`` on an A4 page, drawn in memory.

        ``left`` and ``top`` are where its paper lies on the page.
        """
        mm = 72 / 25.4
        page = fitz.open().new_page(width=297 * mm, height=210 * mm)

        def at(x, y):
            return fitz.Point((left + x * scale) * mm, (top + y * scale) * mm)

        def finish(shape, width, color=None, fill=None):
            shape.finish(color=color, fill=fill, closePath=False,
                         width=width * scale * mm)

        navy = (0, 0, 0.502)
        shape = page.new_shape()
        for inset in (0.0, 5.08):
            shape.draw_rect(fitz.Rect(at(2.45 + inset, 8.48 + inset),
                                      at(294.55 - inset, 201.52 - inset)))
            finish(shape, 0.042, (0, 0, 0))
        for index in range(14):
            # One end is 0.04 mm beside the grid, as print noise leaves it.
            x, y = 25.4 + 6.35 * index, 25.4 + 7.62 * index
            shape.draw_line(at(x + 0.04, y), at(x + 12.7, y))
            finish(shape, 0.254, navy)
        shape.draw_rect(fitz.Rect(at(152.4, 50.8), at(172.72, 66.04)))
        finish(shape, 0.042, (0.502, 0, 0), (1, 1, 0.69))
        for row in (53.34, 58.42):
            shape.draw_line(at(152.4, row), at(147.32, row))
            finish(shape, 0.254, (0, 0, 0))
        shape.draw_circle(at(38.1, 25.4), 0.51 * scale * mm)
        finish(shape, 0.0, navy, navy)
        shape.commit()
        for value, x, y in (("U27", 152.4, 49.5), ("AMP4", 152.4, 68.6),
                            ("2026-11-29", 200.0, 195.0)):
            page.insert_text(at(x, y), value, fontname="tiro",
                             fontsize=2.28 * scale * mm, color=navy)
        page.insert_text(at(152.4, 49.5), "COU27", fontname="cour",
                         fontsize=2.28 * scale * mm, render_mode=3)
        return page

    @staticmethod
    def extracted(page, raw=False, flavor="altium"):
        """What ``dump_page`` gave of a page before it was recognized."""
        lines, curves, rectangles = pdf_dump.extract_drawings(
            page, raw, flavor=flavor
        )
        markers = []
        texts = pdf_dump.extract_texts(page, raw, markers)
        width, height = (
            round(value, 3) if raw else pdf_dump.pt2mm(value)
            for value in (page.rect.width, page.rect.height)
        )
        return {
            "width": width, "height": height, "lines": lines,
            "curves": curves, "rectangles": rectangles, "texts": texts,
            **({"flavor": "altium", "component_markers": markers}
               if flavor == "altium" else {}),
        }

    def test_full_size_page_is_dumped_as_before(self):
        page = self.drawn_sheet(1.0)
        before = self.extracted(page)
        self.assertEqual(len(pdf_dump._altium_borders(before)), 1)
        self.assertTrue(before["curves"])
        self.assertEqual(len(before["component_markers"]), 1)
        pdf_dump.normalize_altium_page(before)
        before["print_scale"] = 1.0
        self.assertEqual(
            pdf_dump.dump_page(page, raw=False, flavor="altium"), before
        )
        before["decoded"] = pdf_dump.decode_page(before)
        self.assertEqual(
            pdf_dump.dump_page(page, raw=False, decode=True,
                               flavor="altium"),
            before,
        )

    def test_raw_and_orcad_pages_are_dumped_as_before(self):
        page = self.drawn_sheet(0.5)
        for raw, flavor in ((True, "altium"), (True, None), (False, None),
                            (False, "orcad")):
            with self.subTest(raw=raw, flavor=flavor):
                for options in ({}, {"print_scale": 0.5}):
                    self.assertEqual(
                        pdf_dump.dump_page(page, raw=raw, flavor=flavor,
                                           **options),
                        self.extracted(page, raw, flavor),
                    )

    def test_scaled_page_is_dumped_at_full_size(self):
        page = self.drawn_sheet(0.733, 30.0, 20.0)
        dumped = pdf_dump.dump_page(page, raw=False, decode=True,
                                    flavor="altium")
        self.assertAlmostEqual(dumped["print_scale"], 0.733, delta=0.0002)
        self.assertAlmostEqual(dumped["width"], 297 / 0.733, delta=0.2)
        self.assertAlmostEqual(dumped["height"], 210 / 0.733, delta=0.2)
        # Where the corner of the sheet's paper lies on the enlarged page.
        left, top = 30 / 0.733, 20 / 0.733
        border = dumped["sheet_border"]
        for key, value in (("x0", left + 2.45), ("y0", top + 8.48),
                           ("x1", left + 294.55), ("y1", top + 201.52)):
            self.assertAlmostEqual(border[key], value, delta=0.1)
        for phase, start in zip(dumped["grid_phase"], (left, top)):
            off = (phase - start) / 1.27
            self.assertAlmostEqual(off, round(off), delta=0.05)

        (component,) = dumped["decoded"]["components"]
        self.assertEqual(component["reference"], "U27")
        self.assertEqual(len(component["pins"]), 2)
        self.assertTrue(dumped["texts"][0]["designator"])
        self.assertAlmostEqual(dumped["texts"][0]["size"], 2.28, delta=0.02)
        # The ends of the wires are on Altium's drawing unit.
        self.assertEqual(len(dumped["decoded"]["wires"]), 14)
        for axis, phase in zip("xy", dumped["grid_phase"]):
            for drawn in dumped["decoded"]["wires"]:
                for end in ("start", "end"):
                    steps = (drawn[end][axis] - phase) / 0.254
                    self.assertAlmostEqual(steps, round(steps), delta=0.003)

        expected = self.extracted(page)
        pdf_dump.rescale_altium_page(
            expected, pdf_dump.estimate_print_scale(expected)
        )
        pdf_dump.normalize_altium_page(expected)
        expected["decoded"] = pdf_dump.decode_page(expected)
        self.assertEqual(dumped, expected)

    def test_requested_scale_is_passed_on(self):
        page = self.drawn_sheet(1.0)
        for options, requested in (({}, None), ({"print_scale": 0.7}, 0.7)):
            with mock.patch.object(
                pdf_dump, "estimate_print_scale",
                side_effect=lambda page_data, requested=None:
                    pdf_dump.PrintScale(requested or 0.25),
            ):
                dumped = pdf_dump.dump_page(page, raw=False,
                                            flavor="altium", **options)
            with self.subTest(requested=requested):
                self.assertEqual(dumped["print_scale"], requested or 0.25)
                self.assertNotIn("sheet_border", dumped)

    def test_snapping_in_phase_with_the_wire_grid(self):
        def snapped(*values, phase=0.4):
            mapping = pdf_dump._snap_axis(values, 0.254, phase)
            return [mapping[value] for value in values]

        self.assertEqual(snapped(0.41, 0.395), [0.4, 0.4])
        self.assertEqual(snapped(0.41), [0.4])
        self.assertEqual(snapped(0.395), [0.4])
        self.assertEqual(snapped(1.05), [1.162])
        self.assertEqual(snapped(10.17), [10.052])
        self.assertEqual(snapped(1.05, phase=-0.1), [1.17])
        self.assertEqual(snapped(1.05, phase=0.0), [1.016])
        # Rounded to 0.001 mm, as extraction and the wires are.
        self.assertEqual(snapped(10.0, phase=0.1234), [10.029])

    def test_snapping_merges_as_at_full_size(self):
        # 0.527 is in the middle between two steps.
        mapping = pdf_dump._snap_axis([0.519, 0.538], 0.254, 0.4)
        self.assertEqual(mapping, {0.519: 0.654, 0.538: 0.654})
        mapping = pdf_dump._snap_axis([0.517, 0.538], 0.254, 0.4)
        self.assertEqual(mapping, {0.517: 0.4, 0.538: 0.654})

    def test_snapping_without_a_phase(self):
        self.assertEqual(
            pdf_dump._snap_axis([0.05, 0.41, 1.07, 10.17, 25.034, 25.05]),
            {0.05: 0.05, 0.41: 0.4, 1.07: 1.05, 10.17: 10.15,
             25.034: 25.05, 25.05: 25.05},
        )

    def test_rescaled_page_snaps_each_axis_in_its_phase(self):
        def page():
            return altium_page(
                lines=[altium_line("#000080", 25.9, 25.2, 51.2, 25.2)],
                rectangles=[{"x0": 25.9, "y0": 50.6, "x1": 76.5,
                             "y1": 76.1, "color": "#800000",
                             "fill": "#ffffb0", "width": 0.042}],
                curves=[{"points": [[25.9, 25.2], [51.2, 50.6]],
                         "control_points": [[25.9, 25.2], [51.2, 50.6]],
                         "color": "#0000ff", "fill": None, "width": 0.254}],
                texts=[altium_text("AMP4", 25.9, 25.2, 31.2, 27.5,
                                   "#000080")],
            )

        for phase, line_at, box_at in (
            ((0.4, -0.1), (25.8, 25.3, 51.2, 25.3),
             (25.8, 50.7, 76.6, 76.1)),
            ((0.0, 0.0), (25.908, 25.146, 51.308, 25.146),
             (25.908, 50.546, 76.454, 76.2)),
            (None, (25.9, 25.2, 51.2, 25.2), (25.9, 50.6, 76.5, 76.1)),
        ):
            drawn = page()
            if phase:
                drawn["grid_phase"] = phase
            pdf_dump.normalize_altium_page(drawn)
            (stroke,), (box,) = drawn["lines"], drawn["rectangles"]
            corners = ("x0", "y0", "x1", "y1")
            with self.subTest(phase=phase):
                self.assertEqual(
                    tuple(stroke[key] for key in ("x1", "y1", "x2", "y2")),
                    line_at,
                )
                self.assertEqual(tuple(box[key] for key in corners), box_at)
                self.assertEqual(
                    [tuple(body[key] for key in corners)
                     for body in drawn["altium_body_boxes"]],
                    [box_at],
                )
                # Curves and texts are not snapped.
                for key in ("points", "control_points"):
                    self.assertEqual(drawn["curves"][0][key],
                                     page()["curves"][0][key])
                for key in ("x", "y", "x1", "y1"):
                    self.assertEqual(drawn["texts"][0][key],
                                     page()["texts"][0][key])

    @staticmethod
    def box_part(scale, wire_width):
        """A box with six pins on each side, and wires, printed at ``scale``.

        It is drawn 0.4 mm off the 1.27 mm grid.
        """
        def grid(steps):
            return 0.4 + 1.27 * steps

        left, right, top = grid(150), grid(166), grid(80)
        strokes, texts = [], [
            ("U27", left, top - 2.4, "#000080", "Times New Roman", 2.28),
            ("AMP4", left, top + 17.9, "#000080", "Times New Roman", 2.28),
        ]
        for row in range(6):
            y = grid(82 + 2 * row)
            for edge, out, length in ((left, -1, 2), (right, 1, 1)):
                end = edge + out * 1.27 * length
                number = str(row + 1 + (6 if out > 0 else 0))
                strokes += [
                    ("#000000", edge, y, end, y, 0.254),
                    ("#000080", end, y, end + out * 12.7, y, wire_width),
                ]
                texts += [
                    (number, (edge + end) / 2 - 0.5, y - 1.5, "#000000",
                     "Arial", 1.3),
                    (f"IO{number}", edge + (0.6 if out < 0 else -4.0),
                     y - 0.7, "#000000", "Courier", 1.4),
                ]
        points = printed_grid(14, scale, start=60.09, step=5)
        lines, rectangles = altium_border(scale)
        rectangles += drawn_rectangle(
            *(value * scale for value in (left, top, right, top + 17.78)),
            color="#800000", fill="#ffffb0", width=round(0.042 * scale, 3),
        )[1]
        lines += altium_wires(points, points,
                              width=round(wire_width * scale, 3))
        lines += [
            altium_line(color, *(round(value * scale, 3) for value in ends),
                        width=round(width * scale, 3))
            for color, *ends, width in strokes
        ]
        return altium_page(lines=lines, rectangles=rectangles, texts=[
            altium_text(
                value,
                *(round(edge * scale, 3)
                  for edge in (x, y, x + size * len(value) / 2, y + size)),
                color, font=font, size=round(size * scale, 2),
            )
            for value, x, y, color, font, size in texts
        ])

    def test_pins_are_found_at_every_width_of_the_wires(self):
        def recognized(scale, width):
            page = self.box_part(scale, width)
            pdf_dump.rescale_altium_page(
                page, pdf_dump.estimate_print_scale(page)
            )
            self.assertAlmostEqual(page["print_scale"], scale, delta=0.0001)
            semantic = decode_altium_page(page)
            (part,) = semantic["components"]
            self.assertEqual((part["reference"], part["value"]),
                             ("U27", "AMP4"))
            ends = {(drawn[end]["x"], drawn[end]["y"])
                    for drawn in semantic["wires"]
                    for end in ("start", "end")}
            return len(semantic["wires"]), {
                pin["number"]: (
                    pin["name"], pin["side"],
                    (pin["hot"]["x"], pin["hot"]["y"]) in ends,
                    *(pin[end][axis] for end in ("hot", "other")
                      for axis in "xy"),
                )
                for pin in part["pins"]
            }

        # 4, 10 and 20 mil, three of Altium's line widths.
        for width in (0.1016, 0.254, 0.508):
            with self.subTest(width=width):
                wires, pins = recognized(1.0, width)
                self.assertEqual((len(pins), wires), (12, 26))
                self.assertTrue(all(pin[2] for pin in pins.values()))
                small_wires, small_pins = recognized(0.733, width)
                self.assertEqual(small_wires, wires)
                self.assertEqual(
                    {number: pin[:3] for number, pin in small_pins.items()},
                    {number: pin[:3] for number, pin in pins.items()},
                )
                for number, pin in pins.items():
                    # Full-size pages are snapped to 0.05 mm.
                    for at, small_at in zip(pin[3:], small_pins[number][3:]):
                        self.assertAlmostEqual(small_at, at, delta=0.03)

    @staticmethod
    def rescaled_widths(scale, wires, strokes, color):
        """The widths of a page's wires and of its other strokes, rescaled.

        Of each width in ``strokes`` there are a line, a curve and a
        rectangle of that color.  The page was printed at ``scale``.
        """
        page = altium_page(
            lines=[
                altium_line("#000080", 20.0, 10.0 + row, 40.0, 10.0 + row,
                            width)
                for row, width in enumerate(wires)
            ] + [
                altium_line(color, 50.0, 10.0, 51.0, 11.0, width)
                for width in strokes
            ],
            curves=[
                {"points": [[60.0, 10.0], [61.0, 11.0]], "color": color,
                 "fill": None, "width": width}
                for width in strokes
            ],
            rectangles=[
                {"x0": 70.0, "y0": 10.0, "x1": 75.0, "y1": 12.0,
                 "color": color, "fill": None, "width": width}
                for width in strokes
            ],
        )
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(scale))
        widths = [line["width"] for line in page["lines"]]
        return widths[:len(wires)], list(zip(
            widths[len(wires):],
            *([drawn["width"] for drawn in page[kind]]
              for kind in ("curves", "rectangles")),
            strict=True,
        ))

    # Of no-ERC markers and of the outlines of ports.
    HAIRLINE_COLORS = ("#ff0000", "#800000")

    def assert_widths(self, scale, wires, strokes, colors=HAIRLINE_COLORS):
        """``wires`` and ``strokes`` are pairs of the widths as printed and
        rescaled, the latter of strokes of each color that are no wires.
        """
        for color in colors:
            with self.subTest(scale=scale, color=color):
                self.assertEqual(
                    self.rescaled_widths(
                        scale, [printed for printed, _ in wires],
                        [printed for printed, _ in strokes], color,
                    ),
                    ([width for _, width in wires],
                     [(width,) * 3 for _, width in strokes]),
                )

    def test_strokes_of_one_step_are_hairlines(self):
        # Steps of 1/300 inch; the wires are drawn with two of them.
        for scale, width in ((0.733, 0.231), (0.5, 0.338)):
            self.assert_widths(scale, [(0.169, width)] * 3,
                               [(0.085, 0.04), (0.169, width)])

    def test_hairlines_are_of_two_colors(self):
        for scale, thin, width in ((0.733, 0.116, 0.231),
                                   (0.5, 0.17, 0.338)):
            wires = [(0.169, width)] * 3
            # As a PDF/A converter prints the two.
            self.assert_widths(scale, wires, [(0.085, 0.04)],
                               ("#fe0000", "#810000"))
            self.assert_widths(
                scale, wires, [(0.085, thin), (0.03, round(0.03 / scale, 3))],
                ("#000080", "#000081", "#000000", "#bebebe", "#bfbfbf",
                 "#0000ff", "#4b4b94", "#d0a2a2", "#00ff00", "#ff00ff",
                 "#808000", None),
            )

    def test_hairlines_are_thin_beside_the_wires(self):
        self.assert_widths(0.9, [(0.2, 0.222)] * 3,
                           [(0.12, 0.04), (0.121, 0.134), (0.001, 0.04)])

    def test_hairlines_are_thin_at_full_size(self):
        self.assert_widths(0.5, [(0.2, 0.4)] * 3, [(0.12, 0.24)])
        self.assert_widths(0.8, [(0.3, 0.375)] * 3,
                           [(0.151, 0.04), (0.152, 0.19), (0.153, 0.191)])

    def test_pins_beside_thick_wires_are_no_hairlines(self):
        # Nor are power ports, which have the color of hairlines.
        self.assert_widths(0.733, [(0.372, 0.508)] * 3, [(0.186, 0.254)],
                           ("#000000", *self.HAIRLINE_COLORS))
        page = self.box_part(0.733, 0.508)
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.733))
        self.assertEqual(
            {line["width"] for line in page["lines"]}, {0.254, 0.508}
        )
        (part,) = decode_altium_page(page)["components"]
        self.assertEqual(len(part["pins"]), 12)

    def test_thin_wires_are_no_hairlines(self):
        # 4 mil, the thinnest of Altium's line widths.
        self.assert_widths(0.733, [(0.074, 0.101)] * 3,
                           [(0.074, 0.101), (0.031, 0.04)])
        page = self.box_part(0.733, 0.1016)
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.733))
        self.assertEqual(
            {line["width"] for line in page["lines"]}, {0.254, 0.101}
        )
        self.assertEqual(len(decode_altium_page(page)["wires"]), 26)

    def test_thin_wires_among_thicker_ones_are_no_hairlines(self):
        for scale in (0.9, 0.733, 0.5):
            page = self.box_part(scale, 0.254)
            # The part's twelve wires come after the fourteen of the grid.
            wires = [line for line in page["lines"]
                     if line["color"] == "#000080"]
            for wire in wires[14:]:
                wire["width"] = round(0.1016 * scale, 3)
            pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(scale))
            with self.subTest(scale=scale):
                self.assertEqual(len(decode_altium_page(page)["wires"]), 26)

    def test_pins_of_one_step_are_no_hairlines(self):
        # 0.508 mm wires are three steps of 1/300 inch, 0.254 mm pins one.
        page = self.box_part(0.47, 0.508)
        for line in page["lines"]:
            line["width"] = 0.254 if line["color"] == "#000080" else 0.085
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.47))
        (part,) = decode_altium_page(page)["components"]
        self.assertEqual(len(part["pins"]), 12)

    def test_no_hairlines_where_wires_are_one_step_wide_too(self):
        for scale, width in ((0.733, 0.116), (0.5, 0.17)):
            self.assert_widths(scale, [(0.085, width)] * 3, [(0.085, width)])

    def test_no_hairlines_without_wires(self):
        self.assert_widths(0.5, [], [(0.085, 0.17), (0.02, 0.04),
                                     (0.005, 0.01), (0.169, 0.338)])

    def test_widths_of_nothing_are_no_hairlines(self):
        self.assert_widths(0.5, [(0.2, 0.4)] * 3, [(0, 0), (None, None)])
        page = altium_page(
            lines=altium_wires([20.0, 40.0], [20.0, 40.0], width=0.2),
            curves=[{"points": [[1.0, 2.0], [3.0, 4.0]],
                     "color": "#800000"}],
            rectangles=[{"x0": 1.0, "y0": 2.0, "x1": 8.0, "y1": 6.0,
                         "color": "#800000"}],
        )
        bare = altium_line("#ff0000", 10.0, 30.0, 11.0, 31.0)
        del bare["width"]
        page["lines"].append(bare)
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.5))
        for drawn in (bare, *page["curves"], *page["rectangles"]):
            self.assertNotIn("width", drawn)

    def test_hairlines_go_by_the_most_common_width_of_the_wires(self):
        # A bus of 0.762 mm is drawn 0.559 wide.  The most common width is
        # not the mean, nor with more of the others the one in the middle.
        strokes = [(0.111, 0.04), (0.121, 0.165)]
        wires = [(0.559, 0.763)] * 3 + [(0.186, 0.254)] * 4
        self.assert_widths(0.733, wires, strokes)
        wires += [(0.3, 0.409)] * 2
        self.assert_widths(0.733, wires, strokes)
        self.assert_widths(0.733, wires[::-1], strokes)
        wires = [(0.2, 0.222)] * 3 + [(0.25, 0.278)] * 2 + [(0.3, 0.333)] * 4
        strokes = [(0.16, 0.04), (0.17, 0.04), (0.172, 0.191)]
        self.assert_widths(0.9, wires, strokes)
        self.assert_widths(0.9, wires[::-1], strokes)

    def test_hairlines_go_by_the_thinner_of_two_common_widths(self):
        wires = [(0.3, 0.333), (0.2, 0.222)] * 2
        for drawn in (wires, wires[::-1]):
            self.assert_widths(0.9, drawn, [(0.12, 0.04), (0.121, 0.134)])

    def test_hairlines_go_by_the_wires_that_show_the_grid(self):
        # Printed at 0.5, where a wire is at least 0.05 mm wide.
        for wire, changes in (
            (True, {}), (True, {"color": "#000081"}),
            (True, {"y2": 20.08}), (False, {"y2": 20.09}),
            (True, {"width": 0.05}), (False, {"width": 0.049}),
            (False, {"dashed": True}), (False, {"closed": True}),
            (False, {"color": "#000000"}), (False, {"width": 0}),
            (False, {"width": None}),
        ):
            page = altium_page(lines=[
                {**altium_line("#000080", 20.0, 20.0, 40.0, 20.0, 0.169),
                 **changes},
                altium_line("#ff0000", 50.0, 50.0, 51.0, 51.0, 0.025),
            ])
            ends = pdf_dump._wire_ends(page, 0.5)
            pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(0.5))
            with self.subTest(**changes):
                self.assertEqual(all(ends), wire)
                self.assertEqual(page["lines"][1]["width"],
                                 0.04 if wire else 0.05)

    def test_hairlines_of_a_full_size_page_stay(self):
        page = altium_page(lines=[
            *altium_wires([20.0, 40.0], [20.0, 40.0]),
            altium_line("#ff0000", 50.0, 50.0, 52.0, 52.0, 0.085),
        ])
        before = copy.deepcopy(page)
        pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale())
        self.assertEqual(page, {**before, "print_scale": 1.0})

    def titleblock_texts(self, style, paper, designators):
        """Which of ``designators``, name to sheet position, are in the title
        block of a sheet printed at 0.5 in an A4 page's bottom right corner.
        """
        left, top = 297 - paper[0] / 2, 210 - paper[1] / 2
        lines, rectangles = altium_border(
            0.5, style, (left + paper[0] / 4, top + paper[1] / 4)
        )
        page = altium_page(lines=lines, rectangles=rectangles, texts=[
            # Centred on its position.
            altium_text(name, left + x / 2 - 1, top + y / 2 - 0.5,
                        left + x / 2 + 1, top + y / 2 + 0.5, "#000080",
                        size=1.14)
            for name, (x, y) in designators.items()
        ])
        pdf_dump.rescale_altium_page(
            page, pdf_dump.estimate_print_scale(page)
        )
        self.assertAlmostEqual(page["print_scale"], 0.5, delta=0.0001)
        pdf_dump.normalize_altium_page(page)
        return {text["text"] for text in page["texts"]
                if not pdf_dump.is_reference_text(text, "altium")}

    def test_title_block_is_where_the_sheet_has_it(self):
        self.assertEqual(
            self.titleblock_texts(
                ALTIUM_SHEETS["A4"], (297.0, 210.0),
                {"R1": (200.0, 150.0), "R2": (200.0, 190.0),
                 "R3": (177.0, 190.0), "R4": (200.0, 175.0),
                 "R5": (179.5, 177.5), "R6": (295.0, 208.0)},
            ),
            {"R2", "R5", "R6"},
        )

    def test_title_block_of_a_larger_sheet(self):
        self.assertEqual(
            self.titleblock_texts(
                ALTIUM_SHEETS["A3"], (420.0, 297.0),
                {"R1": (300.0, 248.0), "R2": (251.0, 290.0),
                 "R3": (253.0, 251.0), "R4": (418.0, 295.0),
                 "R5": (250.0, 230.0)},
            ),
            {"R3", "R4"},
        )

    def test_title_block_region(self):
        def region(**extra):
            box = pdf_dump._altium_titleblock_bbox(altium_page(**extra))
            return [round(box[key], 3) for key in ("x0", "y0", "x1", "y1")]

        as_printed = [178.2, 176.4, 297.0, 210.0]
        self.assertEqual(region(), as_printed)
        # A page that only the user's scale rescaled has no border.
        self.assertEqual(region(print_scale=0.5, grid_phase=(0.4, 0.4)),
                         as_printed)
        self.assertEqual(
            region(width=600.0, height=400.0, print_scale=0.5),
            [360.0, 336.0, 600.0, 400.0],
        )
        # A4 and A3 paper around the middle of the border.
        border = {"x0": 10.0, "y0": 10.0, "x1": 302.1, "y1": 203.04}
        for size in ({}, {"width": 600.0, "height": 400.0}):
            self.assertEqual(region(sheet_border=border, **size),
                             [185.75, 177.92, 304.55, 211.52])
        border = {"x0": 10.0, "y0": 10.0, "x1": 403.7, "y1": 291.94}
        self.assertEqual(region(sheet_border=border),
                         [248.85, 251.95, 416.85, 299.47])

    def test_consolas_value_above_the_title_block(self):
        # A part of a sheet in the corner of the enlarged page, whose last
        # 40 % by 16 % it stands in.
        border = {"x0": 299.45, "y0": 218.48, "x1": 591.55, "y1": 411.52}
        value = altium_text("4K7", 500.0, 360.0, 504.0, 362.0, "#000080",
                            font="Consolas")
        field = altium_text("4K7", 500.0, 400.0, 504.0, 402.0, "#000080",
                            font="Consolas")
        page = altium_page(width=594.0, height=420.0, sheet_border=border)
        self.assertTrue(pdf2kicad._is_consolas_passive_value(value, page))
        self.assertFalse(pdf2kicad._is_consolas_passive_value(field, page))
        del page["sheet_border"]
        self.assertFalse(pdf2kicad._is_consolas_passive_value(value, page))

    def test_paper_of_every_sheet_style(self):
        papers = [
            pdf_dump.altium_sheet_paper({
                "x0": 17.5, "y0": 12.5,
                "x1": 17.5 + width * 0.254, "y1": 12.5 + height * 0.254,
            })
            for width, height in ALTIUM_SHEETS.values()
        ]
        self.assertEqual(papers, [
            "A4", "A3", "A2", "A1", "A0",
            "A4", "A3", "A2", "A1", "A0",
            "A4", "A3", "A2",
            "A4", "A3", "A2", "A1", "A0",
        ])

    def test_paper_is_exceeded_by_at_most_ten_millimetres(self):
        for width, height, paper in (
            (307.0, 220.0, "A4"), (307.02, 150.0, "A3"),
            (150.0, 220.02, "A3"), (430.0, 307.0, "A3"),
            (430.02, 307.0, "A2"), (430.0, 307.02, "A2"),
            (1199.0, 851.0, "A0"), (1300.0, 900.0, "A0"),
        ):
            with self.subTest(width=width, height=height):
                self.assertEqual(
                    pdf_dump.altium_sheet_paper(
                        {"x0": 0.0, "y0": 0.0, "x1": width, "y1": height}
                    ),
                    paper,
                )

    def test_paper_sizes_are_shared(self):
        self.assertEqual(pdf_dump.PAPER_SIZES, {
            "A0": (1189.0, 841.0), "A1": (841.0, 594.0),
            "A2": (594.0, 420.0), "A3": (420.0, 297.0),
            "A4": (297.0, 210.0),
        })
        self.assertIs(pdf2kicad.PAPER_SIZES, pdf_dump.PAPER_SIZES)


class AltiumSheetPlacementTests(unittest.TestCase):
    """Rescaled sheets on their own paper, their wires on KiCad's grid."""

    PAPERS = ("A4", "A3", "A2", "A1", "A0")
    # An A4 sheet's border, and its middle.
    BORDER = {"x0": 10.0, "y0": 10.0, "x1": 302.1, "y1": 203.04}
    MIDDLE = (156.05, 106.52)

    @staticmethod
    def rescaled(border=None, phase=None, **overrides):
        """An A4 page printed at 0.733, as it is dumped."""
        page = altium_page(**{"width": 405.184, "height": 286.494,
                              "print_scale": 0.733, **overrides})
        if border:
            page["sheet_border"] = border
        if phase:
            page["grid_phase"] = phase
        return page

    @staticmethod
    def transform(page, paper="A4"):
        return pdf2kicad.coordinate_transform(paper, "altium", page)

    def origin(self, page, paper="A4"):
        transform = self.transform(page, paper)
        return transform.origin_x, transform.origin_y

    def test_full_size_sheets_keep_their_origin(self):
        unscaled = altium_page()
        self.assertNotIn("print_scale", unscaled)
        for paper in self.PAPERS:
            expected = pdf2kicad.CoordinateTransform(paper, 1.0, 2.54, 2.54)
            with self.subTest(paper=paper):
                self.assertEqual(
                    pdf2kicad.coordinate_transform(paper, "altium"), expected
                )
                for page in (
                    None, unscaled, altium_page(print_scale=1.0),
                    self.rescaled(self.BORDER, (0.33, -0.2),
                                  print_scale=1.0),
                ):
                    self.assertEqual(self.transform(page, paper), expected)

    def test_orcad_sheets_keep_their_origin(self):
        for paper, scale in zip(self.PAPERS, (1, 10 / 7, 2, 20 / 7, 4)):
            expected = pdf2kicad.CoordinateTransform(
                paper, scale, 2.54 / scale, 2.54 / scale
            )
            for flavor in ("orcad", None):
                for page in (None, altium_page(flavor=flavor),
                             self.rescaled(self.BORDER, flavor=flavor)):
                    with self.subTest(paper=paper, flavor=flavor):
                        self.assertEqual(
                            pdf2kicad.coordinate_transform(
                                paper, flavor, page
                            ),
                            expected,
                        )

    def test_rescaled_sheet_is_centred_on_its_paper(self):
        page = self.rescaled(self.BORDER, (0.33, -0.2))
        transform = self.transform(page)
        self.assertEqual(
            transform, pdf2kicad.CoordinateTransform("A4", 1.0, 7.95, 1.07)
        )
        self.assertEqual(transform.xy(10.0, 10.0), (2.05, 8.93))
        self.assertEqual(transform.source(2.05, 8.93), (10.0, 10.0))
        self.assertEqual(transform.delta(7.62), 7.62)
        self.assertEqual(self.origin(self.rescaled(self.BORDER, (0.0, 0.0))),
                         (7.62, 1.27))
        # The last digits of a phase that was told from the wires do not
        # move the sheet.
        for off in (1e-9, 0.0, -1e-9):
            page = altium_page()
            pdf_dump.rescale_altium_page(page, pdf_dump.PrintScale(
                0.5, (5.0, 5.0, 151.05, 101.52), (0.33 + off, -0.2 + off)
            ))
            self.assertEqual(page["sheet_border"], self.BORDER)
            self.assertEqual(self.transform(page), transform)
        # Without a phase, exactly.
        page = self.rescaled(self.BORDER)
        self.assertEqual(self.origin(page), (7.55, 1.52))
        self.assertEqual(self.transform(page).xy(*self.MIDDLE),
                         (148.5, 105.0))

    def test_rescaled_sheet_on_a_chosen_paper(self):
        self.assertEqual(
            self.transform(self.rescaled(self.BORDER, (0.33, -0.2)), "A3"),
            pdf2kicad.CoordinateTransform("A3", 1.0, -54.28, -42.11),
        )
        for paper in self.PAPERS:
            width, height = pdf2kicad.PAPER_SIZES[paper]
            for phase in ((0.33, -0.2), (0.0, 0.0), (-0.6349, 0.6349), None):
                transform = self.transform(
                    self.rescaled(self.BORDER, phase), paper
                )
                x, y = transform.xy(*self.MIDDLE)
                # Half a step of the grid.
                delta = 0.635 + 0.005 if phase else 0.005
                with self.subTest(paper=paper, phase=phase):
                    self.assertEqual(transform.paper, paper)
                    self.assertEqual(transform.scale, 1.0)
                    self.assertAlmostEqual(x, width / 2, delta=delta)
                    self.assertAlmostEqual(y, height / 2, delta=delta)

    def test_rescaled_sheet_without_a_border_is_centred_by_its_size(self):
        page = self.rescaled()
        for paper, expected in (("A3", (-7.408, -5.253)),
                                ("A4", (54.092, 38.247))):
            with self.subTest(paper=paper):
                self.assertEqual(self.origin(page, paper), expected)
        self.assertEqual(self.origin(self.rescaled(phase=(0.4, -0.1)), "A3"),
                         (-7.22, -5.18))

    def test_origins_are_rounded_to_a_thousandth(self):
        for phase, expected in (
            ((0.33333, -0.21212), (7.953, 1.058)),
            # The nearest step of the grid is the one below or above.
            ((0.561, -0.39), (8.181, 2.15)), ((0.569, -0.38), (6.919, 0.89)),
        ):
            with self.subTest(phase=phase):
                self.assertEqual(
                    self.origin(self.rescaled(self.BORDER, phase)), expected
                )
        page = self.rescaled(width=405.1847, height=286.4943)
        self.assertEqual(self.origin(page, "A3"), (-7.408, -5.253))

    def test_source_is_the_inverse_of_xy(self):
        numbers = random.Random(815)
        for page in (altium_page(print_scale=1.0), self.rescaled(self.BORDER),
                     self.rescaled(self.BORDER, (0.33333, -0.21212)),
                     self.rescaled(phase=(-0.45678, 0.56789))):
            for paper in self.PAPERS:
                transform = self.transform(page, paper)
                for _ in range(50):
                    point = (numbers.uniform(-60.0, 1200.0),
                             numbers.uniform(-60.0, 900.0))
                    emitted = transform.xy(*point)
                    back = transform.source(*emitted)
                    with self.subTest(paper=paper, point=point):
                        for actual, expected in zip(back, point):
                            self.assertAlmostEqual(actual, expected,
                                                   delta=0.01)
                        self.assertEqual(transform.xy(*back), emitted)
        # Emitted to a hundredth, and found to a thousandth.
        transform = self.transform(
            self.rescaled(self.BORDER, (0.33333, -0.21212))
        )
        self.assertEqual(transform.xy(10.0, 10.0), (2.05, 8.94))
        self.assertEqual(transform.source(2.05, 8.93), (10.003, 9.988))
        self.assertEqual(transform.source(2.0504, 8.9296), (10.003, 9.988))

    def test_paper_of_a_rescaled_sheet(self):
        a3 = {"x0": 13.15, "y0": 7.53, "x1": 406.85, "y1": 289.47}
        page = self.rescaled(a3, width=297.0, height=210.0)
        self.assertEqual(pdf2kicad.detect_paper([page], "auto"), "A3")
        self.assertEqual(pdf2kicad.detect_paper([page], "A4"), "A4")
        # An A4 sheet on a page that is as large as A3 once it is enlarged.
        page = self.rescaled(self.BORDER)
        self.assertEqual(pdf2kicad.detect_paper([page], "auto"), "A4")
        self.assertEqual(pdf2kicad.detect_paper([page], "A3"), "A3")
        # Tabloid is wider than A3 paper, if nearer to it than to A2.
        page = self.rescaled({"x0": 0.0, "y0": 0.0, "x1": 431.8, "y1": 279.4})
        self.assertEqual(pdf2kicad.detect_paper([page], "auto"), "A2")
        # Without a border the page's size decides, as at full size.
        page = self.rescaled()
        self.assertEqual(pdf2kicad.detect_paper([page], "auto"), "A3")
        self.assertEqual(pdf2kicad.detect_paper([page], "A4"), "A4")

    def test_curves_are_drawn_with_both_origins(self):
        transform = self.transform(self.rescaled(self.BORDER, (0.33, -0.2)))
        curve = {"points": [[10.0, 10.0], [11.5, 10.75], [13.0, 12.25]],
                 "color": "#0000ff", "fill": None, "width": 0.254}
        points = "(pts (xy 2.05 8.93) (xy 3.55 9.68) (xy 5.05 11.18))"
        self.assertIn(points, pdf2kicad._graphic_curve(
            pdf2kicad.UuidFactory(b"curve"), transform, curve
        ))
        page = altium_page(curves=[curve])
        rendered = pdf2kicad.render_page(
            pdf2kicad.UuidFactory(b"page"), page, decode_altium_page(page),
            transform, "Example", True,
        )
        self.assertIn('(paper "A4")', rendered)
        self.assertIn(points, rendered)

    def test_wires_on_the_grid_are_emitted_on_multiples_of_50_mil(self):
        for phase in ((0.33, -0.2), (0.33333, -0.63499), (0.0, 0.0005),
                      (-0.05286, 0.62345)):
            page = self.rescaled(self.BORDER, phase)
            for paper in self.PAPERS:
                transform = self.transform(page, paper)
                for step in range(0, 240, 7):
                    start, end = (
                        dict(zip("xy", (
                            round(offset + 1.27 * index, 3)
                            for offset, index in zip(phase, at)
                        )))
                        for at in ((step, step + 3), (step + 10, step + 3))
                    )
                    rendered = synthetic_checks.parse_sexpr(pdf2kicad._wire(
                        pdf2kicad.UuidFactory(b"wire"), transform,
                        {"start": start, "end": end},
                    ))
                    ends = synthetic_checks.children(
                        synthetic_checks.child(rendered, "pts"), "xy"
                    )
                    self.assertEqual(len(ends), 2)
                    with self.subTest(phase=phase, paper=paper, step=step):
                        for _key, *at in ends:
                            for value in at:
                                self.assertEqual(
                                    round(float(value) * 100) % 127, 0
                                )

    @staticmethod
    def printed_sheet(scale, left, top):
        """An A3 sheet printed at ``scale`` on an A4 page, as a PDF.

        ``left`` and ``top`` are where the corner of its paper lies.
        """
        full_size = fitz.open()
        sheet = synthetic._Sheet(full_size, 420.0, 297.0)
        black, navy = synthetic.BLACK, synthetic.ALTIUM_WIRE

        def at(column, row):
            return 13.15 + 1.27 * column, 7.53 + 1.27 * row

        def connect(start, end):
            sheet.line(navy, *at(*start), *at(*end), width=0.254)

        for inset in (0.0, 5.08):
            sheet.rect(13.15 + inset, 7.53 + inset, 406.85 - inset,
                       289.47 - inset, black, width=0.042)
        # The title block.
        for start, end in (((220, 196), (306, 196)), ((220, 206), (306, 206)),
                           ((220, 196), (220, 218))):
            sheet.line(black, *at(*start), *at(*end), width=0.042)
        for label, value, row in (("Title:", "Example Sheet", 201),
                                  ("Rev:", "F", 212)):
            sheet.text(label, *at(222, row), 1.8)
            sheet.text(value, *at(232, row), 1.8, synthetic.ALTIUM_TEXT)
        # A part.  Its first pin has a label, its second a label and, from a
        # junction, a resistor to ground, its third a port and its fourth a
        # no-connect.
        synthetic._altium_box(
            sheet, "U27", "AMP4", (*at(100, 60), *at(116, 78)),
            [(number, name, at(column, row)) for number, name, column, row in (
                ("1", "INA", 96, 62), ("2", "INB", 96, 70),
                ("3", "OUT", 120, 62), ("4", "NC", 120, 70),
            )],
        )
        connect((80, 62), (96, 62))
        connect((80, 70), (96, 70))
        connect((88, 70), (88, 72))
        connect((120, 62), (130, 62))
        for name, row in (("SNS", 62), ("REF", 70)):
            synthetic._altium_net_label(sheet, name, *at(82, row))
        synthetic._altium_junction(sheet, *at(88, 70))
        synthetic._altium_port(sheet, "LINK", *at(130, 62))
        synthetic._altium_no_erc(sheet, *at(120, 70))
        x, y = at(88, 72)
        for start in (y, y + 7.62):
            sheet.line(black, x, start, x, start + 2.54, width=0.254)
        sheet.lines(synthetic.ALTIUM_GRAPHIC, [
            (x - 1.016, y + 2.54), (x + 1.016, y + 2.54),
            (x + 1.016, y + 7.62), (x - 1.016, y + 7.62),
            (x - 1.016, y + 2.54),
        ], width=0.254)
        for value, down in (("R41", 4.2), ("68K", 6.4)):
            sheet.text_at(value, x + 2.0, y + down, 1.8,
                          synthetic.ALTIUM_TEXT, "tiro", valign="middle")
        synthetic._altium_ground(sheet, x, y + 10.16)
        # Wires on many lines of the grid, and a curve.
        for index in range(14):
            connect((20 + 5 * index, 100 + 6 * index),
                    (30 + 5 * index, 100 + 6 * index))
        sheet.hop(*at(60, 40), 3.0, "#008000", 0.254)

        document = fitz.open()
        document.set_metadata({"creator": "Altium Designer"})
        mm = synthetic.MM
        page = document.new_page(width=297 * mm, height=210 * mm)
        page.show_pdf_page(
            fitz.Rect(left * mm, top * mm, (left + 420 * scale) * mm,
                      (top + 297 * scale) * mm),
            full_size,
        )
        return document.tobytes(no_new_id=True)

    @staticmethod
    def convert(pdf, **options):
        """The only sheet as it is written and as KiCad reads it, and the
        page's summary.
        """
        files, summary = pdf2kicad.convert_pdf_bytes(pdf, "board.pdf",
                                                     **options)
        (page,) = summary["pages"]
        text = files[page["sheet_file"]]
        return text, synthetic_checks.read_sheet("board", text), page

    @staticmethod
    def connected_points(sheet):
        """Where what connects on a sheet stands, in hundredths of a mm."""
        return [
            *(end for ends in sheet.wires for end in ends),
            *sheet.junctions, *sheet.no_connects,
            *(at for *_label, at in sheet.labels),
            *(at for *_power, at in sheet.power),
            *(at for *_pin, at in sheet.pins),
        ]

    @staticmethod
    def places(text):
        """Where everything on a sheet stands, in hundredths of a mm, and the
        sheet without that and its paper.
        """
        points = []

        def without_places(node):
            # Library symbols and unplaced fields do not stand on the sheet.
            if (
                not isinstance(node, list)
                or node[0] == "lib_symbols" or "Intersheetrefs" in node
            ):
                return node
            if node[0] in ("at", "xy", "start", "end"):
                points.append(tuple(round(float(value) * 100)
                                    for value in node[1:3]))
                return [node[0], *node[3:]]
            return [without_places(item) for item in node
                    if item[:1] != ["paper"]]

        return points, without_places(synthetic_checks.parse_sexpr(text))

    @staticmethod
    def outer_border(text):
        """The corners of the largest rectangle drawn on a sheet."""
        return max(
            (
                [tuple(map(float, synthetic_checks.child(rectangle, key)[1:]))
                 for key in ("start", "end")]
                for rectangle in synthetic_checks.children(
                    synthetic_checks.parse_sexpr(text), "rectangle"
                )
            ),
            key=lambda corners: math.dist(*corners),
        )

    def assert_border(self, text, middle, size):
        (x0, y0), (x1, y1) = self.outer_border(text)
        self.assertAlmostEqual(x1 - x0, size[0], delta=0.1)
        self.assertAlmostEqual(y1 - y0, size[1], delta=0.1)
        self.assertAlmostEqual((x0 + x1) / 2, middle[0], delta=0.64)
        self.assertAlmostEqual((y0 + y1) / 2, middle[1], delta=0.64)

    def test_sheet_on_a_smaller_paper_is_moved_as_a_whole(self):
        pdf = self.printed_sheet(0.7, 2.7, 0.6)
        for rcl in (False, True):
            text, sheet, summary = self.convert(pdf, use_kicad_rcl=rcl)
            small_text, small, small_summary = self.convert(
                pdf, use_kicad_rcl=rcl, paper="A4"
            )
            with self.subTest(rcl=rcl):
                self.assertEqual(summary["paper"], "A3")
                self.assertIn('(paper "A3")', text)
                self.assertIn('(paper "A4")', small_text)
                self.assertEqual(small_summary, {**summary, "paper": "A4"})
                self.assertEqual(
                    {key: summary[key] for key in (
                        "print_scale", "components", "pins", "wires",
                        "junctions", "no_connects", "global_labels",
                        "local_labels", "power_ports",
                        "standardized_passives",
                    )},
                    {"print_scale": 0.7, "components": 2, "pins": 6,
                     "wires": 18, "junctions": 1, "no_connects": 1,
                     "global_labels": 3, "local_labels": 0, "power_ports": 1,
                     "standardized_passives": int(rcl)},
                )
                self.assertEqual(summary["worksheet"]["title"],
                                 "Example Sheet")

                nets = synthetic_checks.netlist([sheet])
                # No number is printed on the resistor's pins.
                self.assertEqual(
                    {frozenset((part, "" if part == "R41" else pin)
                               for part, pin in net): sorted(names)
                     for net, names in nets.items()},
                    {frozenset({("U27", "1")}): ["SNS"],
                     frozenset({("U27", "2"), ("R41", "")}): ["REF"],
                     frozenset({("R41", "")}): ["GND"],
                     frozenset({("U27", "3")}): ["LINK"],
                     frozenset({("U27", "4")}): []},
                )
                self.assertEqual(synthetic_checks.netlist([small]), nets)
                parts, small_parts = (
                    [(part["reference"], part["value"], sorted(part["pins"]))
                     for part in page.symbols]
                    for page in (sheet, small)
                )
                self.assertEqual(sorted(parts), [
                    ("R41", "68K", ["1", "2"]),
                    ("U27", "AMP4", ["1", "2", "3", "4"]),
                ])
                self.assertEqual(small_parts, parts)

                # What connects is moved exactly, and all the rest up to the
                # rounding of its place.
                (dx, dy), = {
                    (new[0] - old[0], new[1] - old[1])
                    for old, new in zip(
                        self.connected_points(sheet),
                        self.connected_points(small), strict=True,
                    )
                }
                self.assertNotEqual((dx, dy), (0, 0))
                (points, rest), (small_points, small_rest) = (
                    self.places(value) for value in (text, small_text)
                )
                self.assertEqual(small_rest, rest)
                self.assertGreater(len(points), 60)
                for old, new in zip(points, small_points, strict=True):
                    self.assertAlmostEqual(new[0] - old[0], dx, delta=1)
                    self.assertAlmostEqual(new[1] - old[1], dy, delta=1)

                for value, middle in ((text, (210.0, 148.5)),
                                      (small_text, (148.5, 105.0))):
                    self.assert_border(value, middle, (393.7, 281.94))

    def test_wires_of_a_printed_sheet_keep_their_length_and_grid(self):
        pdf = self.printed_sheet(0.7, 2.7, 0.6)
        for paper in ("auto", *self.PAPERS):
            _text, sheet, _summary = self.convert(pdf, paper=paper)
            with self.subTest(paper=paper):
                # As drawn at full size, in steps of the grid.
                self.assertEqual(
                    sorted(math.dist(*ends) / 127 for ends in sheet.wires),
                    [2] + [10] * 15 + [16] * 2,
                )
                for ends in sheet.wires:
                    for value in (*ends[0], *ends[1]):
                        self.assertEqual(value % 127, 0)

    @staticmethod
    def drawn_sheets(*places):
        """A PDF of A4 sheets on A4 pages, each with its scale and place."""
        document = fitz.open()
        for place in places:
            page = AltiumRescaleTests.drawn_sheet(*place)
            document.insert_pdf(page.parent)
        return document.tobytes(no_new_id=True)

    def test_every_page_has_its_own_scale_and_place(self):
        files, summary = pdf2kicad.convert_pdf_bytes(
            self.drawn_sheets((1.0,), (0.733, 30.0, 20.0), (0.5,), (1.0,)),
            "board.pdf", flavor="altium",
        )
        for page, scale in zip(summary["pages"], (1.0, 0.733, 0.5, 1.0),
                               strict=True):
            self.assertAlmostEqual(page["print_scale"], scale, delta=0.0002)
        self.assertEqual(
            [page["paper"] for page in summary["pages"]], ["A4"] * 4
        )
        sheets = [files[page["sheet_file"]] for page in summary["pages"]]
        for index in (1, 2):
            self.assert_border(sheets[index], (148.5, 105.0), (292.1, 193.04))
        # A full-size page is 2.54 mm further left and up than it is drawn.
        for index in (0, 3):
            (x0, y0), (x1, y1) = self.outer_border(sheets[index])
            for actual, drawn in ((x0, 2.45), (y0, 8.48), (x1, 294.55),
                                  (y1, 201.52)):
                self.assertAlmostEqual(actual, drawn - 2.54, delta=0.04)

    def test_summary_gives_the_print_scale(self):
        small = self.printed_sheet(0.733, -5.0, -4.0)
        for pdf, flavor, scales in (
            (small, "auto", [0.733]),
            (small, "orcad", [1.0]),
            (self.drawn_sheets((1.0,)), "altium", [1.0]),
            (synthetic.altium_schematic().pdf, "auto", [1.0, 1.0]),
            (synthetic.orcad_schematic().pdf, "auto", [1.0, 1.0]),
        ):
            _files, summary = pdf2kicad.convert_pdf_bytes(
                pdf, "board.pdf", flavor=flavor
            )
            with self.subTest(flavor=flavor):
                self.assertEqual(
                    [page["print_scale"] for page in summary["pages"]], scales
                )

    def test_print_scale_is_rounded_in_the_summary(self):
        with mock.patch.object(
            pdf_dump, "estimate_print_scale",
            return_value=pdf_dump.PrintScale(0.51236789),
        ):
            _files, summary = pdf2kicad.convert_pdf_bytes(
                self.drawn_sheets((1.0,)), "board.pdf", flavor="altium"
            )
        (page,) = summary["pages"]
        self.assertEqual(page["print_scale"], 0.5124)
        # Without a border the paper is the one nearest to the enlarged page.
        self.assertEqual(page["paper"], "A2")


class PrintScaleOptionTests(unittest.TestCase):
    """The print scale the user gave for the sheets of an Altium PDF."""

    RANGE = "The print scale must be auto or a factor from 0.1 to 1."
    FLAVOR = ("A print scale can only be given for an Altium PDF; this one "
              "was read as OrCAD.")
    # What is given for a print at 0.733 without a border, and its scale.
    GIVEN = (
        ((), 1.0), (("--print-scale", "auto"), 1.0),
        (("--print-scale", "1"), 1.0), (("--print-scale", "0.733"), 0.733),
        (("--print-scale=0.73",), 0.733),
    )

    @staticmethod
    def page(*borders, wires=()):
        return altium_page(
            lines=[*wires,
                   *(side for border in borders for side in border[0])],
            rectangles=[box for border in borders for box in border[1]],
        )

    @staticmethod
    def wires(scale, moved=0):
        """Wires printed at ``scale``, ``moved`` of their ends off the grid.

        The grid's phase is 0.4 in x and -0.2 in y.
        """
        return altium_wires(
            printed_grid(40, scale, start=20.72, step=2, moved=moved),
            printed_grid(40, scale, start=20.12, step=2, moved=moved),
        )

    def assert_scale(self, page, factor, scale, delta=0.0005, border=None,
                     phase=False):
        """The page's scale, the border it is told by and if it has a phase.

        ``border`` is one that ``altium_border`` gave, of rectangles.
        """
        before = copy.deepcopy(page)
        printed = pdf_dump.estimate_print_scale(page, factor)
        self.assertEqual(page, before)
        self.assertAlmostEqual(printed.scale, scale, delta=delta)
        self.assertEqual(
            printed.border,
            border and tuple(border[1][0][key]
                             for key in ("x0", "y0", "x1", "y1")),
        )
        if phase:
            self.assertAlmostEqual(printed.phase[0], 0.4, delta=0.01)
            self.assertAlmostEqual(printed.phase[1], -0.2, delta=0.01)
        else:
            self.assertIsNone(printed.phase)

    def assert_scales(self, pages, scale):
        self.assertTrue(pages)
        for page in pages:
            self.assertAlmostEqual(page["print_scale"], scale, delta=0.0005)

    def test_a_factor_of_one_leaves_the_page_as_printed(self):
        for scale in (0.5, 0.96, 0.995, 1.0):
            for page in (
                self.page(altium_border(scale), wires=self.wires(scale)),
                self.page(altium_border(scale)),
                self.page(wires=self.wires(scale)),
            ):
                for factor in (1, 1.0):
                    with self.subTest(scale=scale, factor=factor):
                        self.assertEqual(
                            pdf_dump.estimate_print_scale(page, factor),
                            pdf_dump.PrintScale(),
                        )
        # One a little smaller does not.
        self.assert_scale(self.page(), 0.999, 0.999, delta=0)

    def test_a_factor_that_ends_at_full_size_leaves_the_page_as_printed(self):
        for factor, scale in (
            (0.995, 1.0), (0.995, 0.9996), (0.9995, 0.9996),
            # Enlarged, but within 1 % of the factor.
            (0.995, 1.004), (0.999, 1.008),
        ):
            border, wires = altium_border(scale), self.wires(scale)
            for page in (
                self.page(wires=wires), self.page(border),
                self.page(border, wires=wires),
                # These wires are off the grid.
                self.page(border, wires=self.wires(scale, moved=20)),
            ):
                with self.subTest(factor=factor, scale=scale):
                    self.assertEqual(
                        pdf_dump.estimate_print_scale(page, factor),
                        pdf_dump.PrintScale(),
                    )
        # Nothing refines these.
        for factor in (0.9995, 0.9999):
            self.assertEqual(
                pdf_dump.estimate_print_scale(self.page(), factor),
                pdf_dump.PrintScale(),
            )

    def test_a_factor_that_ends_below_full_size_rescales_the_page(self):
        self.assert_scale(self.page(), 0.9994, 0.9994, delta=0)
        for factor, scale in ((0.9994, 0.9994), (0.995, 0.9994),
                              (0.9999, 0.9994), (0.9999, 0.995),
                              (0.96, 0.96)):
            border, wires = altium_border(scale), self.wires(scale)
            with self.subTest(factor=factor, scale=scale):
                self.assert_scale(self.page(border), factor, scale,
                                  delta=0.00005, border=border)
                self.assert_scale(
                    self.page(border, wires=self.wires(scale, moved=20)),
                    factor, scale, delta=0.00005, border=border,
                )
                self.assert_scale(self.page(wires=wires), factor, scale,
                                  delta=0.00005, phase=True)
                self.assert_scale(self.page(border, wires=wires), factor,
                                  scale, delta=0.00005, border=border,
                                  phase=True)

    def test_a_factor_near_one_changes_nothing_at_full_size(self):
        # By its border, the first is printed a hair below full size.
        for printed in ({"align": (0.3, 0.0)}, {"border": False}):
            pdf = synthetic.altium_print_schematic(**printed).pdf
            for factor in (0.995, 0.9995):
                with self.subTest(factor=factor, **printed):
                    self.assertEqual(
                        pdf2kicad.convert_pdf_bytes(
                            pdf, "board.pdf", print_scale=factor
                        ),
                        pdf2kicad.convert_pdf_bytes(pdf, "board.pdf"),
                    )

    def test_the_border_gives_the_scale_and_the_wires_the_phase(self):
        border = altium_border(0.733)
        for factor in (0.735, 0.733, 0.73):
            with self.subTest(factor=factor):
                self.assert_scale(
                    self.page(border, wires=self.wires(0.733)), factor, 0.733,
                    border=border, phase=True,
                )
                self.assert_scale(self.page(border), factor, 0.733,
                                  delta=0.0001, border=border)

    def test_a_border_within_one_percent_of_the_factor_counts(self):
        border = altium_border(0.5)
        for too_large in (1.009, 0.991):
            with self.subTest(too_large=too_large):
                self.assert_scale(self.page(border), 0.5 / too_large, 0.5,
                                  delta=0.0001, border=border)
        for too_large in (1.011, 0.989):
            factor = 0.5 / too_large
            with self.subTest(too_large=too_large):
                self.assert_scale(self.page(border), factor, factor, delta=0)

    def test_a_border_of_another_scale_does_not_count(self):
        border = altium_border(0.5)
        for page in (self.page(border),
                     self.page(border, wires=self.wires(0.5))):
            self.assert_scale(page, 0.733, 0.733, delta=0)
        # Nor does it keep one that counts from counting.
        wide, narrow = altium_border(0.733), border
        for borders in ((wide, narrow), (narrow, wide)):
            page = self.page(*borders)
            self.assertEqual(pdf_dump.estimate_print_scale(page),
                             pdf_dump.PrintScale())
            self.assert_scale(page, 0.73, 0.733, delta=0.0001, border=wide)
            self.assert_scale(page, 0.5, 0.5, delta=0.0001, border=narrow)

    def test_a_border_counts_whatever_its_scale(self):
        for name, style in ALTIUM_SHEETS.items():
            for scale in (0.1, 0.2, 0.295, 0.305, 0.955, 0.96, 0.99):
                with self.subTest(name, scale=scale):
                    border = altium_border(scale, style)
                    self.assert_scale(self.page(border), scale, scale,
                                      border=border)
                    page = self.page(
                        altium_border(scale, style, drawn=("lines", "lines"))
                    )
                    printed = pdf_dump.estimate_print_scale(page, scale)
                    self.assertAlmostEqual(printed.scale, scale, delta=0.0005)
                    self.assertIsNotNone(printed.border)
        border = altium_border(0.96)
        self.assert_scale(self.page(border, wires=self.wires(0.96)), 0.96,
                          0.96, border=border, phase=True)

    def test_the_size_filter_keeps_the_smallest_border(self):
        for factor in (0.1, 0.2, 0.3, 0.99):
            for drawn in ("rectangle", "lines"):
                for too_wide in (0.004, -0.004):
                    page = self.page(altium_border(
                        factor * 0.991, ALTIUM_SHEETS["A"],
                        too_wide=too_wide, further_in=0.099,
                        drawn=(drawn, drawn),
                    ))
                    # Lines end short of their corners.
                    for side in page["lines"]:
                        key = "x" if side["y1"] == side["y2"] else "y"
                        low, high = sorted((key + "1", key + "2"),
                                           key=side.__getitem__)
                        side[low] += 0.06
                        side[high] -= 0.06
                    with self.subTest(factor=factor, drawn=drawn,
                                      too_wide=too_wide):
                        printed = pdf_dump.estimate_print_scale(page, factor)
                        self.assertIsNotNone(printed.border)

    def test_the_size_filter_grows_with_the_factor(self):
        for factor, shortest in (
            (None, (68.0, 53.0)), (0.1, (21.533, 16.783)),
            (0.3, (64.6, 50.35)), (0.9, (193.8, 151.05)),
        ):
            width, height = shortest
            lines = [
                *(altium_line("#000000", 10.0, 10.0, 10.0 + length, 10.0)
                  for length in (width - 0.01, width + 0.01)),
                *(altium_line("#000000", 10.0, 10.0, 10.0, 10.0 + length)
                  for length in (height - 0.01, height + 0.01)),
            ]
            with mock.patch.object(pdf_dump, "_large_sides",
                                   wraps=pdf_dump._large_sides) as filtered:
                pdf_dump.estimate_print_scale(altium_page(lines=lines),
                                              factor)
            (call,) = filtered.call_args_list
            with self.subTest(factor=factor):
                self.assertEqual(
                    pdf_dump._large_sides(*call.args, **call.kwargs),
                    (lines[1:2], lines[3:]),
                )

    def test_wires_refine_the_factor_without_a_border(self):
        for factor in (0.735, 0.733, 0.73, 0.733 * 1.009, 0.733 * 0.991):
            with self.subTest(factor=factor):
                self.assert_scale(self.page(wires=self.wires(0.733)), factor,
                                  0.733, phase=True)
        self.assert_scale(self.page(wires=self.wires(0.2)), 0.2, 0.2,
                          phase=True)

    def test_the_factor_holds_where_no_wires_refine_it(self):
        for page, factor in (
            (self.page(), 0.735),
            # Too few wires, and wires on the grid of another scale.
            (self.page(wires=self.wires(0.733)[:5]), 0.735),
            (self.page(wires=self.wires(0.733)), 0.75),
        ):
            with self.subTest(factor=factor):
                self.assert_scale(page, factor, factor, delta=0)

    def test_a_dozen_wire_ends_refine_the_factor(self):
        xs = printed_grid(12, 0.498, start=20.72, step=5)
        ys = printed_grid(12, 0.498, start=20.12, step=5)
        self.assert_scale(self.page(wires=altium_wires(xs, ys)), 0.5, 0.498,
                          delta=0.0001, phase=True)
        for fewer_xs, fewer_ys in ((xs[:11], ys), (xs, ys[:11])):
            self.assert_scale(
                self.page(wires=altium_wires(fewer_xs, fewer_ys)), 0.5, 0.5,
                delta=0,
            )

    def test_wires_off_the_grid_do_not_refine_the_factor(self):
        # Fits of 0.65 and 0.55.
        for moved, refine in ((7, True), (9, False)):
            with self.subTest(moved=moved):
                self.assert_scale(
                    self.page(wires=self.wires(0.733, moved)), 0.735,
                    0.733 if refine else 0.735, delta=0.0002, phase=refine,
                )

    def test_wires_refine_the_scale_of_the_border(self):
        # They are 1.8 % off the factor, but less than 1 % off the border.
        border = altium_border(0.733 * 1.009)
        self.assert_scale(
            self.page(border, wires=self.wires(0.733)),
            0.733 * 1.009 * 1.009, 0.733, delta=0.0001, border=border,
            phase=True,
        )

    def test_wires_on_the_full_size_grid_do_not_contradict_the_factor(self):
        border, wires = altium_border(0.75), self.wires(1.0)
        page = self.page(border, wires=wires)
        # Without a factor they contradict the border.
        self.assertEqual(pdf_dump.estimate_print_scale(page),
                         pdf_dump.PrintScale())
        self.assert_scale(page, 0.75, 0.75, delta=0.0001, border=border)
        self.assert_scale(self.page(wires=wires), 0.75, 0.75, delta=0)

    def test_the_widest_border_near_the_factor_counts(self):
        # The second two differ by 1.4 %; the third are of two styles.
        for factor, wide, narrow, scale in (
            (0.502, altium_border(0.504), altium_border(0.5), 0.504),
            (0.5, altium_border(0.5035), altium_border(0.4965), 0.5035),
            (0.5, altium_border(0.497, ALTIUM_SHEETS["A3"]),
             altium_border(0.503), 0.497),
        ):
            for borders in ((wide, narrow), (narrow, wide)):
                with self.subTest(scale=scale):
                    self.assert_scale(self.page(*borders), factor, scale,
                                      delta=0.0001, border=wide)

    def test_several_sheets_on_a_page_have_no_border(self):
        for middles in (
            ((75.0, 105.0), (225.0, 105.0)),
            ((225.0, 105.0), (75.0, 105.0)),
            ((148.5, 55.0), (148.5, 155.0)),
            ((148.5, 155.0), (148.5, 55.0)),
        ):
            borders = [altium_border(0.5, middle=middle)
                       for middle in middles]
            with self.subTest(middles=middles):
                self.assert_scale(self.page(*borders), 0.503, 0.503, delta=0)
                # The wires refine the factor as on a page without one.
                self.assert_scale(
                    self.page(*borders, wires=self.wires(0.5)), 0.503, 0.5,
                    delta=0.0001, phase=True,
                )

    def test_a_sheet_of_another_scale_beside_the_border_is_ignored(self):
        border = altium_border(0.5, middle=(75.0, 105.0))
        beside = altium_border(0.45, ALTIUM_SHEETS["A3"],
                               middle=(255.0, 105.0))
        page = self.page(border, beside)
        self.assertEqual(
            len(pdf_dump._altium_borders(page, (100.0, 80.0))), 2
        )
        self.assert_scale(page, 0.5, 0.5, delta=0.0001, border=border)
        self.assert_scale(page, 0.45, 0.45, delta=0.0001, border=beside)

    def test_auto_or_a_number_is_parsed(self):
        self.assertIsNone(pdf_dump.parse_print_scale("auto"))
        for text, factor in (("0.733", 0.733), ("1", 1.0), (".5", 0.5),
                             ("1.01", 1.01)):
            with self.subTest(text=text):
                self.assertEqual(pdf_dump.parse_print_scale(text), factor)
        for text in ("0,7", "73%", "0.7x", "half", ""):
            with self.subTest(text=text):
                with self.assertRaises(argparse.ArgumentTypeError) as caught:
                    pdf_dump.parse_print_scale(text)
                self.assertEqual(str(caught.exception), self.RANGE)

    def assert_refused(self, message, pdf, factor, **options):
        with mock.patch.object(
            pdf_dump, "dump_page", side_effect=AssertionError("dumped")
        ):
            with self.assertRaises(pdf2kicad.ConversionError) as caught:
                pdf2kicad.convert_pdf_bytes(
                    pdf, "board.pdf", print_scale=factor, **options
                )
        self.assertEqual(str(caught.exception), message)

    def test_a_factor_out_of_range_is_refused(self):
        altium = synthetic.altium_schematic().pdf
        orcad = synthetic.orcad_schematic().pdf
        for factor in (0.099, 1.01, 0, -0.5, 73, math.inf, math.nan):
            with self.subTest(factor=factor):
                self.assert_refused(self.RANGE, altium, factor)
                # The range comes first.
                self.assert_refused(self.RANGE, orcad, factor)

    def test_a_factor_for_an_orcad_pdf_is_refused(self):
        altium = synthetic.altium_schematic().pdf
        orcad = synthetic.orcad_schematic().pdf
        for factor in (0.733, 0.1, 1):
            with self.subTest(factor=factor):
                self.assert_refused(self.FLAVOR, orcad, factor)
                self.assert_refused(self.FLAVOR, vector_pdf_bytes(), factor)
                self.assert_refused(self.FLAVOR, altium, factor,
                                    flavor="orcad")

    def test_a_pdf_that_cannot_be_read_is_refused_first(self):
        self.assert_refused('"board.pdf" is not a readable PDF.', b"", 73)

    def test_a_factor_is_taken_for_every_pdf_read_as_altium(self):
        for pdf in (synthetic.altium_schematic().pdf, vector_pdf_bytes()):
            for factor in (0.1, 0.7, 1):
                _files, summary = pdf2kicad.convert_pdf_bytes(
                    pdf, "board.pdf", flavor="altium", print_scale=factor
                )
                with self.subTest(factor=factor):
                    for page in summary["pages"]:
                        self.assertAlmostEqual(page["print_scale"], factor,
                                               delta=0.01 * factor)

    def test_no_factor_changes_nothing(self):
        for pdf in (synthetic.orcad_schematic().pdf,
                    synthetic.altium_schematic().pdf,
                    synthetic.altium_print_schematic((0.733, 0.5)).pdf):
            for flavor in ("auto", "orcad", "altium"):
                with self.subTest(flavor=flavor):
                    self.assertEqual(
                        pdf2kicad.convert_pdf_bytes(
                            pdf, "board.pdf", flavor=flavor, print_scale=None
                        ),
                        pdf2kicad.convert_pdf_bytes(
                            pdf, "board.pdf", flavor=flavor
                        ),
                    )

    def test_a_factor_of_one_converts_as_without_rescaling(self):
        pdf = synthetic.altium_print_schematic((0.733, 0.5)).pdf
        automatic = pdf2kicad.convert_pdf_bytes(pdf, "board.pdf")
        with mock.patch.object(pdf_dump, "estimate_print_scale",
                               return_value=pdf_dump.PrintScale()):
            as_printed = pdf2kicad.convert_pdf_bytes(pdf, "board.pdf")
        self.assertNotEqual(automatic, as_printed)
        for factor in (1, 1.0):
            self.assertEqual(
                pdf2kicad.convert_pdf_bytes(pdf, "board.pdf",
                                            print_scale=factor),
                as_printed,
            )

    def test_a_print_without_a_border_has_the_nets_it_is_drawn_with(self):
        checks = synthetic_checks.AltiumPrintTests()
        for scale, factor, paper in ((0.733, 0.73, "A3"),
                                     (0.5, 0.496, "A2")):
            checks.schematic = synthetic.altium_print_schematic(
                scales=(scale, scale), border=False
            )
            for rcl in (False, True):
                with self.subTest(scale=scale, rcl=rcl):
                    _files, summary, sheets = synthetic_checks.convert(
                        checks.schematic, print_scale=factor,
                        use_kicad_rcl=rcl,
                    )
                    checks.assert_connectivity(sheets)
                    for sheet in sheets:
                        checks.assert_wires_on_the_grid(sheet)
                    for page in summary["pages"]:
                        self.assertAlmostEqual(page["print_scale"], scale,
                                               delta=0.0005)
                        # That of the enlarged page.
                        self.assertEqual(page["paper"], paper)

    def test_every_page_is_told_by_its_own_border(self):
        pdf = synthetic.altium_print_schematic((0.733, 0.5)).pdf
        for factor, scales, papers in (
            (0.73, (0.733, 0.73), ("A4", "A3")),
            (0.5, (0.5, 0.5), ("A2", "A4")),
        ):
            _files, summary = pdf2kicad.convert_pdf_bytes(
                pdf, "board.pdf", print_scale=factor
            )
            for page, scale, paper in zip(summary["pages"], scales, papers,
                                          strict=True):
                with self.subTest(factor=factor, page=page["page"]):
                    self.assertAlmostEqual(page["print_scale"], scale,
                                           delta=0.0005)
                    self.assertEqual(page["paper"], paper)

    def test_a_factor_can_be_given_with_a_path(self):
        pdf = synthetic.altium_print_schematic((0.5, 0.5), border=False).pdf
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "board.pdf"
            path.write_bytes(pdf)
            converted = pdf2kicad.convert_pdf(path, print_scale=0.5)
        self.assertEqual(
            converted,
            pdf2kicad.convert_pdf_bytes(pdf, "board.pdf", print_scale=0.5),
        )
        self.assert_scales(converted[1]["pages"], 0.5)

    @staticmethod
    def run_main(main, pdf, *arguments):
        """Run a command on a PDF in an empty directory.

        Returns its status, what it writes to stdout and stderr, and whether
        it writes files.
        """
        stdout, stderr = io.StringIO(), io.StringIO()
        status = 0
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "board.pdf"
            path.write_bytes(pdf)
            argv = ["command", str(path), *arguments]
            if main is pdf2kicad.main:
                argv += [str(Path(directory) / "out"), "--summary-json"]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(sys, "stdout", stdout), \
                    mock.patch.object(sys, "stderr", stderr):
                try:
                    main()
                except SystemExit as stopped:
                    status = stopped.code
            written = len(list(Path(directory).iterdir())) > 1
        return status, stdout.getvalue(), stderr.getvalue(), written

    def test_the_converter_takes_the_option(self):
        pdf = synthetic.altium_print_schematic((0.733, 0.733),
                                               border=False).pdf
        for arguments, scale in self.GIVEN:
            status, stdout, _stderr, written = self.run_main(
                pdf2kicad.main, pdf, *arguments
            )
            with self.subTest(arguments=arguments):
                self.assertEqual((status, written), (0, True))
                self.assert_scales(json.loads(stdout)["pages"], scale)

    def test_the_dump_takes_the_option(self):
        pdf = synthetic.altium_print_schematic((0.733, 0.733),
                                               border=False).pdf
        for arguments, scale in self.GIVEN:
            for others in ((), ("--decode",), ("--page", "2"),
                           ("--decode", "--page", "2")):
                status, stdout, _stderr, _written = self.run_main(
                    pdf_dump.main, pdf, *arguments, *others
                )
                with self.subTest(arguments=arguments, others=others):
                    self.assertEqual(status, 0)
                    pages = json.loads(stdout)["pages"]
                    self.assertEqual(len(pages), 1 if "--page" in others
                                     else 2)
                    self.assert_scales(pages, scale)
                    for page in pages:
                        self.assertAlmostEqual(page["width"], 297 / scale,
                                               delta=0.3)
                        self.assertEqual("decoded" in page,
                                         "--decode" in others)

    def test_a_raw_dump_is_not_rescaled(self):
        pdf = synthetic.altium_print_schematic((0.733, 0.5)).pdf
        plain, dumped = (
            self.run_main(pdf_dump.main, pdf, "--raw", *arguments)
            for arguments in ((), ("--print-scale", "0.73"))
        )
        self.assertEqual((plain[0], dumped[0]), (0, 0))
        plain, dumped = (json.loads(run[1])["pages"]
                         for run in (plain, dumped))
        self.assertEqual(dumped, plain)
        self.assertNotIn("print_scale", dumped[0])

    def test_commands_refuse_a_factor_that_cannot_be_used(self):
        altium = synthetic.altium_schematic().pdf
        orcad = synthetic.orcad_schematic().pdf
        for pdf, arguments, message in (
            (altium, ("--print-scale", "0.099"), self.RANGE),
            (altium, ("--print-scale", "1.01"), self.RANGE),
            (altium, ("--print-scale", "nan"), self.RANGE),
            (orcad, ("--print-scale", "1.01"), self.RANGE),
            (orcad, ("--print-scale", "0.733"), self.FLAVOR),
            (orcad, ("--print-scale", "1"), self.FLAVOR),
            (altium, ("--print-scale", "1", "--flavor", "orcad"),
             self.FLAVOR),
        ):
            with self.subTest(arguments=arguments):
                status, stdout, stderr, written = self.run_main(
                    pdf2kicad.main, pdf, *arguments
                )
                self.assertEqual((status, stdout, written), (1, "", False))
                self.assertTrue(stderr.endswith(f"\nError: {message}\n"),
                                stderr)
            for others in ((), ("--decode",), ("--raw",), ("--page", "1")):
                with self.subTest(arguments=arguments, others=others):
                    status, stdout, stderr, _written = self.run_main(
                        pdf_dump.main, pdf, *arguments, *others
                    )
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertTrue(stderr.endswith(f": error: {message}\n"),
                                    stderr)

    def test_commands_refuse_what_is_neither_auto_nor_a_number(self):
        pdf = synthetic.altium_schematic().pdf
        for main in (pdf2kicad.main, pdf_dump.main):
            status, stdout, stderr, written = self.run_main(
                main, pdf, "--print-scale", "0,7"
            )
            with self.subTest(module=main.__module__):
                self.assertEqual((status, stdout, written), (2, "", False))
                self.assertTrue(
                    stderr.endswith(
                        f": error: argument --print-scale: {self.RANGE}\n"
                    ),
                    stderr,
                )

    def test_commands_take_auto_for_an_orcad_pdf(self):
        pdf = synthetic.orcad_schematic().pdf
        for main in (pdf2kicad.main, pdf_dump.main):
            plain, automatic = (
                self.run_main(main, pdf, *arguments)
                for arguments in ((), ("--print-scale", "auto"))
            )
            with self.subTest(module=main.__module__):
                self.assertEqual((plain[0], automatic[0]), (0, 0))
                self.assertEqual(json.loads(automatic[1])["pages"],
                                 json.loads(plain[1])["pages"])

    def test_help_lists_the_option(self):
        pdf = synthetic.altium_schematic().pdf
        for main in (pdf2kicad.main, pdf_dump.main):
            status, stdout, _stderr, _written = self.run_main(
                main, pdf, "--help"
            )
            with self.subTest(module=main.__module__):
                self.assertEqual(status, 0)
                self.assertIn("--print-scale auto|FACTOR", stdout)


def wire(x1, y1, x2, y2):
    return {"start": {"x": x1, "y": y1}, "end": {"x": x2, "y": y2}}


def exhaustive_nearest_wire_point(points, wires, max_distance):
    """The wire search with no prefilter: every point against every wire."""
    best = None
    for point in points:
        for candidate in wires:
            a = (candidate["start"]["x"], candidate["start"]["y"])
            b = (candidate["end"]["x"], candidate["end"]["y"])
            dist, nearest = pdf2kicad._point_to_segment(point, a, b)
            if dist <= max_distance and (best is None or dist < best[0]):
                best = (dist, nearest, candidate)
    return best


class WireProximityTests(unittest.TestCase):
    def random_geometry(self, seed):
        rng = random.Random(seed)
        wires = []
        for _ in range(60):
            x, y = rng.uniform(0, 100), rng.uniform(0, 100)
            kind = rng.randrange(4)
            if kind == 0:
                wires.append(wire(x, y, x + rng.uniform(-30, 30), y))
            elif kind == 1:
                wires.append(wire(x, y, x, y + rng.uniform(-30, 30)))
            elif kind == 2:
                wires.append(wire(
                    x, y, x + rng.uniform(-9, 9), y + rng.uniform(-9, 9)
                ))
            else:
                wires.append(wire(x, y, x, y))
        points = [
            (rng.uniform(-5, 105), rng.uniform(-5, 105)) for _ in range(80)
        ]
        return points, wires

    def test_nearest_wire_point_matches_exhaustive_search(self):
        for seed in range(5):
            points, wires = self.random_geometry(seed)
            for max_distance in (0.25, 2.0, 8.0):
                for point in points:
                    self.assertEqual(
                        pdf2kicad._nearest_wire_point(
                            [point], wires, max_distance
                        ),
                        exhaustive_nearest_wire_point(
                            [point], wires, max_distance
                        ),
                    )
                self.assertEqual(
                    pdf2kicad._nearest_wire_point(points, wires, max_distance),
                    exhaustive_nearest_wire_point(points, wires, max_distance),
                )

    def test_point_on_any_wire_matches_exhaustive_search(self):
        for seed in range(5):
            points, wires = self.random_geometry(seed)
            for tolerance in (0.08, 0.3, 3.0):
                for point in points:
                    self.assertEqual(
                        pdf2kicad._point_on_any_wire(point, wires, tolerance),
                        exhaustive_nearest_wire_point(
                            [point], wires, tolerance
                        ),
                    )

    def test_wire_exactly_at_the_distance_limit_is_found(self):
        horizontal = wire(10.0, 20.0, 30.0, 20.0)
        for point in ((20.0, 22.0), (8.0, 20.0), (32.0, 20.0), (20.0, 18.0)):
            hit = pdf2kicad._nearest_wire_point([point], [horizontal], 2.0)
            self.assertIsNotNone(hit, point)
            self.assertIs(hit[2], horizontal)

    def test_distant_wires_are_not_measured(self):
        near = wire(10.0, 10.0, 20.0, 10.0)
        far = [wire(100.0 + i, 50.0, 100.0 + i, 90.0) for i in range(50)]
        with mock.patch.object(
            pdf2kicad, "_point_to_segment", wraps=pdf2kicad._point_to_segment
        ) as measured:
            hit = pdf2kicad._nearest_wire_point(
                [(15.0, 10.2)], far + [near], 0.5
            )
            on_wire = pdf2kicad._point_on_any_wire(
                (15.0, 10.1), far + [near], 0.16
            )
        self.assertIs(hit[2], near)
        self.assertIs(on_wire[2], near)
        self.assertEqual(measured.call_count, 2)


class AssignValuesWireLabelTests(unittest.TestCase):
    @staticmethod
    def text(value, x0, y0, x1, y1):
        return {
            "text": value,
            "color": "#000000",
            "x": x0,
            "y": y0,
            "x1": x1,
            "y1": y1,
            "size": 1.0,
            "angle": 0,
        }

    def test_wire_label_test_runs_once_per_text_not_per_component(self):
        references = [
            self.text(f"U{index}", 10.0 * index, 10.0, 10.0 * index + 2, 11.0)
            for index in range(1, 5)
        ]
        net_label = self.text("NET_A", 60.0, 48.84, 64.0, 49.84)
        value = self.text("LM358", 10.0, 11.5, 14.0, 12.5)
        page = {
            "lines": [],
            "rectangles": [],
            "curves": [],
            "texts": references + [net_label, value],
            "decoded": {"wires": [wire(55.0, 50.0, 80.0, 50.0)]},
        }
        components = [
            {
                "reference": reference["text"],
                "reference_text": reference,
                "bbox": {
                    "x0": reference["x"], "y0": 12.0,
                    "x1": reference["x"] + 5.0, "y1": 17.0,
                },
                "body_lines": [],
                "pins": [],
            }
            for reference in references
        ]
        with mock.patch.object(
            pdf2kicad,
            "_nearest_wire_point",
            wraps=pdf2kicad._nearest_wire_point,
        ) as searched:
            pdf2kicad.assign_values(page, components, set())

        self.assertEqual(components[0]["value"], "LM358")
        self.assertNotIn("NET_A", [c["value"] for c in components])
        # NET_A and LM358 both look like labels; each is tested against the
        # wires once, however many components there are.
        self.assertEqual(searched.call_count, 2)

    def rotated_neighbours(self, angle, wires, flavor=None):
        """What becomes of a text beside U7's designator, at the same angle.

        The text is 6 mm long and 2.198 mm wide; its anchor is at (50, 50).
        """
        text = LocalLabelTests.alias("SYN_AMP", angle)
        reference = LocalLabelTests.alias(
            "U7", angle, origin=LocalLabelTests.placed(angle, 0.0, -2.6)
        )
        for item in (text, reference):
            item["font"] = "Times New Roman"
        xs, ys = (
            sorted(values) for values in zip(
                LocalLabelTests.placed(angle, -6.0, 4.0),
                LocalLabelTests.placed(angle, 14.0, 12.0),
            )
        )
        part = {
            "reference": "U7",
            "reference_text": reference,
            "bbox": {"x0": xs[0], "y0": ys[0], "x1": xs[1], "y1": ys[1]},
            "body_lines": [],
            "pins": [],
        }
        page = {
            "lines": [], "rectangles": [], "curves": [],
            "texts": [reference, text],
            "decoded": {"wires": wires},
        }
        if flavor:
            page["flavor"] = flavor
        consumed = {pdf2kicad._text_key(reference)}
        pdf2kicad.assign_values(page, [part], consumed)
        labels = pdf2kicad.decode_local_labels(page, wires, consumed)
        return part["value"], [label["name"] for label in labels]

    def test_rotated_label_on_its_wire_is_not_a_value(self):
        for angle in LocalLabelTests.READING:
            with self.subTest(angle=angle):
                self.assertEqual(
                    self.rotated_neighbours(
                        angle, [LocalLabelTests.wire_along(angle)]
                    ),
                    ("U", ["SYN_AMP"]),
                )

    def test_rotated_value_beside_a_wire_is_not_a_label(self):
        # The wire touches the value's far side, or passes its baseline.
        for angle in LocalLabelTests.READING:
            for below in (-1.534 * 1.6, 0.8):
                with self.subTest(angle=angle, below=below):
                    self.assertEqual(
                        self.rotated_neighbours(
                            angle, [LocalLabelTests.wire_along(angle, below)]
                        ),
                        ("SYN_AMP", []),
                    )

    def test_rotated_altium_value_is_not_read_as_a_capture_label(self):
        for angle in (90, 180, 270):
            with self.subTest(angle=angle):
                value, _labels = self.rotated_neighbours(
                    angle, [LocalLabelTests.wire_along(angle)], "altium"
                )
                self.assertEqual(value, "SYN_AMP")


def vector_pdf_bytes(pages=1):
    """A small vector PDF: two strokes and one text span on every page."""
    doc = fitz.open()
    for index in range(pages):
        page = doc.new_page(width=842, height=595)
        page.draw_line((100, 100), (200, 100), color=(0, 0, 1), width=0.5)
        page.draw_line((200, 100), (200, 180), color=(0, 0, 1), width=0.5)
        page.insert_text((110, 90), f"NET{index}", fontsize=8)
    return doc.tobytes()


class ConvertBytesTests(unittest.TestCase):
    def test_project_is_named_after_the_given_file_name(self):
        files, summary = pdf2kicad.convert_pdf_bytes(
            vector_pdf_bytes(), "My Board.pdf"
        )
        self.assertEqual(summary["project"], "My_Board")
        self.assertIn("My_Board.kicad_pro", files)
        self.assertIn("My_Board.kicad_sch", files)

    def test_path_entry_point_gives_the_same_result(self):
        pdf_bytes = vector_pdf_bytes(pages=2)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "demo.pdf"
            path.write_bytes(pdf_bytes)
            from_path = pdf2kicad.convert_pdf(path, use_kicad_rcl=True)
        from_bytes = pdf2kicad.convert_pdf_bytes(
            pdf_bytes, "demo.pdf", use_kicad_rcl=True
        )
        self.assertEqual(from_path, from_bytes)

    def test_progress_is_reported_once_per_page_in_order(self):
        calls = []
        pdf2kicad.convert_pdf_bytes(
            vector_pdf_bytes(pages=3),
            "demo.pdf",
            progress=lambda page, pages: calls.append((page, pages)),
        )
        self.assertEqual(calls, [(1, 3), (2, 3), (3, 3)])


class ConversionGateTests(unittest.TestCase):
    """Inputs the converter refuses before any decoding is attempted."""

    def assert_refused(self, pdf_bytes, *fragments):
        with mock.patch.object(
            pdf_dump, "decode_page", side_effect=AssertionError("decoded")
        ):
            with self.assertRaises(pdf2kicad.ConversionError) as caught:
                pdf2kicad.convert_pdf_bytes(pdf_bytes, "board.pdf")
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))

    def test_bytes_that_are_not_a_pdf_are_refused(self):
        self.assert_refused(b"PK\x03\x04 not a pdf", "board.pdf", "not a readable PDF")

    def test_empty_input_is_refused(self):
        self.assert_refused(b"", "not a readable PDF")

    def test_password_protected_pdf_is_refused(self):
        doc = fitz.open()
        doc.new_page().draw_line((10, 10), (50, 10))
        locked = doc.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw="secret",
            owner_pw="owner",
        )
        self.assert_refused(locked, "password")

    def test_pdf_without_vector_drawings_is_refused(self):
        doc = fitz.open()
        doc.new_page().insert_text((72, 72), "Scanned page stand-in")
        doc.new_page()
        self.assert_refused(doc.tobytes(), "no vector drawings", "Scanned")

    def test_page_over_the_drawing_budget_is_refused_by_page_number(self):
        doc = fitz.open()
        doc.new_page().draw_line((10, 10), (50, 10))
        dense = doc.new_page()
        for offset in range(4):
            dense.draw_line((10, 10 + offset), (50, 10 + offset))
        with mock.patch.object(pdf2kicad, "MAX_PAGE_DRAWINGS", 3):
            self.assert_refused(doc.tobytes(), "Page 2", "4 drawing", "limit is 3")

    def test_page_exactly_at_the_drawing_budget_is_converted(self):
        doc = fitz.open()
        page = doc.new_page()
        for offset in range(3):
            page.draw_line((10, 10 + offset), (50, 10 + offset))
        with mock.patch.object(pdf2kicad, "MAX_PAGE_DRAWINGS", 3):
            files, summary = pdf2kicad.convert_pdf_bytes(doc.tobytes(), "b.pdf")
        self.assertEqual(len(summary["pages"]), 1)

    def test_drawing_budget_separates_schematics_from_layout_plots(self):
        # A dense schematic sheet, taken as 5,000 drawings, fits twice
        # over; a layout plot, taken as 14,000, does not fit.
        self.assertGreater(pdf2kicad.MAX_PAGE_DRAWINGS, 2 * 5000)
        self.assertLess(pdf2kicad.MAX_PAGE_DRAWINGS, 14000)

    def test_command_line_reports_a_refusal_and_exits_with_status_1(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notes.pdf"
            path.write_bytes(b"plain text")
            argv = ["pdf2kicad", str(path), str(Path(directory) / "out")]
            stderr = io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(sys, "stderr", stderr):
                with self.assertRaises(SystemExit) as caught:
                    pdf2kicad.main()
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("not a readable PDF", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
            self.assertFalse((Path(directory) / "out").exists())

    def test_command_line_says_which_pages_were_rescaled(self):
        pdf = synthetic.altium_print_schematic((0.733, 1.0)).pdf
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "board.pdf"
            path.write_bytes(pdf)
            argv = ["pdf2kicad", str(path), str(Path(directory) / "out")]
            stderr = io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(sys, "stderr", stderr):
                pdf2kicad.main()
        lines = {
            int(line.split("]")[0].strip(" [")): line
            for line in stderr.getvalue().splitlines()
            if line.startswith("  [")
        }
        self.assertTrue(lines[1].endswith("; printed at 73 %, rescaled"))
        self.assertNotIn("printed at", lines[2])

    def test_command_line_rounds_an_exact_half_percent_up(self):
        # The web page rounds with Math.round, which goes up; Python's
        # round goes to the even one, 74 % here.
        pdf = synthetic.altium_print_schematic((0.733, 1.0)).pdf
        real = pdf2kicad.convert_pdf

        def convert(*arguments, **keywords):
            output, summary = real(*arguments, **keywords)
            summary["pages"][0]["print_scale"] = 0.745
            return output, summary

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "board.pdf"
            path.write_bytes(pdf)
            argv = ["pdf2kicad", str(path), str(Path(directory) / "out")]
            stderr = io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(sys, "stderr", stderr), \
                    mock.patch.object(pdf2kicad, "convert_pdf", convert):
                pdf2kicad.main()
        self.assertIn("; printed at 75 %, rescaled", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
