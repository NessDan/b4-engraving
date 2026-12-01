// Prints, as JSON, LaserEditor.selectionFrame for each [w, h, px] in argv[2] (a JSON file with
// "frames"), LaserEditor.turnStep for each [rot, by] in its "turns", LaserEditor.handleHit for
// each [sx, sy, px] in its "hits" and LaserEditor.knobTurn for each [rot, from, to] in "knobs".
"use strict";
const fs = require("fs");
const path = require("path");
const LaserEditor = require(path.resolve(__dirname, "../../../src/laserstation/web/static/editor.js"));

const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
process.stdout.write(
  JSON.stringify({
    frames: input.frames.map(([w, h, px]) => LaserEditor.selectionFrame(w, h, px)),
    turns: input.turns.map(([rot, by]) => LaserEditor.turnStep(rot, by)),
    hits: (input.hits || []).map(([sx, sy, px]) => LaserEditor.handleHit([sx, sy], px)),
    knobs: (input.knobs || []).map(([rot, from, to]) => LaserEditor.knobTurn(rot, from, to)),
  })
);
