// Prints, as JSON, LaserEditor.alignTo for each object in argv[2] (a JSON file with the face and
// the objects) and each of the six places, and the box of each object once moved there.
"use strict";
const fs = require("fs");
const path = require("path");
const LaserEditor = require(path.resolve(__dirname, "../../../src/laserstation/web/static/editor.js"));

const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const places = ["left", "centre", "right", "top", "middle", "bottom"];
process.stdout.write(
  JSON.stringify(
    input.objects.map((o) => {
      const out = {};
      for (const where of places) {
        const at = LaserEditor.alignTo(o, input.face, {}, where);
        out[where] = at;
      }
      return out;
    })
  )
);
