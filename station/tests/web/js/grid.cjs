// Prints, as JSON, LaserEditor.snapGrid for each case in argv[2] (a JSON file): a box being
// dragged, where its centre is, and the snap lines (LaserEditor.snapCandidates) of the face.
"use strict";
const fs = require("fs");
const path = require("path");
const LaserEditor = require(path.resolve(__dirname, "../../../src/laserstation/web/static/editor.js"));

const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const candidates = LaserEditor.snapCandidates([], null, input.face, {});
process.stdout.write(
  JSON.stringify({
    step: LaserEditor.GRID_MM,
    moves: input.moves.map(({ x, y, w, h }) => {
      const r = LaserEditor.snap([x - w / 2, y - h / 2, x + w / 2, y + h / 2], candidates, 1);
      return LaserEditor.snapGrid(x, y, r);
    }),
  })
);
