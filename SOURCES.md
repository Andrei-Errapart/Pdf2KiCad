# Data Sources

This project is based on publicly available and fully synthetic data only;
the rule is the Data Policy in [AGENTS.md](AGENTS.md). This file lists every
public document whose data appears anywhere in the repository — tests,
fixtures, documentation, code comments, commit messages or beads — and where
anyone can download it. A public source is added here before any data from
it is used.

## Synthetic data

Everything not attributed below is invented:

- the unit-test fixtures in `tests/test_pdf2kicad.py`, written by hand;
- the OrCAD-style and Altium-style schematic PDFs that
  `tests/synthetic_schematics.py` draws and
  `tests/test_synthetic_schematics.py` converts end to end
  (`python3 tests/synthetic_schematics.py OUT_DIR` writes them with their
  reference netlists);
- the small schematic that `tests/test_web_parity.py` draws, and the web
  test fixtures that `tests/web/make_fixtures.py` writes to
  `tests/web/fixtures/`.

## Other public documents

- `format.md` of the python-altium project, on Altium's schematic file
  format: <https://github.com/vadmium/python-altium/blob/master/format.md>,
  read on 2026-11-29. The sizes of Altium's sheet styles and their margin
  are used in the design document
  `doc/specs/2026-11-29-altium-print-scale-design.md`.

## Public schematics

### TE0725LP FPGA module, Trenz Electronic

- Product page, "Documents" tab:
  <https://www.trenz-electronic.de/FPGA-Modul-mit-AMD-Artix-7A100T-2I-2-x-50-Pin-Header-1-8V-Versorgung/TE0725LP-01-72I-1T?path=Trenz_Electronic/Modules_and_Module_Carriers/3.5x7.3/TE0725LP/REV02/Documents>
- Schematics of every variant, per revision:
  `https://www.trenz-electronic.de/trenzdownloads/Trenz_Electronic/Modules_and_Module_Carriers/3.5x7.3/TE0725LP/REV01/Documents/`
  (for example `SCH-TE0725LP-01-100-2C.PDF`, `SCH-TE0725LP-01-100-2D.PDF`,
  `SCH-TE0725LP-01-100-2L.PDF`) and the same under `REV02/Documents/`. The
  TE0725LP-01-72I-1T module's is
  <https://www.trenz-electronic.de/trenzdownloads/Trenz_Electronic/Modules_and_Module_Carriers/3.5x7.3/TE0725LP/REV01/Documents/AD-TE0725LP-01-72I-1T.PDF>.
- File used: `SCH-TE0725LP-02-72I-AT.PDF` (REV02, variant 72I-AT; Altium
  Designer, re-encoded by a PDF/A converter), SHA-256
  `f7923a9aacd78947f5af2b2d4e81b345d92292019b75cbcb1783126777a1a382`.
  On 2026-11-28 the download at
  <https://www.trenz-electronic.de/trenzdownloads/Trenz_Electronic/Modules_and_Module_Carriers/3.5x7.3/TE0725LP/REV02/Documents/SCH-TE0725LP-02-72I-AT.PDF>
  was byte-identical to the copy the fixtures were drawn from.
- Used in: the `tests/test_pdf2kicad.py` fixtures whose comments name
  TE0725LP (the V_P/V_N label stack, the GND bars on U2 A0–A2, the U1 pin P4
  grid-midpoint snap) and the PDF/A palette tests; the commits "pdf2kicad:
  recover Altium PDFs re-encoded to PDF/A", "pdf2kicad: keep a pinless
  box from taking a neighbour's designator" (the overview and
  power-diagram pages), "pdf2kicad: take rotated Altium header values,
  never pin names" (the oscillator U3), "pdf2kicad: take a value whose
  text box grazes the body's bottom edge" (U3 to U7), "pdf2kicad: take
  Altium ordering codes, Consolas values and P headers" (U2 and the
  overview page), "pdf2kicad: keep a repeated designator on the part
  with pins" (J1, J2 and J3 on the overview, power-diagram and B2B
  connectors pages), "pdf2kicad: keep a multi-unit part's designator
  from a pinless box" (U1), "pdf_dump: keep the pins of not-fitted
  Altium parts with a rectangle body" (J3, J4, U4 and U6), "pdf2kicad:
  take Altium designators off the prefix list" (JB1, LOGO1 and RoHS1),
  "pdf2kicad: keep passives connected with --kicad-rcl" (PROG_B),
  "pdf2kicad: keep the scale of Altium sheets on every paper",
  "pdf2kicad: take an Altium power port's name from where it is printed",
  "pdf2kicad: draw power port names as they are printed", "pdf2kicad:
  keep the pin numbers of upright stock passives" (L2), "pdf2kicad:
  keep Altium power ports on pins of unrecovered parts" and "pdf_dump:
  keep the pins of not-fitted Altium parts that meet" (R11 and R12);
  beads Pdf2KiCad-q7x, -3rk, -hec, -01x, -cnf,
  -0v8, -gvs, -12r, -1ul, -7tl, -9i6, -xhf, -vqz, -5bh, -zqh, -zau,
  -t05, -0ly, -d2u and -g8o;
  the design document `doc/specs/2026-11-29-altium-print-scale-design.md`;
  the drawing counts quoted in `README.md`.

### TE0725 FPGA module, Trenz Electronic

- File used: `SCH-TE0725-04-72C-1-A.PDF` (REV04, variant 72C-1-A),
  <https://www.trenz-electronic.de/trenzdownloads/Trenz_Electronic/Modules_and_Module_Carriers/3.5x7.3/TE0725/REV04/Documents/SCH-TE0725-04-72C-1-A.PDF>,
  SHA-256
  `b76dcd0e98ae74ea2521591a9aea58de918a8e841c53ca7b75ceb90da8950dfb` as
  downloaded on 2026-11-29.
- Used in: the commits "pdf2kicad: keep a multi-unit part's designator
  from a pinless box" (U1), "pdf_dump: keep the pins of not-fitted
  Altium parts with a rectangle body" (J3 and U8), "pdf_dump: read
  Altium bodies drawn as one closed path" (the power page),
  "pdf2kicad: take Altium designators off the prefix list" (JB1 and
  LOGO1), "pdf2kicad: keep passives connected with --kicad-rcl",
  "pdf2kicad: keep the scale of Altium sheets on every paper",
  "pdf2kicad: draw power port names as they are printed", "pdf2kicad:
  place vertical residual texts in their boxes", "pdf2kicad: keep the
  pin numbers of upright stock passives" (L2), "pdf2kicad: keep
  Altium power ports on pins of unrecovered parts" and "pdf2kicad: split
  a designator off a spaced tolerance" (R14);
  beads Pdf2KiCad-90z and -01x (the not-fitted R23/R24 on page 9), -9i6
  (the J3 jumper, D1.1/D4.2 and RD_C_P notes),
  -1ul, -7tl, -vqz, -5bh, -zqh, -rq5, -w3f, -zau, -0ly, -d2u, -g8o, -a03,
  -26t and -87h; the design document
  `doc/specs/2026-11-29-altium-print-scale-design.md`.

### WeAct STM32G474 core board V10, WeAct Studio

- Repository: <https://github.com/WeActStudio/WeActStudio.STM32G474CoreBoard>
- File used: `Hardware/QFN48/WeAct-STM32G474CoreBoard_V10_SchDoc.pdf`
  (Altium Designer, llPDFLib), git blob
  `09117c1a0ed8dcabf0b17a1ba6e48c9568a6d7e8`, SHA-256
  `865d54528686365fcf76291796ba599464dcb8f6431815bac40b5608878a3a9f`.
- Used in: the commits "pdf2kicad: recover Altium PDFs re-encoded to
  PDF/A", "pdf_dump: read pin numbers printed inside the body on the
  pin's row" (headers P1, P2 and P3), "pdf2kicad: take rotated Altium
  header values, never pin names" (U1, U2, U3 and J1), "pdf2kicad:
  take Altium ordering codes, Consolas values and P headers" (P2, P3, R8
  and the passives), "pdf_dump: keep the short pins of Altium sheets
  printed scaled down" (the passives, C4, D1 and D2), "pdf2kicad: keep
  passives connected with --kicad-rcl", "pdf2kicad: keep both pins of
  crystals drawn in separate pieces" (X1), "pdf2kicad: keep lengthened
  pins on their nets" (P1, P2 and J1), "pdf2kicad: draw power port
  names as they are printed", "pdf2kicad: place vertical residual
  texts in their boxes", "pdf2kicad: keep the pin numbers of upright
  stock passives", "pdf2kicad: pair like Altium bodies with the
  designators at them" (SB1 to SB10) and "pdf2kicad: draw power symbols
  away from their wires whatever the name"; beads
  Pdf2KiCad-4ic (dual-row header numbering), -gvs, -sxq, -0yo, -xyc,
  -vqz, -506, -9dt, -om9, -9ji, -g8o, -a03, -usj, -70r and -rfl (J1);
  the design document
  `doc/specs/2026-11-29-altium-print-scale-design.md`; the drawing counts
  quoted in `README.md`.

### ESP32-C3 0.42" OLED board, 01Space

- Repository: <https://github.com/01Space/ESP32-C3-0.42LCD>
- File used: `Schematic/ESP32-C3-0.42OED Schematic.pdf`,
  <https://github.com/01Space/ESP32-C3-0.42LCD/blob/main/Schematic/ESP32-C3-0.42OED%20Schematic.pdf>,
  git blob `dffa791bb873d0c6420986f44ecd2ff5ae1327ae`, SHA-256
  `7be47a67c62b214e4954681fcfc195ad275532ba8e831e67387c4b3c17de1203`.
- The file has no producer metadata; it is recognized as Altium by its
  drawing colors.
- Used in: the commits "pdf2kicad: recover Altium PDFs re-encoded to
  PDF/A", "pdf_dump: recognize Altium PDFs without metadata by their
  colors", "pdf2kicad: keep passives connected with --kicad-rcl",
  "pdf2kicad: take the wire at the baseline of rotated Altium net labels"
  (IO18 and IO19), "pdf2kicad: keep both pins of crystals drawn in
  separate pieces" (Y1), "pdf2kicad: take an Altium power port's name
  from where it is printed" (5V, GND, USBVCC and D1.1), "pdf2kicad:
  take Altium net labels drawn on bare pins" (J2 to J5), "pdf2kicad:
  take Altium junction dots in the accent color" (D1.1), "pdf2kicad:
  draw downward global labels downwards" (J4, J5), "pdf2kicad: draw
  power port names as they are printed", "pdf2kicad: place vertical
  residual texts in their boxes", "pdf2kicad: turn Altium labels away
  from bare pins" (J2 to J5), "pdf2kicad: keep the pin numbers of
  upright stock passives", "pdf2kicad: keep Altium power ports on
  pins of unrecovered parts" (R6), "pdf2kicad: leave a designator to
  the symbol it fits" (R6) and "pdf2kicad: draw power symbols away from
  their wires whatever the name";
  beads Pdf2KiCad-4ba, -0yo, -vqz, -9dt, -9vk, -7o0, -bt4, -h8s, -0ly,
  -d2u, -9ji, -g8o, -a03, -ary, -6d4, -obn and -jlr; the design document
  `doc/specs/2026-11-29-altium-print-scale-design.md`; the drawing counts
  quoted in `README.md`.

### ESP32-C3 ABrobot OLED board, zhuhai-esp

- Repository: <https://github.com/zhuhai-esp/ESP32-C3-ABrobot-OLED>
- File used: `Document/ESP32C3 OLED原理图.pdf` (Altium Designer, llPDFLib;
  kept locally as `esp32-c3-abrobot-oled_schematic.pdf`), git blob
  `4abb5b316d6282475c3d2213472d152d853d1ebe`, SHA-256
  `b9c3eab4e10bbf386855f358b2fa5ed137b8896fa8153f56c5c5375dc1d73317`.
- Used in: the commits "pdf2kicad: recover Altium PDFs re-encoded to
  PDF/A", "pdf_dump: read pin numbers printed inside the body on the
  pin's row" (header JP1), "pdf2kicad: take rotated Altium header
  values, never pin names" (B12, JP3 and pin labels read as designators),
  "pdf2kicad: keep Altium pin names inside a body from becoming
  designators" (the display module JP3, its pin labels, D2 and R4),
  "pdf_dump: read Altium bodies drawn as one closed path" (11 resistors),
  "pdf2kicad: keep pins that start inside an Altium symbol's outline"
  (D1 and D2), "pdf2kicad: take Altium designators off the prefix
  list" (USB1 and EPCU1), "pdf2kicad: draw downward global labels
  downwards", "pdf2kicad: place vertical residual texts in their
  boxes" and "pdf2kicad: keep the pin numbers of upright stock
  passives";
  beads Pdf2KiCad-8k5, -2gk, -9i6, -ehx, -xyc, -vqz, -d2u and -a03; the design
  document `doc/specs/2026-11-29-altium-print-scale-design.md`; the drawing
  counts quoted in `README.md`.
