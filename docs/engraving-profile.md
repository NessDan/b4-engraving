# Engraving profile, version 1

> Contract between any design tool (the built-in web editor, `laserctl`, or an external exporter) and the station's geometry parser in `station/src/laserstation/geometry/`. Change it only together with the station's parser and its shared profile test vectors.

A job's artwork is one SVG file that follows this profile. The profile is deliberately tiny: the station's parser has to be small enough to test exhaustively, because whatever it accepts gets burned into metal.

Anything richer (text, strokes, transforms, styles, shapes, nested SVGs, images) must be converted to the profile before it becomes a job.

## Example

```xml
<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" viewBox="0 0 80 61" data-engraving-profile="1">
  <title>NESSDAN</title>
  <path d="M20 20 L60 20 L60 40 L20 40 Z M25 25 L25 35 L55 35 L55 25 Z" fill-rule="evenodd"/>
  <path d="M30 28 C32 26 38 26 40 28 C42 30 48 30 50 28 L50 32 L30 32 Z"/>
</svg>
```

## Coordinates

- One unit is one millimetre.
- The origin is the top-left corner of the configured work area (`[jig]` in `station.toml`), with the artwork reading upright. x runs right, y runs down.
- `width`, `height`, and `viewBox` must match the face dimensions configured in `[jig]` (`face_width_mm` × `face_height_mm`, default `90 × 90 mm` in `station.example.toml`; the example above uses an `80 × 61 mm` face).
- **Engrave window:** every flattened point must lie inside the configured `[jig]` engrave window (`engrave_x_min_mm ≤ x ≤ engrave_x_max_mm` and `engrave_y_min_mm ≤ y ≤ engrave_y_max_mm`). A design tool should keep artwork 1.5 to 2 mm inside the window edge.

## Rules the station enforces

A file that breaks any rule is rejected, with the reason reported to the backend. Nothing is clipped, fixed up or guessed.

**File**
1. Pure ASCII XML: every byte is below 0x80, there is no byte-order mark, and the file is at most 1,000,000 bytes. An XML declaration, if there is one, says version 1.0 and names no encoding but UTF-8. (ASCII keeps the file's SHA-256 the same whether it travels as bytes or inside JSON. A buyer's text belongs in the job's label, not in `<title>`.)
2. No `<!DOCTYPE>`, no entity declarations, no processing instructions except the XML declaration. Comments are allowed and ignored.

**Root element**
3. `<svg>` in the namespace `http://www.w3.org/2000/svg`.
4. Exactly these attributes: `width="80mm"`, `height="61mm"`, `viewBox="0 0 80 61"`, `data-engraving-profile="1"`. The viewBox is that literal text: four numbers with one space between each, and no commas or other white space. Numbers may be written with decimals (`80.0mm`), with a digit on both sides of the point, at most 7 digits before it and 12 after it, and no sign or exponent. The width and height must match the face the station is set up for.

**Children**
5. Directly under the root: any number of `<title>` and `<desc>` (ignored), and at least one `<path>`. No other elements. No nesting. Only `<svg>` declares a namespace.
6. A `<path>` has `d` (required), and optionally `fill-rule` (`nonzero`, the default, or `evenodd`) and `id` (ignored). No other attributes: no `fill`, `stroke`, `style`, `class` or `transform`.
7. At most 2,000 paths, 200,000 path commands and 1,000,000 points in total. Points are counted as curves are flattened: one for each move, line, H and V, and for each curve the number of equal steps it is cut into, even when it is a straight line. That number is √(D / 0.08) rounded up, at least 1, where D is 2 × |p0 − 2p1 + p2| for a quadratic and 6 × the larger of |p0 − 2p1 + p2| and |p1 − 2p2 + p3| for a cubic, and the length |(x, y)| is √(x² + y²).

**Path data**
8. Commands allowed: `M L H V C Q Z`, all absolute, and `z`, which means the same as `Z`. Relative commands (`m l h v c q`) are refused, because a browser adds their steps up in single precision and the station in double, so after many steps the preview could differ from the engraving. Smooth curves (`S T s t`) are refused, because each takes its first control point from the curve before it, so a long chain of them builds on every step's rounding and a browser's chain drifts away from the station's; write the curve as `C` or `Q` with its control points. No arcs (`A a`): convert them to curves.
9. Every number in path data is a plain decimal on a 0.001 mm grid: an optional minus sign, 1 to 3 digits, and optionally a decimal point followed by 1 to 3 digits. As a pattern: `-?[0-9]{1,3}(\.[0-9]{1,3})?`.
   - Leading and trailing zeros count as digits: `020.500` is fine, `0020` and `20.0000` are not.
   - No plus sign, no exponent, no point without a digit on each side (`.5` and `20.` are refused), and nothing finer than 0.001.
   - Between two numbers there is white space (space, tab, line feed or carriage return), one comma, or both. A minus sign or a second point never separates two numbers: `20-5` and `1.5.5` are refused, though SVG allows them. A command letter may stand right before or after a number: `M-5 0L20 30` is fine.
   - A number is read as far as it goes and then checked, so a number that breaks the rule is refused, never read as two. Repeated arguments after a command are allowed, as in SVG.

   Why: a browser keeps coordinates in single precision, about seven significant digits, so two finer numbers can be one number to it, while on the grid every two coordinates are at least 0.001 mm apart, more than a hundred of its steps anywhere on the face, so it keeps every one of them apart. (Checked 2026-11-16: headless Chrome read every value from -999.999 to 999.999 in order, none two alike, and every spelling and separator allowed here the same as the plain form.)
10. Every subpath starts with a move. A subpath that isn't closed with `Z` is treated as closed, as SVG does when filling.
11. After curves are flattened (to within 0.01 mm), every point lies inside the engrave window. A curve is flattened by cutting it into the number of equal steps of its parameter that rule 7 gives: its points are the curve's points at those steps, each moved back inside the box around the curve's control points where rounding carried it out, and then its end point exactly as written.

**Nothing to engrave**

A subpath's points are its move, the end of each line, H and V, and each curve's points from rule 11. Where a point is the same as the one before it, it is removed, and so is a last point that is the same as the first. The subpath is then dropped when it has fewer than 3 points, or when every one of its points lies within 1e-9 mm of the straight line through its first point and the point farthest from it (the first such point, if several are as far). A file where every subpath is dropped is refused: there is nothing to engrave. The station, the backend and the admin page make the same points and apply this same test, so they give the same answer.

## What it means

- **Engrave the filled area.** Each path is filled by its own fill rule. All paths are then merged into one area, so overlapping shapes can't burn twice or cancel each other.
- The laser marks one tone. There is no greyscale and no line weight: a thin line is a thin filled shape.
- A subpath dropped under "Nothing to engrave" is ignored, and so is a path left with none.
- The file says nothing about power, speed or passes. Those come from the station's own settings for the blank's color.

## What a design tool should enforce (the station does not check these)

Practical readability guidelines on anodized aluminium, where very thin or tiny marks can fade at oblique viewing angles:

| Thing | Limit |
|---|---|
| Capital-letter height | 2.0 mm or more |
| Thinnest engraved line | 0.3 mm or more |
| Thinnest unengraved gap inside artwork | 0.25 mm or more |
| Distance from the engrave window's edge | 1.5 mm or more |

## Known gap: features thinner than the laser's line (not built)

The station still engraves features far thinner than its own hatch lines, as long as they cover more than 1e-6 mm². Two ways a file that passes every rule above can show almost nothing in a browser preview and still burn:

- **Strips on the hatch lines.** Hatch lines lie at fixed places on the face (for example every 0.04 mm). A strip 0.001 mm wide laid on each line makes the station burn every line in full, a solid block, while the preview darkens only by the strips' own area: about 1 % for 0.001 mm strips.
- **Stacked needles.** About 1,500 overlapping thin triangles, each one grid step wide, make a solid area of 1.6 mm² that the station would hatch (59 lines). Software rasterizers show 5 % to 19 % of it at preview scale; GPU rasterizers show 93 %.

Proposed future hardening: before hatching, remove every part of the filled area narrower than 0.05 mm (erode by 0.025 mm and dilate back) and refuse the artwork if that removes more than 0.1 % of the hatch length it would burn, counted per shape and overall. That catches 0.001 to 0.02 mm strip files (100 % loss) while losing at most 0.024 % at sharp corners on normal artwork. Catching stacked needles additionally requires checking each ring's mean width (twice area over perimeter, under ~0.02 mm). Neither check is built yet.

## For exporters

- Write only the commands rule 8 allows, all absolute, with every curve's control points written out.
- Write every number as rule 9 asks: rounded to 3 decimals, without trailing zeros, exponents or plus signs, as `0` where it rounds to `-0`, and with a space between every two numbers. 0.001 mm is one micrometre, well below what the laser resolves. A coordinate that rounds beyond 999.999 either way cannot be written; such artwork is far outside the face anyway.
- Text becomes outlines (for example with opentype.js), so the station never needs a font.
- A stroke becomes the filled outline of the stroke.
- Bake every transform into the coordinates.
- Keep the editable design (text, fonts, positions) in a separate file. The profile file is only the result.
- Check the result the way the station will: parse it back, and compare it against a rendering of the original.
