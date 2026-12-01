# 07 · Geometry pipeline: SVG artwork to galvo paths

Research report, 2026-11-15. Nothing here was tested on the laser or on the Pi.

**Labels.** [code] = read in a source file, with path and line. [code, measured] = a number I got today by running my own standard-library prototype over the real artwork on the Windows PC (scripts in section 10). [vendor] = vendor or official documentation. [forum] = a user report. [inferred] = my reasoning. Code from the downloaded references was read and never run, so every statement about how svgelements, MeerK40t or galvoplotter behaves comes from reading it.

**Read against the draft design** as it stood when I finished: `docs/engraving-profile.md` ("the profile"), the geometry part of `docs/superpowers/specs/module-contracts.md` ("the contracts", lines 16-157) and `station/src/laserstation/geometry/flatten.py`. Those files were still changing.

**Short path names.**
- `ART/` = sample reference SVG artwork set used during geometry prototyping
- `REFS/` = `<scratch>\refs\`
- `SVGE` = `REFS/svgelements-git/svgelements/svgelements.py` (git HEAD 9794fc9 of 2024-10-17, version string 1.9.6; the PyPI wheel 1.9.6 is from 2023-08-17, so its line numbers may differ)
- `MK/` = `REFS/meerk40t-git/meerk40t/` and `GP` = `REFS/pypi-galvoplotter-0.2.0/galvo/controller.py`

## What this means for the design

**The draft holds up.** The evidence supports these choices:

1. **A flat profile of filled paths in face millimetres.** All eight real artwork files can be reduced to it, and it keeps every svgelements pitfall away from network input (sections 2 and 3).
2. **Union of paths, each with its own fill rule.** This is what the artwork means, and it is what MeerK40t's hatch gets wrong in both directions (section 5).
3. **`flatten.py`.** It is Wang's formula, the method I would have picked. 0.01 mm is a quarter of the spot and costs 3,221 vertices on the sample top (section 4).
4. **A hatch grid fixed to the face origin, and rejecting instead of clipping.** galvoplotter silently skips a point outside the field [code] `GP:509-522`; if a jump is skipped and the following mark is not, the mark starts from wherever the mirrors were [inferred].
5. **Reference renders from headless Chrome.** I did the same with an independent prototype, and it agreed with Chrome to within one 0.033 mm pixel on all four revision B files (section 5).
6. **shapely and numpy on the Pi.** Both are in Debian 13 for arm64, and shapely also has a Python 3.13 aarch64 wheel on PyPI (section 6).

**Change or add, most important first:**

1. **`normalize_svg` must treat white fills as knock-outs.** The contract says anything that isn't an engrave colour is ignored [code] `docs/superpowers/specs/module-contracts.md:134`. The end-plate artwork paints white shapes over black to cut the keys out of the keyboard icon and the buttons out of the controller, 19 and 6 shapes [code] `ART/concepts.html:64, 273-293`. Ignoring them engraves solid blocks [inferred]. Rule: in document order, black adds and white subtracts; the guide blue is ignored; any other paint is an error. The top face has no white shapes, so tomorrow's top rehearsal is not affected.
2. **Heal hairline seams before hatching.** Coordinates rounded to three decimals leave 1 µm seams between shapes that should touch. On the real QR artwork a hatch line fell into a seam in 180 of 600 grid positions and marked up to 11 mm inside modules that should stay bare [code, measured]. `min_length_mm` doesn't catch it, because the line runs along the seam. Fix it in `Region` (close then open by about 0.005 mm) or in `hatch` (three sub-lines and a majority vote, which I measured: 0 of 600).
3. **In the converter, don't trust svgelements' coordinates or defaults.** With our files it returns 3.7795 × (x + 0.5), keeps half-parsed paths by default, turns unknown paints into black, and adds the children of `mask` or `symbol` to the drawing (section 3).
4. **Start with `bidirectional = False`, and with 45°.** Untuned delays show as a comb on both edges when lines alternate. `PassSpec` defaults to bidirectional at 0°. Report 06 already recommends 45°.
5. **Preview more than the bounding box.** Trace the fixed engrave-window rectangle and the job's convex hull. The fixed rectangle is what shows whether the workpiece is seated. The red dot also needs its own offset calibration (section 7).
6. **Change one line of exporter advice in the profile.** "At most 3 decimals" is fine, but add: shapes that should touch must overlap by 0.01 mm or more.
7. **Decide the thin-line guideline.** The profile asks design tools for lines of 0.3 mm or more. Fine vector logos can include 0.15 to 0.20 mm linework [measured] (section 1), which should be verified on scrap.
8. **Give label strokes a width.** A one-spot-wide line at 1.5 to 2 mm is faint, and worse on gold. Stroke the glyphs 0.12 × the capital height wide and hatch them. If drawing our own glyphs proves slow, Hershey Simplex is 3.5 kB and its licence allows it (section 8).
9. **Use the prototype's interval hatcher as a second implementation in tests.** It needs no shapely, handles unions and knock-outs with interval arithmetic, and runs the sample top in 0.1 s. Two independent hatchers agreeing on the real files is strong evidence. It can also replace the shapely path for hatch passes if shapely ever becomes a burden.

## 1. What the artwork really contains

**Units and frame.** Every file has a root like `<svg width="81mm" height="62mm" viewBox="-0.5 -0.5 81 62">` [code] `ART/artwork/rev-b/top-laurel-rev-b-sample-nessdan-001.svg:2`. It is written by `svgDoc`, whose comment says "1 user unit = 1 mm, with a 0.5 mm margin" [code] `ART/concepts.html:595-596`. So the files are true size in millimetres. User-space (0, 0) is the corner of the 80 × 61 mm face, and the page starts at (−0.5, −0.5). Any tool that puts the viewBox corner at zero moves the artwork by 0.5 mm.

**Example jig geometry (80 × 61 mm face).** During prototyping, the reference workpiece had an 80 × 61 mm flat top face with two 1.5 mm end plates (83 mm total). If a jig stops against an outer plate, artwork `x = 0` is 1.5 mm inward from that stop.

**Guides.** Guides sit outside `<g id="engrave">` and use `fill="none" stroke="#2f7de1" stroke-width="0.12"` [code] `ART/concepts.html:584-594`. The engraved content is wrapped in `<g id="engrave">` [code] `ART/concepts.html:612-615`. So there are two independent ways to tell guides from artwork: the group and the colour.

**What is inside `#engrave`** (revision B files; "vertices" is after flattening to 0.01 mm) [code, measured]:

| File | Size | Visible drawables | Path commands | Vertices | Engraved area | Also contains |
|---|---|---|---|---|---|---|
| `top-laurel-rev-b-sample-nessdan-001.svg` | 79.9 kB | 41 path, 32 ellipse | 1,518 | 3,221 | 400 mm² | 25 hidden drawables, 2 strokes of 0.35 mm |
| `bottom-spec-label-rev-b.svg` | 120.6 kB | 54 path, 1 rect, 1 line | 5,049 | 5,680 | 677 mm² | 25 hidden drawables, frame stroke 0.4 mm, rule stroke 0.3 mm, even-odd QR |
| `plate-usba-keyboard-rev-b.svg` | 5.4 kB | 1 path, 20 rect | 185 | 527 | 38 mm² | 19 white knock-outs |
| `plate-usbc-console-rev-b.svg` | 4.6 kB | 2 path, 2 rect, 4 circle | 186 | 336 | 42 mm² | 6 white knock-outs |

The four first-sample files in `ART/artwork/` have the same structure (1,540, 6,273, 191 and 278 path commands). All eight load without a warning in the prototype.

**The files are not plain outlines.** They contain all of the following [code]:
- **Nested `<svg x y width height viewBox>`** for each inlined logo, written by `logo()` `ART/concepts.html:78-82`. Scale factors around 0.058–0.42 mm per SVG user unit in nested artwork [measured].
- **A CSS `<style>` block and hidden layers.** The wordmark file brings `.st0{display:none;}` and four hidden copies of the logo: white, gradient, yellow and orange, at lines 3-9, 53, 96, 102 and 104 of the top file. The hidden groups contain children with `class="st1"` (`display:inline`) and fills of `#FFFFFF`, `url(#SVGID_1_)`, `#FCD62B` and `#F89A35`. A reader that ignores `display:none` on an ancestor would paint the white copy over the black one and erase the wordmark [inferred].
- **Shapes that rely on the SVG default fill.** The visible wordmark paths have no `fill` attribute at all.
- **Inline `style` attributes and inherited fill** in the Inkscape logos, for example `style="fill:#000000;fill-opacity:1;fill-rule:nonzero;stroke:none;…"`, and a `<g style="…fill:#000000…">` whose paths carry no fill of their own (bottom file, line 106 onwards).
- **Stroked shapes that are artwork:** the laurel stems (`fill="none" stroke="#000" stroke-width="0.35" stroke-linecap="round"`) `ART/concepts.html:223-224`, the frame `<rect rx="2.2">` and the rule `<line>` `ART/concepts.html:97-101`. None names a join, and all have smooth corners.
- **Basic shapes with transforms:** 32 `<ellipse … transform="rotate(a cx cy)">` leaves `ART/concepts.html:230`, and `<g transform="translate(…)">` in the logos.
- **White knock-outs painted over black:** `metal()` and `KO` emit `fill="#fff"` in artwork mode `ART/concepts.html:64, 102-103, 273-293`. The d-pad is two overlapping white rectangles, so it cannot be written as two even-odd holes.
- **One even-odd path with arcs** for the QR code `ART/concepts.html:109-118`. Its four arcs are the only arc commands in a bottom file, and the other six files have none [code, measured].
- **Text is already outlined** by opentype.js with three decimals: `getPath(…).toPathData(3)` `ART/concepts.html:83-89`. There is no `<text>`, `<image>`, `<use>` or `clip-path` in any of the eight files [code, measured].

**Smallest features on the revision B top** [code, measured]:
- Thinnest drawn lines in complex logos are ~0.15 to 0.20 mm; typical ornament stems are ~0.35 mm.
- Thinnest designed gaps in bold wordmarks are ~0.2 to 0.3 mm.
- Smallest closed subpath is 0.20 × 0.40 mm.
- Engraved bounding box is x 10.63 to 69.37, y 11.01 to 49.74. Coverage is 400 mm², 12 % of the 76 × 43 mm window.
- On the bottom, a QR module is 0.571 mm.

**QR seams.** Module positions and sizes are rounded to three decimals, and artwork mode adds no overlap (`e = ART ? 0 : 0.004`) [code] `ART/concepts.html:111-114`. In `bottom-spec-label-rev-b.svg` 12 of the 28 column boundaries and 12 of the 28 row boundaries have a gap of exactly 0.001 mm between neighbouring modules, and there are 218 side-by-side and 224 stacked pairs of dark modules [code, measured]. A browser hides this. A vector hatch does not: plain hatching at 0.03 mm gives 2,272 segments shorter than 0.05 mm. Worse, in 180 of 600 positions of the scanline grid that I tried, one hatch line fell into a row seam and marked up to 11 mm of metal inside modules that should stay bare [code, measured]. The QR code is on the factory-engraved bottom, but the file is a test fixture, and any tiled design can do the same.

## 2. The artwork contract

### The profile, rule by rule, against the evidence

| Rule in `docs/engraving-profile.md` | What the evidence says |
|---|---|
| Only `<path>` under the root, with `d`, `fill-rule`, `id` | Sound. Everything in the real files reduces to it: shapes and arcs to curves, transforms baked in, strokes to outlines, knock-outs by subtraction. All 11 svgelements pitfalls in section 3 are then out of reach of a network job. |
| Paths are unioned | Right. It also lets a simple exporter write a round stroke as overlapping pieces (a rectangle per segment and a disc per vertex) with no boolean step [inferred]. It cannot express a knock-out across paths, so a converter has to subtract. |
| `width="80mm" height="61mm" viewBox="0 0 80 61"` | Today's files are `-0.5 -0.5 81 62`. Face coordinates are the same, so the converter moves nothing, but it must not inherit the parser's 0.5 mm shift (section 3, pitfall 1). |
| Engrave window x 2 to 78, y 9 to 52 | The revision B top (y from 11.01) and bottom (x 3.80 to 76.20, y 10.29 to 50.70) are inside. The first sample's top starts at y 8.01 and is rightly refused [code, measured]. |
| No arcs, no shapes, no transforms | Fine. Arc commands are rare in the sources (4 in each bottom file), and `rect rx`, `circle` and `ellipse` convert to a handful of cubics each. |
| At most 2,000 paths, 200,000 commands, 1,000,000 bytes | The real files have at most 73 drawables and 6,273 path commands. Flattened to M/L/Z at 0.002 mm the largest is 10,512 vertices [code, measured]. Plenty of room. |
| Flatten to 0.01 mm | Fine (section 4). |
| Exporters write at most 3 decimals | Fine for size, but it is exactly what made the QR seams. Add "shapes that should touch must overlap by 0.01 mm or more", and make the station tolerant anyway (section 5). |
| Design tools: line 0.3 mm or more, gap 0.25 mm or more, capitals 2.0 mm or more | Detailed vector logos may contain 0.15 to 0.20 mm linework and 0.2 to 0.3 mm gaps; either scale them up or verify them on a test grid. |

### What the converter should accept (the "rich" input)

The converter needs a contract too, or it quietly drops things. This is the smallest set that covers today's files [inferred from section 1]:

| Item | Rule |
|---|---|
| Root | `width` and `height` in mm equal to the `viewBox` width and height, so 1 unit = 1 mm. Check this from the raw attributes. |
| Scope | Only content inside `<g id="engrave">` is converted. Outside it, shapes with `fill="none"` and `stroke="#2f7de1"` are guides and are ignored; anything else is an error. The contracts select by colour alone; using the group as well costs nothing. |
| Elements | `g`, `path`, `rect`, `circle`, `ellipse`, `line`, `polyline`, `polygon`, nested `svg` with a `viewBox` and uniform scale, `style` with plain `.class{…}` rules, `defs` and gradients that nothing visible uses. |
| Refused | `text`, `image`, `use`, `symbol`, `clipPath`, `mask`, `filter`, `pattern`, `marker`, `foreignObject`, `script`, and the attributes `clip-path`, `mask`, `filter`, `opacity` below 1, `stroke-dasharray`. The contracts already refuse most of these. They honour `use`, which no real file contains and which svgelements expands by replaying the target (section 3, pitfall 9). |
| Paint | Black (`#000`, `#000000`, `black`) adds. White (`#fff`, `#ffffff`, `white`) subtracts what was painted before it. `none` does nothing. Any other paint is an error, not a silent skip. SVG defaults apply: fill black, stroke none. |
| Hidden | `display:none` drops the element and its subtree. `visibility:hidden` drops the element. |
| Strokes | Width at least 0.10 mm after transforms, uniform scale. Caps and joins as written. In today's files a round or a mitre join gives the same outline to within microns, because every stroked corner is smooth [inferred]. |
| Output | A profile file, then checked two ways: it parses with `parse_profile_svg`, and its rendering matches a browser's rendering of the input. |

In the existing files the nested viewports fit their content to within 0.004 mm, so the clip a browser applies to a nested `<svg>` changes nothing [code, measured].

## 3. Parsing with svgelements, and its pitfalls

**What it is.** One pure-Python file of 9,671 lines, MIT licence, no dependencies [code] `REFS/svgelements-git/setup.cfg`, `LICENSE`. The PyPI release is a universal wheel `svgelements-1.9.6-py2.py3-none-any.whl` uploaded 2023-08-17 [vendor] https://pypi.org/pypi/svgelements/1.9.6/json. Debian 13 packages 1.7.2 as `python3-svgelements` [vendor] https://packages.debian.org/trixie/python3-svgelements, so use pip or vendor the file. Its own CI tests Python 3.6, 3.9 and 3.11 [code] `REFS/svgelements-git/.github/workflows/unittests.yml`. MeerK40t vendors the same parser, also marked 1.9.6, and builds its AppImage on Python 3.13 [code] `MK/svgelements.py:46`, `REFS/meerk40t-git/.github/workflows/appimage.yml:16`. I did not run it on 3.13.

**Recipe** (API from [code] `SVGE:8990-9002`, `5771-5772`, `6419-6431`, `6499-6508`):

```python
svg = SVG.parse(stream, reify=True, ppi=25.4, on_error="raise")   # ppi=25.4 makes 1 px = 1 mm
vb = svg.viewbox                                                  # x, y, width, height of the root viewBox
def walk(node, in_engrave=False):                                 # Group and SVG are lists; no parent pointers
    for e in node:
        if isinstance(e, Group):
            yield from walk(e, in_engrave or e.id == "engrave")
        elif isinstance(e, Shape):
            p = Path(e); p.reify(); p.approximate_arcs_with_cubics()
            yield in_engrave, e, p      # p holds Move, Line, Close, QuadraticBezier, CubicBezier
# then: user_x = parsed_x / (svg.width / vb.width) + vb.x   (same for y); flatten from the control points yourself
# fill rule, caps and joins are only in e.values.get("fill-rule") and so on; e.fill.value is None for "none"
```

`Path(e)` followed by `reify()` is the same as the contracts' `shape.segments(transformed=True)`: both apply the transform that a rotated ellipse keeps [code] `SVGE:7022-7050, 6494-6497`. MeerK40t itself calls `SVG.parse(source=…, reify=False, width=…, height=…, ppi=…, color="black", transform=…)` and reads `fill-rule` from `element.values` [code] `MK/core/svg_io.py:1964-1973, 918-933`.

**What it gets right** [code]: `display:none` hides the element and its whole subtree, whether it comes from an attribute, a class or `style` (`SVGE:9040-9045, 9138-9143`). Nested `<svg>` gets the SVG 2 viewport transform including `x`, `y` and `preserveAspectRatio` (`SVGE:3309-3411, 9144-9181`). Arcs stay exact under transforms and convert to cubics, at most 36° of arc per cubic through `approximate_arcs_with_cubics` (`SVGE:5200-5216, 5497-5543, 6499-6508`). `rect`, `circle`, `ellipse`, `line`, `polyline` and `polygon` all convert to path segments (`SVGE:6711-6798, 6975-7020`). `<defs>` and `<clipPath>` content stays out of the drawing (`SVGE:9188-9196`), and `<use>` works by copying its target (`SVGE:8964-8988`). Parsing never opens an image file; that only happens in `Image.load()` (`SVGE:8529-8542, 8666-8712`).

**Pitfalls** [code], all read and not run:

| # | Behaviour | Where | Consequence for us |
|---|---|---|---|
| 1 | Output is in CSS pixels with the viewBox corner at zero. Millimetres use the factor 0.0393701, not 1/25.4. | `SVGE:965-968, 8888-8896, 9147-9176, 3362-3411` | With defaults our files come out as 3.7795 × (x + 0.5). With `ppi=25.4` they are in mm but still shifted by 0.5, and the scale is 1.00000054. Convert back as in the recipe. Check "true size" from the raw attributes, not from the parser. |
| 2 | `on_error` defaults to `"ignore"`: a path with bad data is kept half-parsed. The tokenizer also stops without an error at the first character it doesn't know. | `SVGE:9001, 9230-9270, 268-278, 348-351` | A damaged path converts partly. Pass `on_error="raise"`, and compare the result with a browser rendering. |
| 3 | Every attribute is inherited by children. Only `viewBox`, `preserveAspectRatio`, `id`, `class` and `clip-path` are removed. | `SVGE:9046-9060, 6568-6575` | A `<rect>` without `x` or `y` inside a nested `<svg x= y=>` takes the parent's values. |
| 4 | Unknown elements are not containers. Children of `symbol`, `mask`, `marker`, `a` or `switch` are added to the drawing. | `SVGE:71-89, 9280-9283` | A mask's shape would be converted as artwork. Refuse these elements by name. |
| 5 | It parses geometry and does not render. `visibility:hidden`, `opacity`, clip paths and the nested-viewport clip are not applied. Fill rule, caps, joins and dashes stay as raw strings in `.values`. | `REFS/svgelements-git/test/test_parsing.py:600-605, 782-795`; `SVGE:9289-9295` | Shapes hidden by `visibility` come back as normal shapes, and a clipped shape comes back whole. |
| 6 | A paint string it doesn't know becomes opaque black, including `url(#gradient)`. | `SVGE:1200-1216, 1523-1526` | A gradient fill would match the engrave colour. Read the raw `fill` string, not only the parsed colour. |
| 7 | CSS rules apply only to elements that start after `</style>`. Selectors are `*`, tag, `#id`, `.class`, `tag.class`. A declaration with a second colon is dropped. | `SVGE:9342-9358, 9066-9105` | A style block at the end of a file is ignored. |
| 8 | Namespace declarations are written into the inherited values, so `xmlns:display="none"` or `xmlns:fill="…"` changes how later elements are read. A browser ignores them. | `SVGE:9385-9388` | The parser can see something other than what a browser shows. |
| 9 | `<use>` is expanded by replaying the target. A self-reference recurses to Python's limit, and nested uses multiply. | `SVGE:8964-8988` | Denial of service on untrusted input. |
| 10 | After a nested `<svg>`, the basis for percentages is not restored. | `SVGE:9176` | Percent lengths later in the file are wrong. |
| 11 | With numpy installed, `npoint` takes a different path and expects arrays. | `SVGE:3772-3817` | Results could differ between machines. Flatten from control points instead, as the draft does. |

The draft already keeps svgelements out of the network path, which closes all of these for jobs. For the converter, the browser comparison is what catches the rest.

**Is another parser better on Python 3.13 on arm64?** Not as a drop-in [inferred]. svgelements is pure Python, so the architecture doesn't matter. The other pure-Python libraries I know handle path strings, not documents with CSS and nesting (from memory, not checked today). Renderers such as librsvg solve a different problem, but `rsvg-convert` would give the Pi a browser-like reference without Chrome: `librsvg2-bin` 2.60.0 is in Debian 13 for arm64 [vendor] https://packages.debian.org/trixie/librsvg2-bin.

**XML safety.** Python's parsers use Expat, and "Expat versions lower than 2.7.2 may be vulnerable to the billion laughs, quadratic blowup and large tokens vulnerabilities"; check `pyexpat.EXPAT_VERSION` [vendor] https://docs.python.org/3.13/library/xml.html. Debian 13 lists libexpat1 2.9.0 [vendor] https://packages.debian.org/trixie/libexpat1. The contracts' refusal of `<!DOCTYPE` and `<!ENTITY` and the size cap cover it either way [inferred].

## 4. Curve flattening

**Algorithm.** Cut each Bézier into n equal parameter steps using Wang's formula. With M the largest second difference of the control points: quadratic n = ⌈√(M / (4·tol))⌉ with M = |P0 − 2P1 + P2|; cubic n = ⌈√(3M / (4·tol))⌉ with M the larger of |P0 − 2P1 + P2| and |P1 − 2P2 + P3|. Skia states it as n = √(M · precision · d(d−1)/8) and says it "gives the minimum number of evenly spaced (in the parametric sense) line segments" that keeps every line within 1/precision of the curve [vendor] https://raw.githubusercontent.com/google/skia/main/src/gpu/tessellate/WangsFormula.h. `flatten.py` computes the same n from the second derivative (2M and 6M over 8·tol) [code] `station/src/laserstation/geometry/flatten.py:36-37, 62-64, 87-98`. The method has no recursion and gives the same result on every machine.

**Arcs**, for the converter: convert to centre form (SVG 2, B.2.4 and B.2.5) [vendor] https://www.w3.org/TR/SVG2/implnote.html#ArcConversionEndpointToCenter, then to cubics, or sample with n = ⌈|Δθ| / (2·acos(1 − tol/r))⌉ with r the larger radius.

**Tolerance.** 0.01 mm is a quarter of a 40 µm spot and five steps of the galvo: galvoplotter's default is 500 units per mm, 2 µm per unit [code] `GP:52`. Finer than about 0.002 mm is pointless. The tolerance costs almost nothing: the revision B top needs 2,508 vertices at 0.02 mm, 3,221 at 0.01, 4,157 at 0.005 and 6,073 at 0.002 [code, measured]. For comparison, the jig is planned for about ±0.2 mm. Keep 0.01.

**Rounding** [code]: galvoplotter's `list_mark` and `list_jump` truncate with `int()` `GP:1162-1195`. A driver of our own should round.

## 5. Hatch fill

**Two ways to get the fill.** The draft builds a polygon region with shapely (exact arrangement, winding per face, union) and cuts hatch lines against it. The prototype never builds polygons: it keeps sorted x-intervals per hatch line. Both are sound. The interval method, as the prototype does it:

1. Turn each fill into closed polylines with its fill rule. Turn each stroke into convex pieces: one rectangle per segment and one disc per vertex, all wound the same way. Their non-zero union is exactly a round-joined, round-capped stroke.
2. Rotate everything by minus the hatch angle. Hatch lines are then horizontal at y = (k + ½)·d on one global grid shared by all shapes.
3. For every polygon edge that is not horizontal, add an x-crossing with direction +1 or −1 to each scanline with y_low ≤ y < y_high. The half-open rule means vertices and horizontal edges need no special cases, and a closed polygon always gives an even number of crossings.
4. Per paint operation and scanline, sort the crossings and sweep. Non-zero: inside while the running sum is not zero. Even-odd: inside while the count is odd. That gives the operation's intervals.
5. Combine in document order: black is interval union, white is interval subtraction.
6. Do steps 3 to 5 on three sub-scanlines at y − 0.01, y and y + 0.01 mm and keep what at least two agree on. Then merge gaps under 0.01 mm and drop segments under 0.02 mm.
7. Rotate the segments back. Each segment is one jump and one mark.

**Non-zero and even-odd** are both needed: the glyph and logo paths are non-zero, and the QR path is even-odd [code] section 1. Counting winding per path and combining afterwards keeps each path's own rule, which is also what the draft's `Region` specifies.

**Union.** A point is in the final mask once, however many shapes cover it. MeerK40t shows the two ways to get it wrong [code]: its hatch pairs the sorted crossings (`actives[i-1], actives[i]`), which is even-odd over everything it is given `MK/core/geomstr.py:3539-3597`, `MK/fill/fills.py:131-220`. `as_geometry` hatches all outlines together, so by that pairing an overlap comes out blank [inferred], and `as_geometries` hatches each outline separately, so an overlap is hatched twice [inferred] `MK/core/node/effect_hatch.py:348-400, 433-467`.

**Check against a browser** [code, measured]. I rendered the four revision B files in headless Chrome at 8× (0.033 mm per pixel) and compared them with the prototype's mask. Leaving out the anti-aliased edge pixels, 0.08 to 0.15 % of the dark pixels disagree, and every one of those is a pixel on the edge of the prototype's mask. So the two agree to within one pixel everywhere. That covers hidden CSS layers, nested viewports, default fills, strokes, the even-odd QR code and the white knock-outs. One thing to know for the reference tests: on horizontal edges Chrome's anti-aliasing has only a few levels (I saw 63, 127 and 191), so a plain 50 % threshold flips whole rows of pixels when an edge lies near a pixel centre. A plain threshold gave 1.4 % mismatch on the top and 2.1 % on the bottom. Leave edge pixels out, or allow one pixel, as the contracts already plan.

**Seams: why step 6, and what to do in the draft.** The vote removes slivers and closes seams thinner than about 0.02 mm, which is half a spot and could not be marked anyway. On the QR file, single-sample scanlines marked inside dark modules in 180 of 600 grid positions. With the vote, none of the 600 did. The length filter removed the 2,250 sliver segments while changing the area by 0.01 % [code, measured]. In the shapely design the equivalent is to heal the region once: a closing and then an opening by about 0.005 mm, that is `buffer(+r).buffer(-2r).buffer(+r)` with mitre joins [inferred, not run; shapely isn't installed on this PC]. The contracts' removal of slivers under 1e-6 mm² does not do this: a 1 µm × 0.57 mm seam is 5.7e-4 mm² and is attached to the rest of the region.

**Ties** [inferred]. With three-decimal coordinates and lines at (k + ½)·d, a hatch line at 0° will sometimes lie exactly on a horizontal edge: an edge at y = 10.025 with d = 0.05, or at y = 10.02 with d = 0.04. The half-open rule in step 3 gives one defined answer. When lines are cut against a polygon, the answer depends on the library and on rounding, and it changes the mark by one line at that edge. Add that case to the hatch tests. At 45° it cannot happen for axis-aligned edges.

**Line spacing.** LightBurn's rule: "The ideal Line Interval will produce lines that just touch, without overlapping" [vendor] https://docs.lightburnsoftware.com/2.1/Reference/CutSettingsEditor/FillMode/. Report 06 works the spot out at about 47 µm and proposes 0.04 mm, and I have nothing better: start there and let the grid decide between 0.03 and 0.05.

**Direction: unidirectional first.** LightBurn on galvo timing: laser-on delay "Too high a value will leave gaps, while too low a value may cause excessive burning at the start of a cut", and the reverse for laser-off [vendor] https://docs.lightburnsoftware.com/2.1/Reference/CutSettingsEditor/GalvoSpecificCutSettings/. Start and end errors differ. If all lines run the same way, an error moves a whole edge evenly. If lines alternate, the same error shows as a comb on both edges [inferred]. A LightBurn forum user writes "TCON/TCOFF is critical for all rasters that use bidir, cross hatch, or rotation" and calibrates on a raster that is "unidirectional (not bidir), oriented horizontally, with no rotation, single pass" [forum] https://forum.lightburnsoftware.com/t/how-to-calibrate-tcon-tcoff-for-galvos-bjjcz/172933. Our delays are untuned tomorrow. MeerK40t offers both, with bidirectional as its default (`unidirectional = False`) [code] `MK/core/node/effect_hatch.py:41-74`.

**Angle and cross-hatch.** 45° [inferred], as report 06 also concludes: axis-aligned thin strokes are then all crossed the same way (a 0.17 mm line gives 0.24 mm segments instead of either a few long lines or many 0.17 mm ones), and axis-aligned seams cannot line up with a hatch line. A cross-hatch is a second pass turned 90° [vendor] FillMode page above. It doubles the time. It is the first thing to try against the fading on gold.

**Order.** Scan order, all shapes at once, as drafted. LightBurn's default is the same, "Fill All Shapes at Once", and it warns that its travel-saving flood fill is "very sensitive to machine tuning and backlash" [vendor] FillMode page above. Numbers for the revision B top at 0.03 mm, 11,446 segments and 13.4 m of marking [code, measured]:

| Order | Jump travel | Estimated time |
|---|---|---|
| Unidirectional, scan order (recommended) | 93 m | 44 s |
| Unidirectional marks, lines visited back and forth | 53 m | 34 s |
| Bidirectional | 40 m | 30 s |
| Unidirectional, island by island (76 islands) | 35 m | 29 s |

The estimate uses 1000 mm/s marking, 4000 mm/s jumps and 0.6 ms per segment. The 0.6 ms is about the sum of galvoplotter's default delays in microseconds: laser on 100, laser off 100, end 300, jump 8 to 200 [code] `GP:41-77, 1202-1261`. At 0.05 mm the same four orders take 26, 20, 18 and 17 s. Island ordering made the bottom artwork worse (237 m against 172 m), because its frame is one island that spans the face [code, measured]. Time doesn't matter at this volume, so take the simplest order.

**Outline pass: no** [inferred], as report 06 also concludes. At 0.03 to 0.05 mm spacing the line ends overlap and the edge is already smooth, and an outline exposes the edge twice. EZCAD's "Mark Contour" and LightBurn's line-plus-fill sub-layers exist for this [vendor] https://docs.lightburnsoftware.com/galvo/EzcadHatchQuickTranslation.html. The draft's `contour` pass kind keeps the option open.

**Inset for beam width: no** [inferred]. Marks grow by about half a spot per edge, 0.02 mm, which is a tenth of the jig tolerance.

## 6. Libraries and run time on the Pi

| Library | Role in the draft | Availability on Debian 13, Python 3.13, arm64 |
|---|---|---|
| Standard library (`xml.etree`, `math`, `zlib`) | Profile parser, flattening | Present. It is also all the prototype needs |
| numpy | Allowed | apt `python3-numpy` 1:2.2.4, 19.8 MB installed [vendor] https://packages.debian.org/trixie/python3-numpy |
| shapely | `Region` | apt `python3-shapely` 2.1.0, needs numpy and GEOS 3.12 or later [vendor] https://packages.debian.org/trixie/python3-shapely; PyPI 2.2.0 has a cp313 manylinux aarch64 wheel and needs numpy 1.26 or later [vendor] https://pypi.org/pypi/shapely/2.2.0/json |
| svgelements 1.9.6 | Converter only | Pure-Python wheel from PyPI [vendor] link above; apt has 1.7.2, which is older than the code I read |
| pyclipper | Not in the draft; an alternative for offsets and unions | apt `python3-pyclipper` 1.3.0.post6 [vendor] https://packages.debian.org/trixie/python3-pyclipper; PyPI 1.4.0 has a cp313 manylinux aarch64 wheel, MIT [vendor] https://pypi.org/pypi/pyclipper/1.4.0/json |
| piwheels | Not usable | "does not currently support the 64-bit version of the Raspberry Pi OS" [vendor] https://www.piwheels.org/faq.html |

**Measured on this PC** with the prototype (Ryzen 9 9950X3D, CPython 3.10, pure Python) [code, measured]:

| Case | Parse and flatten | Hatch with vote and filters | Result |
|---|---|---|---|
| Revision B top, 0.03 mm | 0.010 s | 0.09 s | 11,446 segments, 13.4 m |
| Revision B top, 0.05 mm | 0.010 s | 0.06 s | 6,874 segments, 8.0 m |
| Stress: nine reduced copies of the top inside 73 × 43 mm (37,413 vertices), 0.03 mm | not timed | 0.40 s | 36,360 segments, 17.7 m |
| Solid 73 × 43 mm rectangle, 0.03 mm | not timed | under 0.01 s | 1,433 segments, 104.6 m |

The hatch runs at about 1.5 million crossings per second here. **Estimate for a Pi 4: 10 to 20 times slower** [inferred], so 1 to 2 s for a real job and 4 to 8 s for the stress case. Today's search summarised Geekbench Browser entries for the Pi 4 as roughly 300 to 350 single-core in Geekbench 6 [forum]; the result pages refused a direct fetch, so I did not read them. A current desktop core is about ten times that [inferred]. I have no numbers for the shapely path. Either way the plan is compiled before the pedal, as drafted, so this time is never felt at the machine.

## 7. The red-dot preview

**What I recommend** [inferred]: on the first pedal press, loop two shapes.
- **The fixed engrave-window rectangle**, 76 × 43 mm, 238 mm around. It is the same on every job, so the owner learns what "seated correctly" looks like: 2 mm from each end of the extrusion and 9 mm from each long edge. A shifted or reversed workpiece shows at once.
- **The convex hull of this job**, to show where the mark will land and that it is the expected job. For the revision B top the hull has 38 vertices and is 167 mm around [code, measured]. `Region.hull()` is already in the contracts.

The draft traces only the bounding box of the engraving. That shows where the mark lands, but a bounding box moves with every job, so it says little about how the blank sits.

**Why not the true contours.** They are 1,214 mm long on the revision B top [code, measured]. At MeerK40t's default red-light speed of 3000 mm/s [code] `MK/balormk/device.py:453-459`, `MK/balormk/controller.py:742-743, 1020-1022`, that is 2.5 loops a second, a visibly crawling dot. The bounding box (195 mm) gives 15 loops a second, the hull 18, and window plus hull about 7. LightBurn offers the same three and ranks them the same way: Bounds "is extremely fast, but doesn't represent complex shapes well", Hull "is nearly as fast", Contour "takes the longest to draw, but it's the most accurate" [vendor] https://docs.lightburnsoftware.com/2.1/Reference/GalvoFraming/. MeerK40t has hull, bounds, crosshair and geometry modes [code] `MK/balormk/livelightjob.py:72-75`.

**The red dot is not the beam.** "The red dot laser is separate from the marking laser", and LightBurn has Offset X/Y and Scale X/Y for it [vendor] https://docs.lightburnsoftware.com/2.1/Reference/DeviceSettings/GalvoBasicSettings/. MeerK40t has `redlight_offset_x`, `redlight_offset_y` and `redlight_angle` and applies them only to the red path [code] `MK/balormk/device.py:483-513`, `MK/balormk/livelightjob.py:483-511`. So the preview needs its own local calibration: mark a square on scrap, trace the same square in red, and adjust until they coincide. Until that is done the preview shows the job and roughly where, not exact alignment.

## 8. A single-stroke font for labels

The contracts plan a font drawn for this project, legible at 1.5 mm. That works. These are the facts if a ready-made one is wanted instead, and they bear on legibility either way.

- **Hershey Simplex** (the plain single-stroke roman set; MeerK40t's embedded copy names the data `futural`) has 95 glyphs for ASCII 32 to 126, with capitals about 21 units tall [vendor] https://paulbourke.net/dataformats/hershey/. MeerK40t embeds it as 3,515 bytes of text [code] `MK/tools/jhfparser.py:370-395`.
- **Licence:** "may be used by anyone for any purpose, commercial or otherwise", provided the acknowledgements travel with the data (created by Dr. A. V. Hershey at the U.S. National Bureau of Standards; format by James Hurt, Cognition, Inc.) and the data is not converted to the NTIS format [vendor] https://fedoraproject.org/wiki/Licensing/HersheyFontLicense. The text would go in the module header.
- **How to embed** [inferred]: a Python dict from character to (advance, list of polylines) in one module. The PyPI package `Hershey-Fonts` 2.1.0 is an alternative: pure Python, MIT, last released 2021 [vendor] https://pypi.org/pypi/Hershey-Fonts/json. One dict is less to depend on.
- **Legibility at 1.5 to 2 mm** [inferred]: a single pass is one spot wide, about 0.04 mm, so at 2 mm the stroke is 1/50 of the height. That is readable on black with a loupe or a phone and faint to the eye. On gold it is worse: the project's own sample showed that lines with capitals of 1.2 to 1.7 mm faded first, and the rule became bold and 2 mm or more [code] `ART/README.md:42-43, 52`.
- **So give the strokes a width.** Draw each glyph as a round stroke 0.12 times the capital height wide, at least 0.15 mm, turn it into a filled outline and hatch it like everything else. A 2 mm capital with a 0.24 mm stroke has the weight of a normal sans-serif. Use 2 mm on black and 2.5 to 3 mm on gold.
- **Don't rely on labels on the first grid** [inferred]: they are engraved with settings nobody has confirmed. Keep the layout deterministic, write the row and column values to the log, and add one corner mark for orientation.

## 9. Geometry checks before a job is accepted

The draft already checks the profile's rules, the engrave window, the field window and the configured limits. These are the checks I would add or tune:

| Check | Threshold to start with | Action |
|---|---|---|
| Not empty | Engraved area at least 0.5 mm² (the draft rejects "nothing to engrave") | Reject |
| Coverage | Over 50 % of the window | Hold for the owner. A solid 73 × 43 mm area is 105 m of marking at 0.03 mm [code, measured] |
| Hatch size | At most 150,000 segments and 150 m of marking per pass | Reject |
| Estimated time | L_mark / v_mark + L_jump / v_jump + N × delay per segment, with local settings; over 10 minutes | Reject |
| Shortest hatch piece | Drop under 0.02 mm, half a spot (the draft drops under 0.01) | Drop |
| Thin lines | Area removed by a morphological opening with a 0.15 mm square, over 2 % | Warn in the review |
| Thin gaps | Area added by a closing with a 0.10 mm square, over 1 % | Warn in the review |
| Cross-check on the Pi (optional) | `rsvg-convert` raster against our own render, edge pixels left out, over 0.5 % different | Hold |

**The thin-feature check** needs only the hatch intervals or the region: erode and dilate with a square, and compare areas. Measured with the prototype at 0.03 mm spacing [code, measured]:

| File | Removed by 0.10 mm | by 0.15 mm | by 0.20 mm |
|---|---|---|---|
| Revision B top | 0.18 % | 0.31 % | 3.2 % |
| Revision B bottom | 0.55 % | 0.77 % | 1.9 % |
| Revision B plates | 0.09 % | 0.09 to 0.10 % | 0.20 to 0.27 % |
| First-sample bottom (small print) | 2.0 % | 3.2 % | 6.7 % |
| First-sample plates (1.2 mm capitals) | 0.17 % | 0.23 to 0.26 % | 10 to 13 % |

The files that faded on the gold sample stand out, but not at one clean threshold. So this is a warning for the reviewer, not a verdict. The designer's own rules (bold, capitals of 2 mm or more on gold) do the real work [inferred].

## 10. The prototype, and what is not settled

**Prototype** (mine, standard library only, about 700 lines in the main file; reads the artwork and writes only to its own folder). Folder: `<scratch>\work07\`
- `egproto.py`: rich-SVG loader, flattening, strokes, scanline mask with black and white paint, opening, PNG preview writer.
- `analyze.py`: the counts and tables in sections 1, 5, 7 and 9.
- `robust.py`: voting, filters, ordering and the time model.
- `compare_chrome.py`: the comparison with Chrome.
- `out\`: preview PNGs and the Chrome screenshots.

Run any of them as `python -I <script> …`. The folder is session scratch space, so copy what is wanted. It is a measuring tool, not production code: there is no strict validation, and transforms are not checked for uniform scale.

**What to measure on the first day with the laser** (geometry only; report 06 has the full grids) [inferred]:
1. **Scale and orientation.** Mark a 20 mm square with one corner tick on scrap. Measure it with calipers, and note which way x and y run.
2. **Red-dot offset.** Trace the same square in red and adjust until it sits on the mark.
3. **Direction.** One filled 5 mm square unidirectional and one bidirectional at the same settings, and compare the edges.
4. **Thin features.** Lines and gaps of 0.10, 0.15, 0.20 and 0.30 mm in both directions. This settles the 0.3 mm guideline.
5. **One rehearsal** of the revision B top through the whole pipeline, compared by eye with the preview.

**Open questions**
1. The jig's datum and workpiece orientation determine the face-to-field transform.
2. Whether the station should enforce the 76 × 43 mm window or the 73 × 43 mm design area. I used the window, as the draft does.
3. Whether white knock-outs stay a converter matter (my recommendation) or the profile gains a second fill value. The plates need them; the top doesn't.
4. The real mark width on gold and on black. It sets the spacing, and whether fine 0.15 to 0.20 mm vector linework resolves cleanly on gold anodized aluminium.
5. Whether a cross-hatch reduces the fading on gold, and at what cost in heat and time.
6. Delay tuning. Until it is done, bidirectional hatching is untested, and the 0.6 ms per segment in the time estimate is a guess from library defaults.
7. The red dot's offset from the beam on this machine, and the fastest red-dot speed that still looks steady.
8. The real run time on the Pi 4 for the shapely path and for the prototype, and `pyexpat.EXPAT_VERSION` there.
9. The svgelements behaviours in section 3 are from reading. Each one the converter depends on needs a test.
10. The healing distance (0.005 mm), the vote distance (0.01 mm) and the minimum segment (0.02 mm) are set against an assumed 40 µm spot. The shapely healing recipe is untested.

## Sources

Local, read only: `ART/concepts.html`, `ART/README.md`, `ART/artwork/*.svg`, `ART/artwork/rev-b/*.svg`, `SVGE`, `REFS/svgelements-git/test/test_parsing.py`, `MK/fill/fills.py`, `MK/core/geomstr.py`, `MK/core/node/effect_hatch.py`, `MK/core/svg_io.py`, `MK/balormk/livelightjob.py`, `MK/balormk/device.py`, `MK/balormk/controller.py`, `MK/tools/jhfparser.py`, `GP`, and this repo's `docs/engraving-profile.md`, `docs/superpowers/specs/module-contracts.md`, `station/src/laserstation/geometry/flatten.py`, `docs/research/06-anodized-marking.md`.

Web, fetched 2026-11-15: the URLs given inline. Also SVG 2 on fill rules, https://www.w3.org/TR/SVG2/painting.html#WindingRule, cited from memory and not fetched today. The shared web-search budget ran out before I could confirm ComMarker's spot-size figure or open the Geekbench pages.
