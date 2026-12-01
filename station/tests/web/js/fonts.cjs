// Every face in static/fonts/fonts.json, parsed by LaserFont, keyed as the editor keys them:
// "<id>" for a family's regular file and "<id>-bold" for its bold file, and "line" for the
// station's single-stroke letters. Shared by the scripts that compose designs.
"use strict";
const fs = require("fs");
const path = require("path");
const STATIC = path.resolve(__dirname, "../../../src/laserstation/web/static");
const LaserFont = require(path.join(STATIC, "font.js"));

function parse(file) {
  const data = fs.readFileSync(path.join(STATIC, "fonts", file));
  return LaserFont.parse(data.buffer.slice(data.byteOffset, data.byteOffset + data.length));
}

function manifest() {
  return JSON.parse(fs.readFileSync(path.join(STATIC, "fonts", "fonts.json"), "utf8"));
}

function loadAll() {
  const fonts = {};
  for (const entry of manifest()) {
    fonts[entry.id] = parse(entry.file);
    if (entry.bold) fonts[`${entry.id}-bold`] = parse(entry.bold);
  }
  const lineFile = path.join(STATIC, "fonts", "line.json");
  if (fs.existsSync(lineFile)) fonts.line = LaserFont.strokeFont(JSON.parse(fs.readFileSync(lineFile, "utf8")));
  return fonts;
}

module.exports = { STATIC, LaserFont, manifest, parse, loadAll };
