// Prints, as JSON, LaserEditor.coverage and LaserEditor.roughSeconds for each case in argv[2]
// (a JSON file): a mask of {width, height, mm, rects: [[x0, y0, x1, y1], ...]} in pixels, filled
// as RGBA with the alpha set inside the rectangles, an angle, passes and limits.
"use strict";
const fs = require("fs");
const path = require("path");
const LaserEditor = require(path.resolve(__dirname, "../../../src/laserstation/web/static/editor.js"));

const cases = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
process.stdout.write(
  JSON.stringify(
    cases.map((c) => {
      const m = c.mask;
      const data = new Uint8ClampedArray(m.width * m.height * 4);
      for (const [x0, y0, x1, y1] of m.rects) {
        for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) data[(y * m.width + x) * 4 + 3] = 255;
      }
      const mask = { data, width: m.width, height: m.height, mm: m.mm, stride: 4 };
      return {
        coverage: LaserEditor.coverage(mask, c.angle || 0),
        seconds: LaserEditor.roughSeconds(mask, c.passes, c.limits),
      };
    })
  )
);
