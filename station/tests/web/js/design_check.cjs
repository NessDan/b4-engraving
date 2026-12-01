// Prints, as JSON, what LaserEditor.validate makes of each design in argv[2] (a JSON file holding
// a list) and what LaserEditor.asciiLabel makes of each text in argv[3] (a JSON file, a list).
"use strict";
const fs = require("fs");
const path = require("path");
const LaserEditor = require(path.resolve(__dirname, "../../../src/laserstation/web/static/editor.js"));

const designs = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const labels = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
process.stdout.write(
  JSON.stringify({
    designs: designs.map((d) => LaserEditor.validate(d, {})),
    labels: labels.map((t) => LaserEditor.asciiLabel(t)),
    max_objects: LaserEditor.MAX_OBJECTS,
  })
);
