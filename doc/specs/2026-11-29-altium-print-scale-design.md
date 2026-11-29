# Rescaling Altium sheets that were printed scaled down

Status: proposed 2026-11-29, for the owner's review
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
  The one exception is full-size Altium sheets larger than A4, see Paper.
- When the scale is not certain, the page is left as printed, as today. A
  wrong scale damages a whole sheet, so a missed one is the lesser harm.
- Standard library and PyMuPDF only, Python 3.13, as everywhere: the code
  runs in the browser.
- Data policy: fixtures are invented; the public schematics in `SOURCES.md`
  are for checks by hand.

## Non-goals

- Prints enlarged beyond full size, and prints between 0.95 and 1 of it.
  Both stay as printed; at 0.93 and at full size today's limits work.
- Pages without wires, such as covers and block diagrams. They carry no
  nets, and the scale cannot be confirmed on them.
- OrCAD. Its print factors are handled by `coordinate_transform`.
- Moving full-size output onto KiCad's grid (`Pdf2KiCad-w3f`).
- Bugs that rescaling only exposes: `Pdf2KiCad-506` (lengthened pins pass a
  near label), `-9dt` (crystals), `-om9` (stacked parts' designators).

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

Measured at 31e320d with throwaway scripts kept outside the repository.

How a page shows its scale:

| | Full size (TE0725, TE0725LP, ABrobot) | WeAct | 01Space |
|---|---|---|---|
| Fit of wire ends to a 1.27 mm grid, 0 to 1 | 0.64 to 0.98 | 0.02 | 0.06 |
| Same, to 1.27 mm times the scale | | 0.98 | 1.00 |
| Power-port strokes (2.54 mm at full size) | 2.54 mm | 1.86 mm | 1.98 mm |
| 10 pt Times New Roman (6.47 pt at full size) | 6.47 pt | 4.80 pt | 5.08 pt |
| Frame divided by the scale | 292 x 193 mm | A3: 394 x 282 mm | A4: 292 x 193 mm |
| Scale | 1 | 0.733 | 0.781 |

The grid gives the scale exactly but not alone: a grid fits its halves and
thirds too. Port strokes and text tell the candidates apart to a few
percent. Stroke widths do not: 01Space's are 0.265 mm, wider than at full
size, because a printer driver rounds them to its pixels. ABrobot draws
its ports in another color, so text must do alone there.

A trial of the design below gave:

- The right scale on every public page that has wires, and 1 on all the
  others. On the three full-size boards reprinted at 0.93, 0.9, 0.8, 0.733,
  0.667, 0.6, 0.5 and 0.41, every page with wires was right; at 0.97, 0.35,
  1.1, 1.41 and 2.0 every page was left alone. Full-size pages whose wires
  were moved off the grid in five ways were all left alone. An earlier
  version that let the two witnesses contradict each other was wrong twice,
  on one page with port strokes of another kind; hence the agreement rule.
- The three full-size boards byte-identical.
- Reprinted at 0.93 to 0.41 and rescaled, all three boards have exactly the
  nets of the originals, and the same counts of parts, pins, labels, ports,
  junctions and no-connects. (One pinless box more on TE0725LP at 0.6 is on
  a page without wires, which stays as printed.) Today all nets of TE0725
  and TE0725LP, and 90 of ABrobot's 91, are lost or changed at 0.5 and
  below, and 2 to 5 nets at 0.733. All no-connects are lost from 0.733
  down.
- WeAct: 57 components and 235 pins instead of 47 and 216; 9 unconnected
  pins instead of 30. Seven of the nine are `Pdf2KiCad-506`; at the other
  two no wire is drawn. No net splits. 01Space: the same nets.
- Both lose one node, the single pin their crystal had (X1, Y1). That is
  `Pdf2KiCad-9dt`: at full size the crystal's parts are not joined.

The reprints are exact vector copies, without a printer's rounding; only
WeAct and 01Space have that. Not tried: the choice of paper and the shift
with an origin per axis, which move the output without changing it.

## Design

### Where

In `pdf_dump.dump_page`, for Altium pages that are not `raw`, between
extraction and `normalize_altium_page`. The page is estimated by itself:
Altium fits each sheet separately, so pages of one document may differ. The
page record carries `print_scale`, 1.0 for a page left as printed, and for a
rescaled one the phase of its wire grid and its extent.

### Estimating the scale

All lengths in millimetres as printed; colors snapped to the Altium palette.

1. **Wire ends:** the distinct x and the distinct y of the ends of solid,
   axis-aligned navy strokes at least 0.1 mm wide, closed outlines
   excluded. Fewer than 12 of either: the scale is 1.
2. **Witnesses:**
   - *ports:* the lengths of axis-aligned accent-colored strokes above
     0.6 mm, grouped within 2 %; every group of three or more, divided by
     2.54, is a candidate;
   - *text:* the sizes of the Times New Roman texts; the largest group
     within 2 %, of five or more, divided by 2.28 (6.47 pt), is a candidate.
3. **Agreement:** where the page has both kinds, a candidate is a port group
   within 4 % of the text's. Where it has one kind, that kind's largest
   group stands alone. No candidate: the scale is 1.
4. **Full size wins:** any candidate above 0.95 makes the scale 1.
   Candidates below 0.3 are dropped.
5. **Grid:** each candidate is refined within 4 % to the scale at which the
   wire ends best fit a grid of 1.27 mm times the scale, the fit being the
   length of the mean of `exp(2πi·x/p)`, the lower of both axes. It counts
   from 0.6 where both kinds agree, from 0.8 where one stands alone. A lone
   candidate is also dropped when the ends fit the full-size grid (0.5 or
   more). The best fit wins; none: the scale is 1.

The numbers are the trial's. The closest call was TE0725LP page 12, which
fits at 0.64 where 0.6 is needed, because of wires off the grid. The grid
decides within 4 % of the witnesses, so a scaled sheet drawn on a metric
grid can be misjudged by that much: 01Space with its wires moved to a 1 mm
grid gave 0.787 instead of 0.781.

### Rescaling

All coordinates and sizes of lines, curves (points and control points),
rectangles, texts and component markers, and the page's width and height,
are divided by the scale. Nothing is moved: the sheet keeps its place on
the page, so the title block, which is looked for in a fixed fraction of
the page, is found exactly where it is found today.

**Snapping.** A full-size page snaps lines and rectangles to 0.05 mm. Print
noise grows with the rescaling: with that snap 01Space loses a header's
eight pins. A rescaled page instead

- merges values within 0.02 mm divided by the scale, as printed noise is;
- puts a merged value on Altium's 0.254 mm (10 mil) drawing unit, in phase
  with the wire grid, if it lies within 0.1 mm of a step;
- else snaps it to 0.05 mm as today, as it does where a line would collapse
  to a point.

Two values that noise separates are then at most about 0.15 mm apart, below
`GEOM_TOL`. Curves and texts are not snapped, as today. `ALTIUM_SNAP_MM` in
`_has_symmetric_two_pin_geometry` stays as it is.

**Widths.** Printed widths are not proportional to the scale (see Evidence).
Altium draws four: a hairline, 0.254, 0.762 and 1.27 mm. The most common
width of the page's wires is taken for whichever of the last three it is
nearest to after division by the scale, and all widths are multiplied
accordingly, so that a wire gets exactly its full-size width. Widths below
three quarters of 0.254 mm after that are hairlines and become 0.04 mm.
Where a printer drew all widths alike, as on 01Space, hairlines count as
0.254 mm lines, as they do today.

### Paper

- `pdf2kicad.coordinate_transform` applies Capture's print factors to
  Altium pages as well, so a full-size A3 Altium sheet comes out 1.43 times
  too large (`Pdf2KiCad-rq5`). A rescaled A3 sheet would be stretched the
  same way. Altium pages get scale 1 on every paper, and the 2.54 mm origin
  as now. `--paper` then chooses an Altium sheet's paper without scaling
  it.
- A rescaled page's paper follows its *extent*: the box around its visible
  strokes (not white, within the page) and texts; fills do not count, as
  some pages have a white background larger than the sheet. The paper is
  the nearest by size, as for a full-size page, among those the extent
  exceeds by at most 10 mm either way; A0 if there is none. WeAct becomes
  A3, 01Space A4 although it was printed on Letter.
- The shift is made in the output only: the coordinate transform gets an
  origin per axis. It puts the wire grid on multiples of 1.27 mm and the
  middle of the extent as close to the middle of the paper (the one chosen
  with `--paper`, if any) as that allows. Wires, and pins as drawn, then
  lie on KiCad's 50 mil grid. Net labels, whose place along the wire comes
  from their text, and lengthened pins need not.

### Override and reporting

- `--print-scale auto|FACTOR`, default `auto`. A factor is taken for every
  page as it is, without estimate (a page whose wires do not fit the grid at
  0.6 or better is snapped to 0.05 mm throughout); 1 turns rescaling off.
  Outside 0.1 to 1, or with a PDF read as OrCAD, it is a `ConversionError`.
  `pdf_dump --decode` takes it too, and `convert_pdf_bytes` gets the
  keyword `print_scale`.
- The summary gives `print_scale` per page, and the CLI says when a page
  was rescaled.
- The web page shows it above the table, for example "page 1 was printed at
  73 % and rescaled". It gets no control for it at first.

## Verification

- Unit tests with invented pages: the estimator (full size, scaled, scales
  whose halves and thirds also fit, one witness, contradicting witnesses,
  wires off the grid, few wires, enlarged, near 1); every kind of primitive
  rescaled; snapping, collapsing lines and widths; paper and shift; the
  override; the summary.
- End to end: a new Altium-style schematic in `tests/synthetic_schematics.py`,
  drawn with Altium's own sizes (1.27 mm grid, 2.54 mm port strokes, 2.28 mm
  Times New Roman, title block) and enough wires, at full size and at 0.8,
  0.733, 0.6 and 0.5, gives the nets, names, values and title it is drawn
  with. The existing one stays as it is: its sizes are not Altium's, so its
  witnesses disagree at any scale.
- Sheets of other sizes than their paper (Letter, Legal, Tabloid, Altium's
  A4, A3 and B): title block, sheet name and paper, scaled as at full size.
- By hand: the public boards as in Evidence; full-size output
  byte-identical; every change on WeAct and 01Space explained against the
  PDF and looked at in a rendering.

## Order

1. `Pdf2KiCad-rq5`: no Capture factors on Altium sheets, as under Paper.
2. `Pdf2KiCad-9dt`: crystals, so that rescaling loses no pin. A bug fix of
   its own, not part of this design's plan; until it is in, X1 and Y1 are
   accepted differences.
3. `Pdf2KiCad-vqz`: this design; `README.md`, `SOURCES.md` and the web page.

Then, independent of scale: `-506`, `-om9`, and the owner's decision on
`-w3f`.
