// Prints, as JSON, LaserEditor.fitInsideFace and before/after LaserEditor.isOutside
// for each object in argv[2] (a JSON file with "face" and "objects"), using the bundled fonts.
"use strict";
const fs = require("fs");
const path = require("path");
const STATIC = path.resolve(__dirname, "../../../src/laserstation/web/static");
const LaserEditor = require(path.join(STATIC, "editor.js"));

const fonts = require("./fonts.cjs").loadAll();
const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const face = input.face;
process.stdout.write(
  JSON.stringify(
    input.objects.map((o) => {
      const before = LaserEditor.isOutside(o, face, fonts);
      const moved = LaserEditor.fitInsideFace(o, face, fonts);
      const after = LaserEditor.isOutside(moved, face, fonts);
      return { before, after, moved };
    })
  )
);
