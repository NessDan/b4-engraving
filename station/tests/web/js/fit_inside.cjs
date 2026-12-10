// Prints, as JSON, LaserEditor.fitInsideFace and LaserEditor.fitObjectsToFace with before/after
// LaserEditor.isOutside for each object in argv[2] (a JSON file with "face" and "objects").
"use strict";
const fs = require("fs");
const path = require("path");
const STATIC = path.resolve(__dirname, "../../../src/laserstation/web/static");
const LaserEditor = require(path.join(STATIC, "editor.js"));

const fonts = require("./fonts.cjs").loadAll();
const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const face = input.face;
const fitted = LaserEditor.fitObjectsToFace(input.objects, face, fonts);
process.stdout.write(
  JSON.stringify({
    items: input.objects.map((o) => {
      const before = LaserEditor.isOutside(o, face, fonts);
      const moved = LaserEditor.fitInsideFace(o, face, fonts);
      const after = LaserEditor.isOutside(moved, face, fonts);
      return { before, after, moved };
    }),
    fitted: {
      moved: fitted.moved,
      objects: fitted.objects,
      outside: fitted.objects.map((o) => LaserEditor.isOutside(o, face, fonts)),
    },
  })
);
