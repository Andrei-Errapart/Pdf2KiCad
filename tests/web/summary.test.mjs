// Copyright (C) 2026 Andrei Errapart
// SPDX-License-Identifier: GPL-2.0-or-later
//
// web/summary.js: the converter's per-page recovery counts as the table the
// page shows.  Only the rows and the headline are tested here; putting them
// into the DOM is covered by the browser checklist.

import assert from "node:assert/strict";
import { test } from "node:test";
import {
    COLUMNS, printedNote, summaryHeadline, summaryRows, summaryTotals,
} from "../../web/summary.js";

function page(number, counts = {}) {
    return {
        page: number,
        sheet_name: `0${number}_SHEET`,
        sheet_file: `0${number}_SHEET.kicad_sch`,
        paper: "A3",
        wires: 0, buses: 0, bus_entries: 0, junctions: 0, no_connects: 0,
        components: 0, dnp_components: 0, pins: 0,
        local_labels: 0, global_labels: 0, power_ports: 0,
        inferred_footprints: [], standardized_passives: 0, worksheet: null,
        ...counts,
    };
}

const summary = {
    project: "board",
    flavor: "orcad",
    paper: "A3",
    multi_units: {},
    pages: [
        page(1),
        page(2, {
            wires: 171, junctions: 54, components: 25, pins: 226,
            local_labels: 27, global_labels: 3, power_ports: 23, buses: 2,
        }),
        page(3, { wires: 4 }),
    ],
};

test("one row per page, in order, named by sheet", () => {
    const rows = summaryRows(summary);
    assert.deepEqual(rows.map((row) => row.page), [1, 2, 3]);
    assert.deepEqual(rows.map((row) => row.sheet), ["01_SHEET", "02_SHEET", "03_SHEET"]);
});

test("the columns are the spec's counts, with both kinds of label added up", () => {
    assert.deepEqual(
        COLUMNS.map((column) => column.title),
        ["Components", "Pins", "Wires", "Junctions", "Labels", "Power ports", "Buses"],
    );
    assert.deepEqual(summaryRows(summary)[1].counts, [25, 226, 171, 54, 30, 23, 2]);
});

test("a page with no components and no wires is marked as empty", () => {
    assert.deepEqual(summaryRows(summary).map((row) => row.empty), [true, false, false]);
});

test("totals add the pages up", () => {
    assert.deepEqual(summaryTotals(summary), [25, 226, 175, 54, 30, 23, 2]);
});

test("the headline names the source tool, the sheet size and what was recovered", () => {
    assert.equal(
        summaryHeadline(summary),
        "Read as OrCAD Capture output, sheet size A3. "
        + "2 of 3 pages have recovered schematic content.",
    );
    assert.equal(
        summaryHeadline({ ...summary, flavor: "altium", paper: "mixed", pages: [page(1, { wires: 1 })] }),
        "Read as Altium Designer output, mixed sheet sizes. "
        + "The page has recovered schematic content.",
    );
});

test("a conversion that recovered nothing says so plainly", () => {
    assert.equal(
        summaryHeadline({ ...summary, pages: [page(1), page(2)] }),
        "Read as OrCAD Capture output, sheet size A3. "
        + "No schematic content was recovered: the PDF's drawings are kept as plain "
        + "graphics only. It may not come from a supported tool.",
    );
});

/** A document of `count` pages, those of `scales` (page number to scale) rescaled. */
function printed(count, scales) {
    const pages = [];
    for (let number = 1; number <= count; number++) {
        const scale = scales[number];
        pages.push(page(number, scale === undefined ? { print_scale: 1.0 } : { print_scale: scale }));
    }
    return { ...summary, flavor: "altium", pages };
}

test("the only page, rescaled, is said to have been printed scaled down", () => {
    assert.equal(
        printedNote(printed(1, { 1: 0.7329 })),
        "The page was printed at 73 % and rescaled.",
    );
});

test("one rescaled page of several is named", () => {
    assert.equal(
        printedNote(printed(13, { 4: 0.7329 })),
        "Page 4 was printed at 73 % and rescaled.",
    );
});

test("several rescaled pages are counted, with one percentage when they agree", () => {
    const scales = {};
    for (let number = 1; number <= 13; number++) scales[number] = 0.5;
    assert.equal(
        printedNote(printed(14, scales)),
        "13 of 14 pages were printed at 50 % and rescaled.",
    );
    // 0.5 and 0.504 both round to 50 %.
    assert.equal(
        printedNote(printed(3, { 1: 0.5, 3: 0.504 })),
        "2 of 3 pages were printed at 50 % and rescaled.",
    );
});

test("several rescaled pages with different percentages give the range", () => {
    assert.equal(
        printedNote(printed(3, { 1: 0.7329, 3: 0.5 })),
        "2 of 3 pages were printed at 50 % to 73 % and rescaled.",
    );
});

test("pages as printed, or with no print_scale, give no note", () => {
    assert.equal(printedNote(printed(3, {})), "");
    const bare = { ...summary, pages: [page(1), page(2)] };
    assert.equal(printedNote(bare), "");
});

test("a scale above 1 is worded like any other", () => {
    assert.equal(
        printedNote(printed(1, { 1: 1.004 })),
        "The page was printed at 100 % and rescaled.",
    );
    assert.equal(
        printedNote(printed(2, { 1: 1.2, 2: 1.2 })),
        "2 of 2 pages were printed at 120 % and rescaled.",
    );
});

test("the headline puts the note between the sheet size and the outcome", () => {
    const document = printed(2, { 2: 0.7329 });
    document.pages[0].wires = 1;
    document.pages[1].wires = 1;
    assert.equal(
        summaryHeadline(document),
        "Read as Altium Designer output, sheet size A3. "
        + "Page 2 was printed at 73 % and rescaled. "
        + "2 of 2 pages have recovered schematic content.",
    );
});

test("percentages are rounded, not cut off", () => {
    assert.equal(
        printedNote(printed(1, { 1: 0.7351 })),
        "The page was printed at 74 % and rescaled.",
    );
});

test("an exact half percent rounds up, as the command line does", () => {
    assert.equal(
        printedNote(printed(1, { 1: 0.745 })),
        "The page was printed at 75 % and rescaled.",
    );
});
