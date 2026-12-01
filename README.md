# pdf2kicad

`pdf2kicad` reconstructs an editable KiCad schematic project from an
OrCAD/Capture- or Altium Designer-generated PDF. It builds on
`scripts/pdf_dump.py` and recovers the PDF's colored schematic geometry as
KiCad wires and buses, native junctions, generic symbols and pins,
local/global labels, power ports, and sequential multi-unit designators.

PDF is a presentation format, not a schematic database. Library identities,
hidden fields, multi-unit relationships, electrical pin types, and some pin
names may not be present in the file. The converter therefore creates
deterministic, project-local generic symbols. By default it also retains
unconsumed PDF vectors and text as KiCad graphics, so tables, notes, and
unsupported glyphs remain visible. A detected source worksheet is the
exception: its PDF frame and corner block are replaced by a project-local copy
of KiCad's standard worksheet—coordinate divisions, title block, fields, and
styling included—with zero margins so its frame follows the paper edge. The
source title, company, date, revision, document number, page name, and source
page count are parsed when present and transferred to that title block.

Multi-unit components are inferred project-wide when designators with one
letter-prefixed base (`U1`, `D3`, `J1`, ...) have an uninterrupted suffix
sequence beginning with `A`, for example `U1A`, `U1B`, and `U1C`. They are
emitted as units 1, 2, and 3 of the shared KiCad reference `U1`. Gapped,
duplicated, or otherwise ambiguous sequences remain separate components; a
bare same-base component with pins also vetoes the merge.

OrCAD off-page ports become native KiCad global labels. Their connector
direction controls the KiCad orientation so the label body extends away from
and attaches to its wire or bus, and the consumed PDF text/chevron is omitted
from residual graphics. Compact filled connection dots become native KiCad
junctions. A supply bar takes the name printed beyond it that is nearer to no
other bar, which may begin with a sign or a digit (`-12V`, `3V3`) if nothing
else is nearer. A ground triangle
takes the name below its apex, and is GND if there is none or it may be another
object's text. A port of any name points as its glyph does.
Recovered PDF text uses its source bold/italic style and an
Arial-compatible outline font with KiCad's font-size compensation. Local net
labels attach through their Capture text-baseline anchor, turned with the text,
avoiding nearby bus-entry diagonals in dense breakouts. Reference/value fields
are paired globally across compact component banks, and symmetric opposed
two-pin symbols omit their generated pin numbers. Diagonal bus breakouts become
native KiCad bus entries, and Capture no-connect crosses become native KiCad
no-connect markers. Disconnected passive strokes, rectangles, and curves are
absorbed into their symbols; one-pin symbols also hide generated pin numbers.
Adjacent reference/value fields coalesced into one PDF text span are split
before recovery, but not notes that hold two designators, values
printed directly below rectangular IC bodies are
associated with those bodies, and connector pin labels that resemble
designators remain pins rather than becoming bodyless components. A designator
that several bodies claim stays with one that has pins, or else with the
nearest; the other pinless bodies, such as block-diagram boxes, stay graphics.
A body with more pins than its designator allows gives it up to a nearer symbol
that it fits and that has none, and stays graphics unless another designator is
at hand. Like Altium bodies in a column or row have their designators in the
same place, so bodies that would take their neighbors' get those printed there.
A pin number is read beside its pin or, as some connector symbols
print it, inside the body on the pin's row. A pin too short for its number is
drawn out, unless that would change what it connects to, as when a label sits
on its wire closer than the added length. Segmented round outlines used by
ground points and testpoints are absorbed into their symbols instead of being
emitted as standalone graphics.

## Altium Designer PDFs

Altium PDFs (llPDFLib producer) use a different drawing language, detected
automatically or forced with `--flavor altium`. Detection goes by the PDF
metadata. Where they name neither Altium nor OrCAD or Capture, because they
were stripped or written by a printer driver, it goes by the drawing colors: a
page with navy wires, maroon outlines and pale-yellow body fills makes the
document Altium, unless some page has a stroke in OrCAD's wire, body or pin
color. Normalization maps the Altium conventions onto the OrCAD decode
pipeline: navy wires, black axis-aligned pin strokes, pale-yellow body fills,
blue symbol art (also where a body is one closed four-line path), navy or
blue-gray junction dots (maroon ones, too, where wires meet in them), red
no-ERC crosses, and maroon net labels and power-port glyphs (bar, circle, and
earth styles). Colors a PDF/A re-encoder has moved a few steps off this palette
(for example `#000080` to `#000081`) are snapped back onto it. Fully
transparent marker text is dropped, coalesced designator/value spans are split
(`R5 0R`, `TP3TP4`, and a parameter printed above the designator and fused to
it, `1%R12` or `10K1%R34`, or, beside a symbol's pin, a tolerance with a space
between, `1% R12`), and coordinates are snapped to a 0.05 mm grid to
absorb the generator's float noise; coordinates within 0.02 mm of each other
snap to the same grid point. Designators follow the Altium prefix list, which
adds relays (`K1A`), board-to-board connectors (`JM1`), jumpers, mounting
holes, lamps, resistor networks and Zener diodes to the Capture list; a text
that Altium's invisible per-component marker names may name a box body whatever
its prefix, `USB1` may at a body only, and a text that numbers a pin never is a
designator; a passive's value is never one of its printed tolerance, voltage,
current or package parameters. A net label attaches to the wire under its
baseline or, if none is there, to the pin it is drawn on. Power ports drawn
edge to edge, such as GND bars on adjacent pins, each become their own port. A
port on a pin of a part that is not recovered is kept, too. A port's name is
the text centred on its stem just past the end of its glyph, where Altium
prints it; any other text near a port is a net label or another port's name.
Two port names printed as one span (`GNDGND`) are split again. A wire that hops
over another with a small arc is rejoined, whether it runs horizontally or
vertically. Because such projects use flat net-identifier scope, every net
label becomes a KiCad global label, and so does every Altium port: the filled
arrow or box drawn in the accent colour with its name inside becomes a global
label at the side a wire or pin ends on. Titles, page numbers, and sheet names
are read from the sheet-template title block; the template itself stays
residual graphics. Not-fitted variant parts print dimmed gray and are recovered
with KiCad's native do-not-populate state; because a gray pin stub and a gray
body edge share colour and width, a stroke counts as a pin only when one of its
ends hangs free of the rest of the part or, on a gray rectangle body, when it
stands on an edge and runs square away from it; where such parts meet pin to
pin, the strokes that end in one place and belong to different parts count as
well; the part's gray pin numbers are read too. A stroke shorter than 1 mm,
such as a pin on a sheet printed scaled down and left as printed, counts as a
pin only when it joins a wire or a power port to a symbol; on such a sheet some
net labels, no-connects and small symbols are still missed. Multi-channel
designs can print one logical designator on several pages; duplicates are
suffixed (`R13_2`) to keep the flat project annotation-unique. A multi-unit
part counts first and parts with pins come before pinless boxes in that
numbering, so an overview block does not take a part's designator. Circles that
only touch, such as test points stacked on a 2.54 mm pitch, stay separate
symbols, and an output pin drawn behind an inversion bubble on a slanted edge
is kept, as are pins that start inside a symbol's outline, such as a diode's.
Buses and bus entries are not yet recovered; per-object color overrides fall
back to residual graphics.

An Altium value is looked for beside the designator, directly below the body
of a connector or IC (its text box may graze the body's edge), and rotated
along the side of such a body. Parameters print navy and pin names black, so
a black text inside a body is never a designator or a value. A passive also
takes a value printed in navy Consolas, and a part other than a passive takes
a value beside its designator only where the two share a row or a column. A
part with no value found takes its designator prefix (`U`).

Values ending in `*DNP` are cleaned and emitted with KiCad's native
do-not-populate state and BOM exclusion. Optional passive enrichment can infer
generic KiCad SMD footprints from delimited imperial or metric package codes
such as `0603` or `1608`. A separate rendering option replaces recovered
two-terminal resistor, capacitor, inductor, and ferrite-bead bodies with the
standard `Device:R`, `Device:C`, `Device:L`, and `Device:FerriteBead` symbols.
Each required library definition is embedded once per sheet and shared by all
matching instances. Four-pin filters, nonstandard pin-number pairs, and other
multi-terminal magnetics are deliberately left unchanged. So are units of a
multi-unit part, capacitors that show their polarity (by a plus sign, by one
curved plate, or by a filled plate beside a hollow one), and a part whose
standard symbol, whose pins are 7.62 mm apart, would touch another net.

## Usage

```sh
scripts/pdf2kicad input.pdf [output_directory]
```

The wrapper creates a cached virtual environment and installs PyMuPDF when
needed. Set `PDF2KICAD_VENV` to use an existing virtual environment.

Useful options:

```text
--paper auto|A0|A1|A2|A3|A4  select the sheet size; an OrCAD sheet is scaled
                               to it, an Altium sheet is not
--print-scale auto|FACTOR      scale, from 0.1 to 1, at which the sheets of an
                               Altium PDF were printed, to enlarge them to
                               full size; auto reads it from each sheet's
                               border, 1 leaves them as printed
--flavor auto|orcad|altium     select the authoring EDA tool (auto reads the
                               PDF metadata, then the drawing colors)
--no-graphics                  omit the residual PDF vector/text trace
--infer-footprints             infer SMD footprints for two-terminal passives
--kicad-rcl                    use standard KiCad Device R/C/L/ferrite symbols
--summary-json                 print machine-readable recovery counts
```

Automatic paper detection reads the title block of each OrCAD page and takes
the size of each Altium page itself (the paper of its border, if it was
rescaled, see below), so mixed-size PDFs are supported. An OrCAD sheet is
enlarged by the factor with which Capture prints that sheet size on A4; an
Altium sheet is never scaled to the paper, so `--paper` only chooses the sheet
it is placed on. The output directory contains a root `.kicad_sch`, one child
schematic per PDF page, and a `.kicad_pro` file. When the PDF contains a
worksheet, the output also contains a project-local `.kicad_wks`; PDFs without
a detected worksheet continue to use KiCad's configured drawing sheet. Child
sheet filenames use the source page number and a reconstructed, sanitized page
heading, matching the `dsn2kicad.hs` convention (for example,
`03_Power_Sequencing.kicad_sch`). An object-free first page is named
`01_NOTE.kicad_sch`.

An Altium sheet printed scaled down, to fit a smaller page, is enlarged to
full size before anything is recognized. With `auto`, its scale comes from the
border Altium draws around a sheet, two nested rectangles of a fixed size for
each sheet style, which the grid of the wires refines or contradicts. The
sheet is then placed unscaled on the paper of its border, or on the one given
with `--paper`. The command line and the web page say which pages were
rescaled and at what scale; `print_scale` in the summary gives it per page.
A sheet stays as printed when its scale cannot be told safely: one without
Altium's standard border, one with a border of a custom size, a portrait
sheet, a page with several sheets, a print below 0.3 of full size, and one
between 0.95 and 1 of it; so does a sheet enlarged beyond full size.
`--print-scale FACTOR` gives one scale for the whole PDF: a page with a border
whose scale is within 1 % of the factor takes its border's scale, and every
other Altium page takes the factor, also one that `auto` would have left as
printed or rescaled differently. Two digits are enough, as the grid of the
wires refines either by up to 1 %. `1` turns rescaling off, and a factor
outside 0.1 to 1 is refused, so an enlarged sheet cannot be reduced.
A full-size sheet of a custom size that is exactly half a standard sheet's,
with a margin half as wide too and wires on the 1.27 mm grid, which fit a
half-size grid as well, looks like a standard sheet printed at 0.5 and comes
out twice too large unless `--print-scale 1` is given. A print whose
coordinates or stroke widths a printer driver rounded coarsely can lose
connections and no-connect markers, more so the smaller it is; check the nets
against the original. An OrCAD PDF takes no scale: its print factors are
handled already.

The converter refuses input it cannot do anything useful with, printing a
one-line reason and exiting with status 1: a file that is not a readable PDF,
a password-protected PDF, a PDF with no vector drawings on any page (a scan),
and a PDF with a page of more than 12,000 drawing objects. The last is how
PCB layout plots and placement maps are told from schematic sheets — the
densest page of the public schematics in `SOURCES.md` has 1,533 — and it replaces
a decode that would otherwise run for many minutes.

## Web converter

The same converter runs in a browser at
<https://andrei-errapart.github.io/Pdf2KiCad/>: drop a schematic PDF, or a
ZIP archive containing exactly one, look at what was recovered from each
page and at a preview of the sheets, and download the KiCad project as a
ZIP. The conversion happens in the browser tab and the file is not uploaded
anywhere; the site is static and has no server-side component.

The page does not contain a second implementation. It runs
`scripts/pdf2kicad.py` and `scripts/pdf_dump.py` themselves under
[Pyodide](https://pyodide.org), with PyMuPDF's WebAssembly build, and a test
holds its output byte-identical to the native converter's. Expect a first
visit to download about 24 MB, and a conversion to take roughly twice as
long as on the command line. Files up to 32 MiB are accepted.

`web/` is the site as served. Its own files are plain HTML and ES modules
with no build step; two things are assembled beside them by
`scripts/build-web`, which CI also runs:

```sh
scripts/build-web                      # fills web/runtime/ and web/py/
python3 -m http.server -d web 8000     # then open http://localhost:8000/
```

`web/runtime/` receives Pyodide and the PyMuPDF wheel, downloaded at pinned
versions and checked against SHA-256 hashes recorded in the script;
`web/py/` receives copies of the Python sources. Neither is committed. Run
the script again after changing anything under `scripts/`.
`.github/workflows/pages.yml` runs all the tests and redeploys the site on
every push to `main`. Third-party code and its licences are recorded in
`web/vendor/README.md`, and the design in
`doc/specs/2026-10-03-web-converter-design.md`.

## Validation

The project is based on publicly available and fully synthetic data only;
[SOURCES.md](SOURCES.md) lists the public schematics it draws on. End-to-end
recovery is checked on synthetic schematics: `tests/synthetic_schematics.py`
draws OrCAD-style and Altium-style schematic PDFs with known connectivity,
and `tests/test_synthetic_schematics.py` converts them and requires the nets,
net names and values they were drawn with. For a comparison with KiCad by
hand,

```sh
python3 tests/synthetic_schematics.py out/synthetic
```

writes each PDF next to its reference netlist; convert the PDFs with
`scripts/pdf2kicad` and export the results with `kicad-cli sch export
netlist`. The public schematics in `SOURCES.md` serve for further checks by
hand.

Run the self-contained unit tests with:

```sh
python3 -m unittest discover -s tests -v
node --test tests/web/*.test.mjs
```

The first also runs `tests/test_web_parity.py`, which converts a synthetic
schematic natively and through the web converter's runner under Node and
requires identical output; the second covers the page's own modules. The
tests that need `web/runtime/` are skipped until `scripts/build-web` has
been run, and fail instead when `PDF2KICAD_REQUIRE_WEB=1` is set, as it is in
CI.

## License

`pdf2kicad` is licensed under **GPL-2.0-or-later** — see [LICENSE](LICENSE).
This is the same license as the sibling `orcad2kicad` converter and is
compatible with KiCad's own GPL-3.0-or-later application license, so the code
can be reused or upstreamed within the KiCad ecosystem. Every source file
carries an `SPDX-License-Identifier: GPL-2.0-or-later` header.

The only runtime dependency, PyMuPDF, is installed by the wrapper rather than
bundled in this repository; it is dual-licensed under AGPL-3.0-or-later or an
Artifex commercial license. The "or later" in this project's own license is
what keeps a combined distribution possible — a recipient may take
`pdf2kicad` under GPL-3.0, whose section 13 permits combination with AGPL-3.0
code. Anyone redistributing the two together must still satisfy PyMuPDF's
terms, or hold a commercial license for it.

The web converter is such a combined distribution: the site serves PyMuPDF's
WebAssembly wheel, which contains MuPDF, beside this project's code. It does
so under the AGPL, and the page footer links the source of both at the
released versions it serves. The other third-party components of the site
are listed with their licences in `web/vendor/README.md`.
