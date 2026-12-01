// Prints, as JSON, LaserEditor.snapCandidates for the design in argv[2] (a JSON file, with the
// face and the moving object's id) and LaserEditor.snap for each of its boxes.
"use strict";
const fs = require("fs");
const path = require("path");
const LaserEditor = require(path.resolve(__dirname, "../../../src/laserstation/web/static/editor.js"));

const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const candidates = LaserEditor.snapCandidates(input.objects, input.moving, input.face, {});
process.stdout.write(
  JSON.stringify({
    candidates,
    snaps: input.boxes.map((b) => LaserEditor.snap(b, candidates, 1)),
  })
);
