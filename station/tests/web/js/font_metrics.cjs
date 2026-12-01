// Prints, as JSON, LaserFont's advance and ink box (font units, y down from the baseline)
// for each character of argv[3] in the font file argv[2], and what the font lacks.
"use strict";
const fs = require("fs");
const path = require("path");
const LaserFont = require(path.resolve(__dirname, "../../../src/laserstation/web/static/font.js"));

const data = fs.readFileSync(process.argv[2]);
const font = LaserFont.parse(data.buffer.slice(data.byteOffset, data.byteOffset + data.length));
const chars = Array.from(process.argv[3]);
const glyphs = {};
for (const ch of chars) {
  const block = LaserFont.layout(font, ch, font.unitsPerEm, { align: "left" });
  const b = block.bounds;
  glyphs[ch] = {
    advance: font.advance(ch),
    width: block.width,
    box: b && [b[0], b[1] - block.baseline, b[2], b[3] - block.baseline],
  };
}
const lacking = [];
for (let code = 0x20; code <= 0xff; code++) {
  if (code >= 0x7f && code < 0xa0) continue;
  const ch = String.fromCodePoint(code);
  if (ch !== " " && !font.has(ch)) lacking.push(ch);
}
const extra = Array.from("€–—‘’“”•…™←→↑↓✓★♥").filter((ch) => font.has(ch));
process.stdout.write(
  JSON.stringify({
    unitsPerEm: font.unitsPerEm,
    ascender: font.ascender,
    descender: font.descender,
    glyphs,
    lacking,
    extra,
  })
);
