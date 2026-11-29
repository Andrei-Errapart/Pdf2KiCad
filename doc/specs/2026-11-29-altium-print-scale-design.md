# Rescaling Altium sheets that were printed scaled down

Status: approved by the owner on 2026-11-29, after three reviews (Codex, a
fresh agent, Codex again); amended while it was built, on the same day, where
marked *amended*: the hairlines under Widths, and the factors near 1 and below
0.3 under Override
Tracking: beads `Pdf2KiCad-vqz`

## Goal

An Altium sheet printed smaller than its own size ("fit to page") converts
as the same sheet printed at full size does: the same parts, pins, labels,
no-connects and nets.

The Altium path recognizes things by their size in millimetres, and those
sizes are the full-size ones. On a smaller print they fail one by one:
no-connects, short pins, small bodies, label distances. `Pdf2KiCad-sxq`
fixed one of them. The owner decided on 2026-11-29 to rescale the whole
page instead of adjusting the limits.

## Constraints

- Full-size Altium sheets and every OrCAD sheet convert byte-identically.
  The exceptions are full-size Altium sheets on paper larger than A4,
  whether detected or chosen with `--paper`, see Paper.
- When the scale is not certain, the page is left as printed, as today. A
  wrong scale damages a whole sheet, so a missed one is the lesser harm.
- Standard library and PyMuPDF only, Python 3.13, as everywhere: the code
  runs in the browser.
- Data policy: fixtures are invented; the public schematics in `SOURCES.md`
  are for checks by hand.

## Non-goals

- Prints enlarged beyond full size, and prints between 0.95 and 1 of it.
  Both stay as printed; at 0.93 and at full size today's limits work.
- Sheets without Altium's border or with a border of a custom size. Their
  scale cannot be told safely, so they stay as printed unless the user gives
  it (decided by the owner on 2026-11-29). None of the public schematics is
  such a sheet.
- Portrait sheets, sheets that lie turned in the PDF, and several sheets on
  one page. They stay as printed; turned ones are not recovered well today
  either.
- OrCAD. Its print factors are handled by `coordinate_transform`.
- Moving full-size output onto KiCad's grid (`Pdf2KiCad-w3f`).
- Bugs that rescaling only exposes: `Pdf2KiCad-506` (lengthened pins pass a
  near label), `-om9` (stacked parts' designators),
  `-7o0` (a port's name taken for a label).

## Approaches

1. **Rescale the page** to full size before anything is recognized (chosen
   by the owner). One place to change; every limit, present and future,
   applies as written. The output's coordinates and paper change for
   scaled sheets, and everything depends on the estimate being right.
2. **Scale the limits.** The output stays as printed, but every limit in
   both modules needs the factor, and each new one can forget it.
3. **Adjust single limits**, as `Pdf2KiCad-sxq` did. Nothing else changes,
   but each limit needs its own rule to tell a small object from another
   kind of object, and there are dozens.

## Evidence

Measured with throwaway scripts kept outside the repository, at fadba06 and,
for the conversions, with the fixes of `Pdf2KiCad-rq5`, `-9vk` and `-9dt`.

How a page shows its scale:

| | Full size (TE0725, TE0725LP, ABrobot) | WeAct | 01Space |
|---|---|---|---|
| Outer border, mm | 292.2 to 292.3 x 192.9 to 193.0 | 288.6 x 206.5 | 228.1 x 150.6 |
| Distance to the inner border, mm | 5.08 | 3.72 | 3.97 |
| Altium's sheet style and its size, mm | A4: 292.1 x 193.04 | A3: 393.7 x 281.94 | A4 |
| Scale by the border | 1.000 | 0.7328 | 0.780 |
| Scale by the wire grid (1.27 mm times the scale) | 1 | 0.7329 | 0.7809 |
| Fit of the wire ends to that grid, 0 to 1 | 0.64 to 0.98 | 0.98 | 1.00 |

Altium draws two nested rectangles around a sheet. The outer one has a fixed
size for each of its 18 sheet styles (A4 to A0: 2 to 8 % smaller than the
paper), and the inner one lies 20 units of 0.254 mm inside it; the
python-altium project's `format.md` lists both (see `SOURCES.md`). All 28
public pages have this border, the eight without wires too. On exact
reprints it gives the scale to 0.04 %, whatever the sheet's fonts, colors and
grid are, and the wire grid to 0.06 %. On prints with rounded coordinates
both can be 0.2 % off.

The first version of this design took the scale from the wire grid, the
power ports' strokes and the text size instead. It was right on every public
page and reprint, but the review found full-size sheets it takes for smaller
prints: 8 pt text and 2 mm strokes on a 1 mm grid pass for a scale of 0.787,
5 pt text and 1.27 mm strokes on a 2.54 mm grid for 0.5. It also needed wires
at least 0.1 mm wide, which a printer driver can draw thinner. With the
border both pages stay as printed, as they have none, and the stroke width
no longer matters.

A trial of the design below, with the output of kicad-cli for the nets, gave:

- Scale: right on all 28 public pages, and on all 26 pages of the three
  full-size boards reprinted at 0.93, 0.9, 0.8, 0.733, 0.667, 0.6, 0.5, 0.41,
  0.35 and 0.31, also with all coordinates and widths rounded to 1/600 and
  1/300 inch (780 pages, none off by more than 0.2 %). At 0.97, 1.1, 1.41
  and 2.0 every page was left alone. With the wires moved off the grid (by
  random distances up to 0.4 mm, or onto a grid of 1, 0.8 or 0.5 mm), at full
  size and four reductions, 509 of 520 pages were right, 11 left alone and
  none wrong.
- Of 253,305 full-size custom sheets tried (102 to 607 mm by 76 to 429 mm in
  steps of 2.54 mm, with 13 margins from 1.27 to 10.16 mm), 760 have a border
  that looks like a standard sheet's printed smaller, all of them with a
  custom margin too. Wires on the 1.27 mm grid keep all but 21 of those as
  printed. The 21 are half a standard sheet's size with half its margin, and
  the wires fit a half-size grid as well; such a sheet comes out twice too
  large, which the owner accepted. Leaving every page as printed whose wires
  fit the full-size grid would spare them, but also leave 16 of the 17 pages
  of TE0725 and TE0725LP printed at half size that have wires, as these are
  drawn on a 2.54 mm grid.
- The three full-size boards byte-identical.
- Reprinted at 0.93, 0.9, 0.8, 0.733, 0.667, 0.6, 0.5, 0.41 and 0.35 and
  rescaled, all three have exactly the nets and net names of the originals,
  and the same counts of parts, pins, labels, ports, junctions and
  no-connects and the same title-block fields. The nets, the number of parts
  and the fields are also the originals' in 108 prints at 0.733, 0.6, 0.5 and
  0.35 in the corners and the middle of A4 and Letter pages, and the nets
  those of the two TE boards with `--kicad-rcl`. Today all nets of TE0725 and
  TE0725LP, and 90 of ABrobot's 91, are lost or changed at 0.5 and below, and
  2 to 5 nets at 0.733. All no-connects are lost from 0.733 down.
- The same at 0.733 and 0.5 with coordinates and widths rounded to 1/600 and
  1/300 inch: 7 of 12 runs have the original nets, the others lose or change
  1 to 6 of 91 to 276. Codex, rounding in its own way, had 8 clean runs and 2
  to 8 nets in the others. At 0.35, 2 of 6 runs are clean, with up to 11 nets
  in the others. *Amended:* without the rule for hairlines (Widths), all
  no-connects are lost at 1/300 inch at 0.7327, 0.6, 0.5 and 0.35 and at
  1/600 at 0.35, which the trial had not compared. With it they are all kept,
  but at 0.35 and 1/300; at 0.5 and 1/300 there are 2 or 3 pins too many on
  the TE boards, with and without it, from hairlines of other colors.
- WeAct: 57 components and 237 pins instead of 47 and 217; 9 unconnected
  pins instead of 30. Seven of the nine are `Pdf2KiCad-506`; at the other two
  no wire is drawn. No net splits. 01Space: no node lost, no net split or
  merged. Without `-9vk`, IO18 and IO19 merge from 0.78095 on, where 0.78088
  is estimated; with it they are apart at seven scales from 0.7795 to 0.782.
- The short of 5V and GND on 01Space that is there today stays
  (`Pdf2KiCad-7o0`).

Three reviewers reproduced the figures with code of their own: Codex those of
the first version, a fresh agent those of the second, which took the scale
from the border, and Codex those of the third. What they found wrong is
corrected above and below; the figures are from a trial of the corrected
rules by the author.

## Design

### Where

In `pdf_dump.dump_page`, for Altium pages that are not `raw`, between
extraction and `normalize_altium_page`. The page is estimated by itself:
Altium fits each sheet separately, so pages of one document may differ. The
page record carries `print_scale`, 1.0 for a page left as printed, and for a
rescaled one its outer border and, if found, the phase of its wire grid.

### Estimating the scale

All lengths in millimetres as printed, coordinates as extracted, colors
snapped to the Altium palette (a PDF/A converter prints navy as `#000081`).

1. **Border.** Two nested rectangles, each drawn as one or as four lines that
   meet at its corners within 0.1 mm, of any color. The outer one is wider
   than tall, and its width and height, divided by those of one of Altium's
   18 sheet styles, agree within 0.5 %; their mean is the scale. The inner
   one lies 5.08 mm times the scale inside it on all four sides, within
   0.1 mm or 2 %, whichever is more.
2. **Range.** Borders below 0.3 are dropped: a symbol's fill and outline can
   look like one. Then the scale is 1 if none is left, if any is above 0.95,
   if they differ by more than 1 %, or if two lie side by side (several
   sheets on one page). Of what is left, the widest outer rectangle counts.
3. **Wire grid.** The distinct x and the distinct y of the ends of solid,
   axis-aligned navy strokes at least 0.1 mm times the scale wide, closed
   outlines excluded. From 12 of each on, their fit to a grid of pitch `p` is
   the length of the mean of `exp(2 pi i x/p)`, the lower of both axes.
   - The best fit to 1.27 mm times the scale, with the scale varied by up to
     1 % in steps of 0.01 %, refines the scale and gives each axis' phase if
     it is 0.6 or more.
   - If it is less, and the fit to 1.27 mm itself is 0.8 or more, the wires
     contradict the border, and the scale is 1.
   - Otherwise the border's scale holds, without a phase.

### Rescaling

All coordinates and sizes of lines, curves (points and control points),
rectangles, texts and component markers, the page's width and height and the
border are divided by the scale and rounded to 0.001 mm, as extraction rounds
them. Text sizes are rounded to 0.01 mm, also as there. The rounding matters:
wires are rounded to 0.001 mm when they are decoded, and in the trial pins
that were not ended up 0.01 mm beside their wires in the output, which broke
4 to 16 nets in three of four runs.

Nothing is moved, and the page keeps its own size, divided by the scale.
`_altium_titleblock_bbox`, the last 40 % by 16 % of the page, within which
Times texts are not taken for designators, is that of the page's own paper
(below) centred on the border instead, as if the sheet had been printed at
full size. With the printed page's region a sheet in its bottom right corner
lost 1 to 12 parts and 2 to 19 nets in seven of nine runs.

**Snapping.** A full-size page merges the coordinates of lines and rectangles
that are at most 0.02 mm apart and snaps them to 0.05 mm. Print noise grows
with the rescaling: with that snap 01Space loses header pins, how many
depends on the fourth digit of the scale. A rescaled page merges as today,
but, if it has a phase, snaps each axis to Altium's 0.254 mm (10 mil) drawing
unit in phase with the wire grid, rounded to 0.001 mm. Things drawn less than
0.254 mm apart can thereby become one, as two wire ends 0.09 mm apart did in
a fixture of Codex's. Print noise is as large as that (1/300 inch at 0.733 is
0.12 mm), so a print cannot tell them apart; no nets of the public boards
merged. Curves and texts are not snapped, as today. No more lines or
rectangles of the public boards collapse than at full size. A window around
the steps and a limit on merged runs gave the same nets. Merging up to 0.06
mm divided by the scale was better on the rounded prints (10 of 12 runs
clean), but lost two nets on exact ones.

**Widths** are divided by the scale like everything else and rounded to
0.001 mm. Printed widths are not proportional to the scale (01Space's wires
are 0.265 mm wide, more than at full size), but the converter only tells
apart strokes below and above 0.1 to 0.25 mm. Restoring Altium's width
classes from the wires' width gave the same nets in 18 rounded and 24 exact
runs, and lost all pins of a sheet drawn with 0.508 mm wires.

*Amended:* hairlines stay thin. A driver draws no stroke thinner than one
step, and a step of 1/300 inch divided by the scale (0.116 mm at 0.733) is
too thick for a no-ERC cross, and at 0.5 for a port's outline. A stroke in
the no-ERC red or the accent color that was printed at most 0.6 times as wide
as the page's wires most commonly are, and is below 0.19 mm after division,
therefore becomes 0.04 mm wide. Wires (navy), pins (black, gray) and blue
symbol graphics never do: a rule for strokes of any color turned thin wires
into hairlines on sheets wired mostly with thick ones. Accepted: on a sheet
wired mostly with 0.508 mm, printed at about 0.45 to 0.5 and rounded to 1/300
inch, a pin shorter than 1 mm that ends on a power port is lost.

### Paper

- `pdf2kicad.coordinate_transform` applies Capture's print factors to
  Altium pages as well, so a full-size A3 Altium sheet comes out 1.43 times
  too large (`Pdf2KiCad-rq5`). A rescaled A3 sheet would be stretched the
  same way. Altium pages get scale 1 on every paper, and the 2.54 mm origin
  as now. `--paper` then chooses an Altium sheet's paper without scaling
  it.
- A rescaled page's paper is the smallest that its outer border exceeds by at
  most 10 mm either way, so that the drawing area inside the inner border
  fits. WeAct becomes A3, 01Space A4 although it was printed on Letter.
- The shift is made in the output only: `CoordinateTransform` gets an origin
  per axis, in `xy` and in its inverse `source`. `value`, which knows no
  axis, goes; `_graphic_curve`, its only user outside, takes `xy`. The
  origin puts the middle of the border as close to the middle of the paper
  (the one chosen with `--paper`, if any) as multiples of 1.27 mm allow that
  put the wire grid on multiples of 1.27 mm; without a phase, exactly there.
  Wires that Altium's 1.27 mm grid holds then lie on KiCad's 50 mil grid: all
  ends on 01Space and ABrobot, all but 1 % on TE0725 and 3 % on WeAct. Net
  labels, whose place along the wire comes from their text, and
  lengthened pins need not. Without the shift 01Space's border would reach
  322 x 240 mm on an A4 sheet.

### Override and reporting

- `--print-scale auto|FACTOR`, default `auto`. With a factor, a page with a
  border whose scale is within 1 % of it takes that scale, whatever its
  range, any other page the factor, and the wire grid refines either by up to
  1 % and gives the phase, as in step 3, but does not contradict it. A user
  knows about two digits: given 0.735 or 0.73 for 0.733, exact and rounded
  prints of the three boards lose up to 13 nets without refinement, with it
  none and up to 2. A page without such a border takes its paper from its
  size divided by the scale, as a full-size page does, is centred on it, and
  keeps its title-block region. 1 turns rescaling off, and so does a factor
  that ends at 0.9995 or more once border and wires refined it (*amended*). A
  factor below 0.3 also finds borders of that size (*amended*). `auto` does
  nothing to a PDF read as OrCAD; a factor there, or one outside 0.1 to 1, is
  a `ConversionError`. `pdf_dump` takes the option too, with and without
  `--decode`, and `convert_pdf_bytes` gets the keyword `print_scale`.
- The summary gives `print_scale` per page, and the CLI says when a page
  was rescaled.
- The web page shows it above the table, for example "page 1 was printed at
  73 % and rescaled". It gets no control for it at first.

## Verification

- Unit tests with invented pages: the border (every sheet style at several
  scales, as rectangles and as lines, full size, enlarged, near 1, portrait,
  custom sizes and margins, two sheets, none, and bodies whose fill and
  outline are nested), the wires refining and contradicting it, few wires,
  off-grid wires, `#000081` wires, and the two full-size pages that misled
  the first version; every kind of primitive rescaled and rounded; snapping;
  wires of 0.1, 0.25 and 0.5 mm with pins of 0.25 mm; the title-block region;
  paper and shift, with `xy` and `source` inverse to each other; the override
  with factors 0.3 to 1 % off; the summary.
- End to end: a new Altium-style schematic in `tests/synthetic_schematics.py`,
  drawn with Altium's own sizes (A4 border, 1.27 mm grid, 2.54 mm port
  strokes, 2.28 mm Times New Roman, title block), at full size and at 0.8,
  0.733, 0.6, 0.5 and 0.35, at 0.5 also rounded to 1/600 and 1/300 inch, in
  the middle and all corners of the page, with Times title values and parts
  near the bottom right corner, with and without `--kicad-rcl`, gives the
  nets, names, values and title it is drawn with. If the rounded prints lose
  nets, the test lists them, so that losing others fails. The existing
  schematic
  stays as it is: its border is a single rectangle, so its output must not
  change.
- By hand: the public boards as in Evidence; full-size output
  byte-identical; every change on WeAct and 01Space explained against the
  PDF and looked at in a rendering.

## Order

1. `Pdf2KiCad-rq5`: no Capture factors on Altium sheets, as under Paper.
2. `Pdf2KiCad-9vk`: rotated labels, so that 01Space's nets do not hang on the
   fifth digit of its scale.
3. `Pdf2KiCad-9dt`: crystals, so that rescaling loses no pin.
4. `Pdf2KiCad-vqz`: this design; `README.md`, `SOURCES.md` and the web page.

The first three are bug fixes of their own, not part of this design's plan.
Then, independent of scale: `-506`, `-7o0`, `-om9`, and the owner's decision
on `-w3f`.
