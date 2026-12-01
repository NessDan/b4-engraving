// Prints static/fonts/samples.json: each family's name drawn in its own regular face, and
// "Single line" in the station's stroke letters, for the Text sheet's font picker. The page
// shows these small paths instead of loading every font. Regenerate after changing the fonts:
//   node tests/web/js/samples.cjs > src/laserstation/web/static/fonts/samples.json
// (from station/); test_web_js.py fails when the file is stale.
"use strict";
const { LaserFont, manifest, parse, loadAll } = require("./fonts.cjs");

const SIZE = 20; // the em, in the sample's own units

function sample(font, words) {
  const lay = LaserFont.layout(font, words, SIZE, { align: "left" });
  const b = lay.bounds;
  const round = (v) => Math.round(v * 10) / 10;
  const d = lay.d.replace(/-?\d+(\.\d+)?/g, (v) => String(round(Number(v))));
  const out = { d, box: [round(b[0]), round(b[1]), round(b[2] - b[0]), round(b[3] - b[1])] };
  if (lay.stroke) out.stroke = true;
  return out;
}

const samples = {};
for (const entry of manifest()) samples[entry.id] = sample(parse(entry.file), entry.name);
samples.line = sample(loadAll().line, "Single line");
process.stdout.write(JSON.stringify(samples, null, 0).replace(/\},"/g, '},\n"') + "\n");
