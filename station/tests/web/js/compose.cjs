// Prints, as JSON, LaserEditor.compose for the fixed design in argv[2] (a JSON file), with the
// bundled fonts, and LaserEditor.colours for it. Imports in the design carry "text" (the file
// as uploaded) and get their "svg" from LaserEditor.prepareImport, as the editor does.
"use strict";
const fs = require("fs");
const path = require("path");
const STATIC = path.resolve(__dirname, "../../../src/laserstation/web/static");
const LaserEditor = require(path.join(STATIC, "editor.js"));

const fonts = require("./fonts.cjs").loadAll();
const design = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
for (const o of design.objects) {
  if (o.type === "import") {
    o.svg = LaserEditor.prepareImport(o.text, o.natural_mm[0], o.natural_mm[1]);
    delete o.text;
    delete o.natural_mm;
  }
}
const face = { width_mm: 80, height_mm: 61, window_mm: [2, 9, 78, 52] };
process.stdout.write(
  JSON.stringify({
    svg: LaserEditor.compose(design, face, fonts),
    colours: LaserEditor.colours(design),
    outside: design.objects.map((o) => LaserEditor.isOutside(o, face, fonts)),
    boxes: design.objects.map((o) => LaserEditor.box(o, fonts)),
  })
);
