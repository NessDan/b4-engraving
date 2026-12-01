/* LaserFont: a small TrueType reader that turns text into outlines, for the editor.

   Only TrueType outlines (the glyf table) are read: tables head, maxp, hhea, hmtx, cmap
   (formats 4 and 12), loca and glyf, with simple and composite glyphs. The result is path
   data in millimetres, y down, so the engraving never depends on a font being installed.

   parse(arrayBuffer) -> font
   font.unitsPerEm, font.ascender, font.descender, font.has(char), font.advance(char)
   layout(font, text, sizeMm, {align, lineHeight, tracking, arc})
     -> {d, width, height, missing, baseline, bounds, stroke}
   glyphs(font, line, sizeMm, {tracking}) -> [{ch, x, advance, d}]
   strokeFont(lineJson) -> a font of single strokes (open polylines), same interface
   width and height are the block (advances, and ascender to descender plus the lines between);
   baseline is the first line's baseline from the top; bounds is the ink box [x0, y0, x1, y1]
   in the block's own millimetres, or null when nothing is drawn. */
(function (root) {
  "use strict";

  function fail(sentence) {
    throw new Error(sentence);
  }

  function parse(buffer) {
    const view = new DataView(buffer);
    if (view.byteLength < 12) fail("The font file is too short to be a font.");
    const tag = view.getUint32(0);
    if (tag === 0x4f54544f) fail("This font has CFF outlines; only TrueType outlines are read.");
    if (tag !== 0x00010000 && tag !== 0x74727565) fail("The file is not a TrueType font.");
    const tables = {};
    const count = view.getUint16(4);
    for (let i = 0; i < count; i++) {
      const at = 12 + i * 16;
      const name = String.fromCharCode(
        view.getUint8(at), view.getUint8(at + 1), view.getUint8(at + 2), view.getUint8(at + 3)
      );
      tables[name] = { offset: view.getUint32(at + 8), length: view.getUint32(at + 12) };
    }
    for (const name of ["head", "maxp", "hhea", "hmtx", "cmap", "loca", "glyf"]) {
      if (!tables[name]) fail("The font has no " + name + " table, so it cannot be read.");
    }
    const head = tables.head.offset;
    const unitsPerEm = view.getUint16(head + 18);
    const longLoca = view.getInt16(head + 50) === 1;
    const glyphCount = view.getUint16(tables.maxp.offset + 4);
    const hhea = tables.hhea.offset;
    const ascender = view.getInt16(hhea + 4);
    const descender = view.getInt16(hhea + 6);
    const lineGap = view.getInt16(hhea + 8);
    const metricCount = view.getUint16(hhea + 34);

    const loca = [];
    for (let i = 0; i <= glyphCount; i++) {
      loca.push(
        longLoca
          ? view.getUint32(tables.loca.offset + i * 4)
          : view.getUint16(tables.loca.offset + i * 2) * 2
      );
    }
    const lookup = readCmap(view, tables.cmap.offset);
    const cache = new Map();

    function glyphIndex(char) {
      const code = char.codePointAt(0);
      return lookup(code) || 0;
    }

    function advanceOf(index) {
      const i = Math.min(index, metricCount - 1);
      return view.getUint16(tables.hmtx.offset + i * 4);
    }

    function contoursOf(index, depth) {
      if (depth > 8) fail("The font's composite glyphs nest too deeply.");
      if (index >= glyphCount) return [];
      const start = tables.glyf.offset + loca[index];
      const end = tables.glyf.offset + loca[index + 1];
      if (end <= start) return [];
      const n = view.getInt16(start);
      if (n >= 0) return simpleGlyph(view, start, n);
      return compositeGlyph(view, start + 10, (i) => contoursOf(i, depth + 1));
    }

    function glyph(index) {
      if (!cache.has(index)) cache.set(index, contoursOf(index, 0));
      return cache.get(index);
    }

    return {
      unitsPerEm,
      ascender,
      descender,
      lineGap,
      has(char) {
        return glyphIndex(char) !== 0;
      },
      advance(char) {
        return advanceOf(glyphIndex(char));
      },
      contours(char) {
        return glyph(glyphIndex(char));
      },
    };
  }

  function readCmap(view, cmap) {
    const count = view.getUint16(cmap + 2);
    let best = null;
    let bestRank = -1;
    for (let i = 0; i < count; i++) {
      const platform = view.getUint16(cmap + 4 + i * 8);
      const encoding = view.getUint16(cmap + 6 + i * 8);
      const offset = cmap + view.getUint32(cmap + 8 + i * 8);
      const format = view.getUint16(offset);
      let rank = -1;
      if (format === 12 && (platform === 3 || platform === 0)) rank = 3;
      else if (format === 4 && platform === 3 && encoding === 1) rank = 2;
      else if (format === 4 && platform === 0) rank = 1;
      if (rank > bestRank) {
        bestRank = rank;
        best = { offset, format };
      }
    }
    if (!best) fail("The font has no Unicode character map it can be read by.");
    const at = best.offset;
    if (best.format === 12) {
      const groups = view.getUint32(at + 12);
      return function (code) {
        let lo = 0;
        let hi = groups - 1;
        while (lo <= hi) {
          const mid = (lo + hi) >> 1;
          const g = at + 16 + mid * 12;
          const first = view.getUint32(g);
          const last = view.getUint32(g + 4);
          if (code < first) hi = mid - 1;
          else if (code > last) lo = mid + 1;
          else return view.getUint32(g + 8) + (code - first);
        }
        return 0;
      };
    }
    const segments = view.getUint16(at + 6) / 2;
    const ends = at + 14;
    const starts = ends + segments * 2 + 2;
    const deltas = starts + segments * 2;
    const ranges = deltas + segments * 2;
    return function (code) {
      if (code > 0xffff) return 0;
      for (let i = 0; i < segments; i++) {
        if (code > view.getUint16(ends + i * 2)) continue;
        const first = view.getUint16(starts + i * 2);
        if (code < first) return 0;
        const delta = view.getInt16(deltas + i * 2);
        const range = view.getUint16(ranges + i * 2);
        if (range === 0) return (code + delta) & 0xffff;
        const where = ranges + i * 2 + range + (code - first) * 2;
        const found = view.getUint16(where);
        return found === 0 ? 0 : (found + delta) & 0xffff;
      }
      return 0;
    };
  }

  function simpleGlyph(view, start, contourCount) {
    let at = start + 10;
    const endPoints = [];
    for (let i = 0; i < contourCount; i++) endPoints.push(view.getUint16(at + i * 2));
    at += contourCount * 2;
    const pointCount = contourCount ? endPoints[contourCount - 1] + 1 : 0;
    at += 2 + view.getUint16(at); // instructions
    const flags = [];
    while (flags.length < pointCount) {
      const flag = view.getUint8(at++);
      flags.push(flag);
      if (flag & 8) {
        let repeat = view.getUint8(at++);
        while (repeat-- > 0) flags.push(flag);
      }
    }
    function coordinates(shortBit, sameBit) {
      const values = [];
      let value = 0;
      for (const flag of flags) {
        if (flag & shortBit) {
          const step = view.getUint8(at++);
          value += flag & sameBit ? step : -step;
        } else if (!(flag & sameBit)) {
          value += view.getInt16(at);
          at += 2;
        }
        values.push(value);
      }
      return values;
    }
    const xs = coordinates(2, 16);
    const ys = coordinates(4, 32);
    const contours = [];
    let first = 0;
    for (const last of endPoints) {
      const points = [];
      for (let i = first; i <= last; i++) points.push({ x: xs[i], y: ys[i], on: (flags[i] & 1) === 1 });
      if (points.length) contours.push(points);
      first = last + 1;
    }
    return contours;
  }

  function compositeGlyph(view, start, load) {
    const contours = [];
    let at = start;
    let more = true;
    while (more) {
      const flags = view.getUint16(at);
      const index = view.getUint16(at + 2);
      at += 4;
      let dx;
      let dy;
      if (flags & 1) {
        dx = flags & 2 ? view.getInt16(at) : 0;
        dy = flags & 2 ? view.getInt16(at + 2) : 0;
        at += 4;
      } else {
        dx = flags & 2 ? view.getInt8(at) : 0;
        dy = flags & 2 ? view.getInt8(at + 1) : 0;
        at += 2;
      }
      let a = 1;
      let b = 0;
      let c = 0;
      let d = 1;
      const f2dot14 = (p) => view.getInt16(p) / 16384;
      if (flags & 8) {
        a = d = f2dot14(at);
        at += 2;
      } else if (flags & 0x40) {
        a = f2dot14(at);
        d = f2dot14(at + 2);
        at += 4;
      } else if (flags & 0x80) {
        a = f2dot14(at);
        b = f2dot14(at + 2);
        c = f2dot14(at + 4);
        d = f2dot14(at + 6);
        at += 8;
      }
      for (const contour of load(index)) {
        contours.push(
          contour.map((p) => ({ x: a * p.x + c * p.y + dx, y: b * p.x + d * p.y + dy, on: p.on }))
        );
      }
      more = (flags & 0x20) !== 0;
    }
    return contours;
  }

  /* One contour as quadratic segments: [{x, y}, then [cx, cy, x, y] or [x, y] for lines]. */
  function segments(contour) {
    const n = contour.length;
    const first = contour.findIndex((p) => p.on);
    let start;
    let rest;
    if (first >= 0) {
      start = contour[first];
      rest = contour.slice(first + 1).concat(contour.slice(0, first));
    } else {
      start = { x: (contour[n - 1].x + contour[0].x) / 2, y: (contour[n - 1].y + contour[0].y) / 2 };
      rest = contour.slice();
    }
    const out = [];
    let control = null;
    for (const p of rest) {
      if (p.on) {
        out.push(control ? { q: [control.x, control.y, p.x, p.y] } : { l: [p.x, p.y] });
        control = null;
      } else {
        if (control) {
          out.push({ q: [control.x, control.y, (control.x + p.x) / 2, (control.y + p.y) / 2] });
        }
        control = p;
      }
    }
    if (control) out.push({ q: [control.x, control.y, start.x, start.y] });
    return { start, out };
  }

  function num(v) {
    let text = (Math.round(v * 1000) / 1000).toFixed(3);
    text = text.replace(/\.?0+$/, "");
    return text === "-0" ? "0" : text;
  }

  /* One character's outline in font units, y up: [{start, out, closed}], out as in segments().
     A stroke font gives open polylines; a TrueType font closed contours. */
  function outline(font, ch) {
    if (font.stroke) {
      return font.strokes(ch).map((line) => ({
        start: line[0],
        out: line.slice(1).map((p) => ({ l: [p.x, p.y] })),
        closed: false,
      }));
    }
    return font.contours(ch).map((contour) => Object.assign(segments(contour), { closed: true }));
  }

  /* The characters of one line the font draws; those it lacks are added to missing. */
  function usable(font, line, missing) {
    return Array.from(line).filter((ch) => {
      if (font.has(ch) || ch === " ") return true;
      if (!missing.includes(ch)) missing.push(ch);
      return false;
    });
  }

  /* One line, glyph by glyph: [{ch, x, advance, d}] in mm, where x is the pen position from the
     line's start and d is the glyph's path relative to the start of the baseline (y down). */
  function glyphs(font, line, sizeMm, options) {
    const tracking = (options && options.tracking) || 0;
    const scale = sizeMm / font.unitsPerEm;
    let pen = 0;
    return usable(font, line, []).map((ch) => {
      const parts = [];
      const X = (x) => pen + x * scale;
      const Y = (y) => -y * scale;
      for (const c of outline(font, ch)) {
        parts.push("M" + num(X(c.start.x)) + " " + num(Y(c.start.y)));
        for (const s of c.out) {
          if (s.l) parts.push("L" + num(X(s.l[0])) + " " + num(Y(s.l[1])));
          else parts.push("Q" + num(X(s.q[0])) + " " + num(Y(s.q[1])) + " " + num(X(s.q[2])) + " " + num(Y(s.q[3])));
        }
        if (c.closed) parts.push("Z");
      }
      const glyph = { ch, x: pen, advance: font.advance(ch) * scale, d: parts.join("") };
      pen += glyph.advance + tracking;
      return glyph;
    });
  }

  /* arc (degrees, 0 = straight): the lines bend on concentric circles, positive arching up like
     a rainbow, negative hanging like a smile. The innermost line's baseline gets the radius at
     which the widest line's width spans the arc; each glyph is turned upright along the tangent
     at its middle, so a glyph moves as a whole and its curves stay quadratic. */
  function layout(font, text, sizeMm, options) {
    const opts = options || {};
    const align = opts.align || "center";
    const lineHeight = opts.lineHeight === undefined ? 1.25 : opts.lineHeight;
    const tracking = opts.tracking || 0;
    const scale = sizeMm / font.unitsPerEm;
    const lines = String(text).split("\n");
    const missing = [];
    const measured = lines.map((line) => {
      const chars = usable(font, line, missing);
      let width = 0;
      chars.forEach((ch, i) => {
        width += font.advance(ch) * scale + (i ? tracking : 0);
      });
      return { chars, width };
    });
    const width = Math.max(0, ...measured.map((m) => m.width));
    const baseline = font.ascender * scale;
    const step = lineHeight * sizeMm;
    const height = (font.ascender - font.descender) * scale + step * (lines.length - 1);
    const theta = ((Number(opts.arc) || 0) * Math.PI) / 180;
    const bend = theta !== 0 && width > 0;
    const sign = theta > 0 ? 1 : -1;
    const inner = baseline + (theta > 0 ? lines.length - 1 : 0) * step;
    const r0 = bend ? width / Math.abs(theta) : 0;
    const centre = { x: width / 2, y: inner + sign * r0 };
    const parts = [];
    const box = [Infinity, Infinity, -Infinity, -Infinity];
    function grow(x, y) {
      if (x < box[0]) box[0] = x;
      if (y < box[1]) box[1] = y;
      if (x > box[2]) box[2] = x;
      if (y > box[3]) box[3] = y;
    }
    measured.forEach((line, row) => {
      let pen = align === "left" ? 0 : align === "right" ? width - line.width : (width - line.width) / 2;
      const base = baseline + row * step;
      const radius = r0 + sign * (inner - base);
      line.chars.forEach((ch) => {
        const advance = font.advance(ch) * scale;
        let at;
        if (!bend) {
          at = (x, y) => [pen + x * scale, base - y * scale];
        } else {
          const phi = (pen + advance / 2 - width / 2) / radius;
          const px = centre.x + radius * Math.sin(phi);
          const py = centre.y - sign * radius * Math.cos(phi);
          const c = Math.cos(sign * phi);
          const s = Math.sin(sign * phi);
          at = (x, y) => {
            const gx = x * scale - advance / 2;
            const gy = -y * scale;
            return [px + gx * c - gy * s, py + gx * s + gy * c];
          };
        }
        for (const contour of outline(font, ch)) {
          let [fx, fy] = at(contour.start.x, contour.start.y);
          parts.push("M" + num(fx) + " " + num(fy));
          grow(fx, fy);
          for (const s of contour.out) {
            if (s.l) {
              const [x, y] = at(s.l[0], s.l[1]);
              parts.push("L" + num(x) + " " + num(y));
              grow(x, y);
              fx = x;
              fy = y;
            } else {
              const [cx, cy] = at(s.q[0], s.q[1]);
              const [x, y] = at(s.q[2], s.q[3]);
              parts.push("Q" + num(cx) + " " + num(cy) + " " + num(x) + " " + num(y));
              growQuad(grow, fx, fy, cx, cy, x, y);
              fx = x;
              fy = y;
            }
          }
          if (contour.closed) parts.push("Z");
        }
        pen += advance + tracking;
      });
    });
    return {
      d: parts.join(""),
      width,
      height,
      missing,
      baseline,
      bounds: box[0] === Infinity ? null : box,
      stroke: Boolean(font.stroke),
    };
  }

  /* A single-stroke font from line.json (the station's own stroke font, geometry/strokefont.py):
     {cap, spacing, glyphs: {char: [width, [[[x, y], ...], ...]]}} in glyph units, y up from the
     baseline, capitals cap units tall. Its em is set so that a capital is as tall, at the same
     size, as Plex Mono's; a cell advances by its ink plus the station's own gap. Only a to z are
     drawn as their capitals, as the station does. */
  const STROKE_EM = 1000;
  const STROKE_CAP = 0.698; // Plex Mono's capital height, in ems

  function strokeFont(data) {
    const units = (STROKE_CAP * STROKE_EM) / data.cap;
    const gap = data.spacing * data.cap;
    const table = new Map();
    for (const ch of Object.keys(data.glyphs)) {
      const [w, lines] = data.glyphs[ch];
      table.set(ch, {
        advance: (w + gap) * units,
        lines: lines.map((line) => line.map((p) => ({ x: p[0] * units, y: p[1] * units }))),
      });
    }
    const get = (ch) => table.get(ch.length === 1 && ch >= "a" && ch <= "z" ? ch.toUpperCase() : ch);
    return {
      stroke: true,
      unitsPerEm: STROKE_EM,
      ascender: 1025,
      descender: -275,
      characters: Array.from(table.keys()).sort(),
      has: (ch) => Boolean(get(ch)),
      advance: (ch) => (get(ch) ? get(ch).advance : 0),
      strokes: (ch) => (get(ch) ? get(ch).lines : []),
      contours: () => [],
    };
  }

  /* The curve's own extremes, not its control point's: the ink box is exact. */
  function growQuad(grow, x0, y0, cx, cy, x1, y1) {
    grow(x1, y1);
    for (const axis of [0, 1]) {
      const a = axis ? y0 : x0;
      const b = axis ? cy : cx;
      const c = axis ? y1 : x1;
      const den = a - 2 * b + c;
      if (den === 0) continue;
      const t = (a - b) / den;
      if (t > 0 && t < 1) {
        const u = 1 - t;
        grow(u * u * x0 + 2 * u * t * cx + t * t * x1, u * u * y0 + 2 * u * t * cy + t * t * y1);
      }
    }
  }

  const LaserFont = { parse, layout, glyphs, strokeFont, num };
  root.LaserFont = LaserFont;
  if (typeof module === "object" && module.exports) module.exports = LaserFont;
})(typeof window !== "undefined" ? window : globalThis);
