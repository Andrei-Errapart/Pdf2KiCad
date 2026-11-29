# Rescaling Altium sheets that were printed scaled down: implementation plan

> For agentic workers: use superpowers:subagent-driven-development or
> superpowers:executing-plans to implement this plan task by task. Progress is
> tracked in beads, one child of `Pdf2KiCad-vqz` per task, not in this file.

**Goal:** an Altium sheet printed smaller than its own size converts as the
same sheet printed at full size does.

**Architecture:** `pdf_dump.dump_page` estimates each Altium page's print scale
from the sheet border, divides the extracted page by it, and hands it to the
unchanged recognition. `pdf2kicad` takes the paper from the border and centres
the sheet with an origin per axis, in the output only.

**Tech stack:** Python 3.13 standard library and PyMuPDF; ES modules with
`node:test` for the web page.

**Spec:** `doc/specs/2026-11-29-altium-print-scale-design.md`, approved. Read it
with this plan; numbers not repeated here are there.

## Global constraints

- Full-size Altium sheets and every OrCAD sheet convert byte-identically.
- Not certain of the scale: the page stays as printed.
- Standard library and PyMuPDF only, Python 3.13, four-space indentation, no
  refactoring beyond what a task names.
- Fixtures are invented; nothing of the public schematics in code or tests
  (AGENTS.md, Data Policy).
- Start from main at 10c9ac8 or later, which has the fixes of `Pdf2KiCad-rq5`,
  `-9vk`, `-9dt` and `-7o0`.
- Every task: tests first, seen to fail; both Python suites (3.14 venv, 3.13
  through uv) and, after `scripts/build-web`, `node --test tests/web/*.test.mjs`
  pass; each rule undone once to see its test fail.
- Agents do not push, do not run `bd` and do not edit `SOURCES.md`. Each task
  ends with one local commit on the branch `vqz` of a separate worktree; main
  is changed only after the owner approved the result.

## Review focus

Inputs the spec implies that are most likely to bite, each with a test in the
task named:

1. A page with thousands of small rectangles and lines: the search for the
   border must not compare them all (Task 1: they do not pass the size filter).
2. A border whose fill and outline are two rectangles, 0.2 mm apart: one sheet,
   not two (Task 1).
3. Primitives without `width`, with width 0 or without `control_points`, and a
   page without texts or wires (Task 2).
4. `--paper A4` for a rescaled A3 sheet: centred and not scaled, though it does
   not fit (Task 3, by a conversion).
5. A document whose pages have different scales, with a part of several units
   on two of them, with and without `--kicad-rcl` (Task 4: units, pins and
   library symbol).

## Files

| File | Change |
|---|---|
| `scripts/pdf_dump.py` | estimate, rescaling, snapping step, title-block region, `PAPER_SIZES`, `--print-scale` |
| `scripts/pdf2kicad.py` | paper and origins, `print_scale` in the summary, `--print-scale` |
| `tests/test_pdf2kicad.py` | classes `AltiumPrintScaleTests`, `AltiumRescaleTests`, `AltiumSheetPlacementTests`, `PrintScaleOptionTests` |
| `tests/synthetic_schematics.py`, `tests/test_synthetic_schematics.py` | a schematic at Altium's own sizes, printed in many ways |
| `tests/test_web_parity.py`, `tests/web/run_converter.mjs` | a rescaled print converts in Pyodide as natively, summary included |
| `web/summary.js`, `tests/web/summary.test.mjs` | the note about rescaled pages |
| `README.md`, `AGENTS.md` | the option and what it does |

Everything in `pdf_dump.py` goes between `_altium_titleblock_bbox` and
`normalize_altium_page`; a module of its own would import half of `pdf_dump`
and be imported by it.

---

## Task 1: Estimate the scale

**Files:** `scripts/pdf_dump.py`; `tests/test_pdf2kicad.py`
(`AltiumPrintScaleTests`)

**Produces:**

```python
ALTIUM_UNIT_MM = 0.254
ALTIUM_GRID_MM = 1.27
ALTIUM_MARGIN_MM = 5.08
ALTIUM_SHEET_STYLES = (          # units: A4 to A0, A to E, Letter, Legal, Tabloid, OrCAD A to E
    (1150, 760), (1550, 1110), (2230, 1570), (3150, 2230), (4460, 3150),
    (950, 750), (1500, 950), (2000, 1500), (3200, 2000), (4200, 3200),
    (1100, 850), (1400, 850), (1700, 1100),
    (990, 790), (1540, 990), (2060, 1560), (3260, 2060), (4280, 3280),
)
ALTIUM_PRINT_SCALES = (0.3, 0.95)

@dataclass(frozen=True)
class PrintScale:
    scale: float = 1.0
    border: tuple[float, float, float, float] | None = None  # outer, as printed
    phase: tuple[float, float] | None = None                 # of x and y, full-size mm

def _large_sides(page_data: dict) -> tuple[list[dict], list[dict]]    # horizontal, vertical lines
def _large_rectangles(page_data: dict) -> list[tuple[float, float, float, float]]
def _altium_borders(page_data: dict) -> list[tuple[float, tuple[float, float, float, float]]]
def _wire_ends(page_data: dict, scale: float) -> tuple[list[float], list[float]]
def _grid_mean(values: list[float], pitch: float) -> complex
def estimate_print_scale(page_data: dict, requested: float | None = None) -> PrintScale
```

- Size filter: only axis-aligned lines of at least 68 mm (horizontal) or 53 mm
  (vertical) and rectangles of at least 68 x 53 mm are compared with each other.
  Nothing smaller can belong to the border of a sheet printed at 0.3 or more:
  the smallest style, 241.3 x 190.5 mm, is 69.3 x 54.1 mm inside its margin
  there, and 68.9 x 53.7 mm with all tolerances against it. `_large_sides` and
  `_large_rectangles` apply it before anything else.
- `_large_rectangles`: those rectangles, and groups of four such lines that meet
  at their corners within 0.1 mm.
- `_altium_borders` gives every match of step 1; `estimate_print_scale` then
  drops those below 0.3 and applies step 2.
- `estimate_print_scale` must work before the palette is snapped: compare
  `_snap_altium_color(line["color"])`. It changes nothing in `page_data`.
- `phase` is `cmath.phase(mean) / (2 * pi) * ALTIUM_GRID_MM` per axis, of the
  ends with the refined pitch.
- `requested` is used in Task 5; until then only `None` is passed.

**Steps:**

1. Write the failing tests, with a helper that draws a border (as rectangles or
   as lines) of style `s` at scale `k` and wires on a grid of `1.27 * k`:
   - every style at 0.94, 0.733, 0.5 and 0.31 gives its scale within 0.001, and
     1.0 at 1.0, 0.97, 1.1, 1.41 and 2.0; also without wires, and with the
     border as lines and as a closed outline;
   - portrait (A4 turned), no border, a single rectangle: 1.0;
   - range: A4 at 0.305 and 0.945 gives these, at 0.295 and 0.955 1.0;
   - A4 at 0.5, 0.4 % too wide for its height: 0.5; 0.6 %: 1.0; its inner border
     0.09 mm further in: 0.5; 0.12 mm: 1.0; at 2.0 `_altium_borders` still takes
     0.15 mm (the 2 %);
   - the smallest style at 0.301, 0.4 % too wide, its inner border 0.099 mm
     further in (53.97 mm high): 0.301 within 0.001;
   - two A4 sheets at 0.5 side by side: 1.0; two concentric A4 borders at 0.5 and
     0.504: 0.504 (the wider); at 0.5 and 0.506: 1.0; at 0.5 and 1.0: 1.0;
   - a body of 10.16 x 7.62 mm with a fill and an outline 0.02 mm apart beside
     an A4 border at 0.5: 0.5;
   - fill and outline of the border 0.2 mm apart at 0.78: 0.78 within 0.001,
     `border` the wider one;
   - wires on the scaled grid refine: border drawn 0.4 % and 0.9 % too large,
     wires at 0.733: 0.733 within 0.0001, and `phase` is that of the wires, e.g.
     ends at `(0.4 + 1.27 * n) * 0.733` give a phase of 0.4 within 0.01;
   - 12 distinct x and y at 0.498 in a border of 0.5 refine it; 11 of either do
     not, and there is no phase;
   - the fit: of 40 ends per axis at 0.733, 7 moved by half a pitch (fit 0.65)
     give a phase; 9 (0.55) give 0.733 from the border and none; 7 in x and 9 in
     y: none;
   - wires contradict: in a border of 0.75, 40 ends per axis on 1.27 mm of which
     3 are moved by half a pitch (fit 0.85): 1.0; 5 (0.75): 0.75 without a phase;
     the same 3 with 11 distinct x: 0.75; wires on a 1 mm grid times 0.75: 0.75
     without a phase;
   - `#000081` wires count; dashed ones, closed outlines, `#0000ff` strokes and
     strokes thinner than `0.1 * scale` do not;
   - no border and 8 pt text with 2 mm accent strokes on a 1 mm grid, and 5 pt
     text with 1.27 mm strokes on a 2.54 mm grid: 1.0;
   - 4,000 rectangles of 20 x 15 mm and 8,000 lines of 40 mm beside a border of
     lines: `_large_sides` returns its eight sides and nothing else,
     `_large_rectangles` two, and the scale is found.
2. Run them: `AttributeError: ... no attribute 'estimate_print_scale'`.
3. Implement, following "Estimating the scale" 1 to 3.
4. Run them: OK. Mutate each number up and down (0.5 %, 0.1 mm, 2 %, 0.3, 0.95,
   the two 1 %, 12, 0.6, 0.8; 68 to 70 and 53 to 54 mm) and see a test fail.
5. Commit: `pdf_dump: estimate the print scale of Altium pages from their border`.

## Task 2: Rescale the page

**Files:** `scripts/pdf_dump.py`; `tests/test_pdf2kicad.py`
(`AltiumRescaleTests`)

**Consumes:** `PrintScale`, `estimate_print_scale`.

**Produces:**

```python
PAPER_SIZES = {...}                       # moved from pdf2kicad, which keeps the name
def altium_sheet_paper(border: dict) -> str
def rescale_altium_page(page_data: dict, printed: PrintScale) -> None
def _snap_axis(values, step: float = ALTIUM_SNAP_MM, phase: float = 0.0) -> dict[float, float]
def dump_page(page, raw, decode=False, flavor=None, drawings=None,
              print_scale: float | None = None) -> dict
```

Keys of an Altium page that is not raw: `print_scale` (float); rescaled pages
also `sheet_border` (`x0`, `y0`, `x1`, `y1`, full-size mm) if a border was found
and `grid_phase` (two floats) if a phase was. `print_scale` on `dump_page` is
passed on as `requested`.

**Steps:**

1. Write the failing tests:
   - every coordinate, size and width of a line, a curve with and without
     `control_points`, a rectangle, a text and a component marker, the page's
     `width` and `height` and the border at 0.733 equals `round(v / 0.733, 3)`,
     text size 2 digits; width 0 and a missing `width` stay; a page without
     texts, lines or markers works;
   - full size: `rescale_altium_page` leaves the dict equal but for
     `print_scale`, and `dump_page` gives what it gave before plus that key;
     raw pages and OrCAD pages do not get the key;
   - snapping: with phase 0.4, values 0.41 and 0.395 both give 0.4, 1.05 gives
     1.162, 10.17 gives 10.052 (the step 0.4 + 38 * 0.254); with no phase, 0.05
     as today; merging at 0.02 as today;
   - wires of 0.1, 0.254 and 0.508 mm with pins of 0.254 mm, printed at 0.733:
     the pins of a box part are found as at full size;
   - title block: A4 sheet at 0.5 in the bottom right corner of an A4 page, a
     Times designator at sheet (200, 150) mm is kept as a reference text and
     one at sheet (200, 190) mm is title-block text; with A3 the region is A3's;
     a page without `sheet_border` keeps today's region;
   - `altium_sheet_paper`: every style (A4, A3, A2, A1, A0, A4, A3, A2, A1, A0,
     A4, A3, A2, A4, A3, A2, A1, A0 in the order of `ALTIUM_SHEET_STYLES`).
2. Run them and see them fail.
3. Implement. `normalize_altium_page` passes `step=0.254` and the axis' phase to
   `_snap_axis` if the page has `grid_phase`, so that `ALTIUM_SNAP_MM` in
   `_has_symmetric_two_pin_geometry` stays. `_altium_titleblock_bbox` uses
   `altium_sheet_paper(sheet_border)` centred on the border.
4. Run the suites. The existing tests pass unchanged.
5. Commit: `pdf_dump: rescale Altium pages printed scaled down`.

## Task 3: Paper and placement

**Files:** `scripts/pdf2kicad.py`; `tests/test_pdf2kicad.py`
(`AltiumSheetPlacementTests`, and the two constructions of
`CoordinateTransform` in `CoordinateTransformTests`)

**Consumes:** the page keys of Task 2, `pdf_dump.altium_sheet_paper`.

**Produces:**

```python
@dataclass(frozen=True)
class CoordinateTransform:
    paper: str
    scale: float
    origin_x: float
    origin_y: float
    def delta(self, distance: float) -> float
    def xy(self, x: float, y: float) -> tuple[float, float]
    def source(self, x: float, y: float) -> tuple[float, float]

def coordinate_transform(paper: str, flavor: str | None = None,
                         page: dict | None = None) -> CoordinateTransform
```

`value` goes; `_graphic_curve` takes `xy`. `detect_paper` returns
`altium_sheet_paper` for a page with `sheet_border` unless a paper is requested.
The summary of each page gets `"print_scale": round(page.get("print_scale", 1.0), 4)`.

**Steps:**

1. Write the failing tests:
   - without `page`, or with a page at full size: both origins are what they
     were (2.54 for Altium, `2.54 / scale` for OrCAD);
   - border (10, 10) to (302.1, 203.04), phase (0.33, -0.2), A4: origins 7.95
     and 1.07; without a phase 7.55 and 1.52; on A3 (chosen) the border's middle
     is within 0.635 mm of the paper's; a rescaled page without a border is
     centred by its own size;
   - `source(*xy(x, y))` is `(x, y)` within 0.01 for both origins;
   - `detect_paper`: an A3 border on an A4-sized page gives A3, `--paper A4` A4;
   - a PDF drawn in memory, an A3 sheet at 0.7 on an A4 page with wires, parts and
     a title block, converted with `paper="A4"`: the paper is A4, every wire is as
     long as with `paper="auto"`, the parts and nets are the same, and all of it
     is moved by one offset, the border's middle within 0.64 mm of the paper's
     (Review focus 4);
   - a curve on a rescaled page is drawn with both origins;
   - a wire end on the fitted grid is emitted on a multiple of 1.27 mm;
   - the summary has `print_scale` 1.0 for OrCAD and full-size Altium, and 0.733
     for a page at 0.733.
2. Run them and see them fail. 3. Implement. 4. Run the suites; the public
   boards at full size are byte-identical to main (coordinator).
5. Commit: `pdf2kicad: place rescaled Altium sheets on their own paper`.

## Task 4: End-to-end tests

**Files:** `tests/synthetic_schematics.py`, `tests/test_synthetic_schematics.py`,
`tests/test_web_parity.py`, `tests/web/run_converter.mjs`

**Produces:**

```python
class _Sheet:
    def __init__(self, document, width=297.0, height=210.0, *,
                 scale=1.0, left=0.0, top=0.0, dpi=None)   # sheet mm to page; dpi rounds
                                                           # strokes and widths, not texts
def altium_print_schematic(scales=(1.0, 1.0), page=(297.0, 210.0),
                           align=(0.5, 0.5), dpi=None, border=True) -> SyntheticSchematic
```

With the defaults of `_Sheet` the existing schematics' PDFs stay byte-identical
to main's; the coordinator compares them. The new one is drawn at Altium's
sizes: A4 border 292.1 x 193.04 mm with the inner border 5.08 mm inside, wires
on 1.27 mm with at least 14 distinct x and y on each of its two sheets, pins
2.54 mm or longer, resistor and capacitor with 10.16 mm between their pin ends,
port strokes 2.54 mm, texts 2.28 mm Times, no-ERC crosses, a junction, a title
block with Times values, a part just above the title block at the bottom right,
and one part of two units on the two sheets. It is added to `all_schematics()`.

**Steps:**

1. Write the schematic and `AltiumPrintTests`:
   - `_SyntheticSchematicChecks` as for the others (at full size);
   - for scale 0.8, 0.733, 0.6, 0.5 and 0.35 in the middle, and for 0.5 in each
     corner of an A4 and a Letter page: connectivity with and without
     `--kicad-rcl`, values, title-block fields, sheet names, labels, power
     ports, junctions and no-connects equal those at full size, `paper` is A4
     and `print_scale` is the scale within 0.002;
   - at 0.97 and 1.41 the summary says 1.0;
   - scales (1.0, 0.5) and (0.6, 0.733): as above for both sheets, plain and with
     `--kicad-rcl`; `multi_units` names the part with 2, the sheets have its
     units 1 and 2 with their own pins, and both have the same library symbol
     (Review focus 5);
   - at 0.5 and 0.733 rounded to 1/300 and 1/600 inch: the nets that differ are
     listed per case in the test and must be exactly those;
   - `tests/test_web_parity.py`: the print at (0.733, 0.5), plain and with
     `--kicad-rcl`, converts in Pyodide as natively, the files and the summary.
     `run_converter.mjs` writes the summary as `summary.json` to a second
     directory given with `--summary-dir=`, so that the files compared today stay
     the output directory's.
2. Run them on the branch; then with `rescale_altium_page` made a no-op, and see
   the scaled cases fail.
3. Commit: `Tests: convert a synthetic Altium schematic printed scaled down`.

## Task 5: The option

**Files:** `scripts/pdf_dump.py`, `scripts/pdf2kicad.py`,
`tests/test_pdf2kicad.py` (`PrintScaleOptionTests`)

**Produces:** `pdf_dump.parse_print_scale(text: str) -> float | None` for
argparse (`"auto"` is `None`); `print_scale: float | None = None` on
`convert_pdf_bytes` and `convert_pdf`; `--print-scale auto|FACTOR` on both
commands.

**Steps:**

1. Write the failing tests:
   - `estimate_print_scale(page, f)`: `f == 1` gives `PrintScale()`; a border at
     0.733 and `f` of 0.735 or 0.73 gives 0.733 within 0.0005 with a phase; a
     border at 0.96 and `f` 0.96 gives 0.96; no border and `f` 0.735 with wires
     at 0.733 gives 0.733 within 0.0005 and a phase; without wires 0.735 and no
     phase; a border at 0.5 and `f` 0.733 takes 0.733 and no border; wires on
     the full-size grid do not contradict it; no border and wires at 0.2 with `f`
     0.2 gives 0.2; no border and wires at 0.733 with `f` 0.9 % above and below
     gives 0.733 within 0.0005;
   - `convert_pdf_bytes(print_scale=0.733)` on an OrCAD PDF, and 0.099 and 1.01 on
     an Altium one, raise `ConversionError` with "The print scale must be auto
     or a factor from 0.1 to 1." and "A print scale can only be given for an
     Altium PDF; this one was read as OrCAD."; `None` on OrCAD changes nothing;
   - `convert_pdf_bytes(print_scale=1)` on a scaled synthetic print equals the
     conversion without rescaling;
   - end to end: `altium_print_schematic(scales=(0.733, 0.733), border=False)`
     with 0.73 given has the nets it is drawn with;
   - `parse_print_scale("0,7")` raises `argparse.ArgumentTypeError`; both
     commands accept `--print-scale 0.733`, `pdf_dump` with and without
     `--decode`.
2. Run, implement, run. 3. Commit: `pdf2kicad: let the user give the print scale`.

## Task 6: Reporting

**Files:** `scripts/pdf2kicad.py`, `web/summary.js`,
`tests/web/summary.test.mjs`, `README.md`, `AGENTS.md`

**Produces:** `export function printedNote(summary)` in `web/summary.js`: `""` or
one sentence, put by `summaryHeadline` between the paper and the outcome.

| Pages | Sentence |
|---|---|
| the only page, 0.7329 | `The page was printed at 73 % and rescaled.` |
| page 4 of 13 | `Page 4 was printed at 73 % and rescaled.` |
| 13 of 14, all 0.5 | `13 of 14 pages were printed at 50 % and rescaled.` |
| 2 of 3, 0.5 and 0.7329 | `2 of 3 pages were printed at 50 % to 73 % and rescaled.` |
| none, or no `print_scale` | none |

The CLI appends `; printed at 73 %, rescaled` to the line of such a page.
README: the option in the list, and a paragraph in "Usage" on what is rescaled,
when not (no standard border, custom sizes, portrait, several sheets on a page,
between 0.95 and 1, enlarged), that a full-size custom sheet of exactly half a
standard one's size comes out twice too large unless `--print-scale 1` is given,
and that prints with coarsely rounded coordinates can lose connections.
AGENTS.md: `--print-scale` in the list of options that gate conversion.

**Steps:**

1. Failing tests: Node tests for the table and the headline; a Python test that
   runs `pdf2kicad.main()` on `altium_print_schematic(scales=(0.733, 1.0))` and
   finds the note on the first page's line of stderr and not on the second's.
2. Implement, run, build-web and parity. 3. Commit
   `pdf2kicad, web: say which pages were rescaled`.

## Task 7: Check by hand (coordinator, no code)

Against the public schematics, outside the repository, with the spec's figures:

- Full-size boards byte-identical to main, plain and `--kicad-rcl`; both
  synthetic schematics too.
- Reprints at 0.93, 0.9, 0.8, 0.733, 0.667, 0.6, 0.5, 0.41 and 0.35: nets, names,
  counts and fields of the originals. 108 placements. `--kicad-rcl` at 0.733 and
  0.5. Rounded prints no worse than in the spec.
- WeAct: 57 components, 237 pins, 9 unconnected, A3; 01Space: 27 and 116, no node
  lost, A4. Every change explained against the PDF and looked at in renderings.
- Time of the largest board, before and after, in CPython and in the browser
  runtime under Node.
- The owner checks the page in a browser (web converter spec's checklist).

Then: `SOURCES.md`, the design's figures if they moved, and the commits for main.
