// Prints, as JSON, every starter of LaserStarters built for the face in argv[2] (JSON): its id,
// its objects, the index of its main text, LaserEditor.compose of it with the bundled fonts, and
// for each object whether LaserEditor.isOutside finds it outside the engrave window.
"use strict";
const fs = require("fs");
const path = require("path");
const STATIC = path.resolve(__dirname, "../../../src/laserstation/web/static");
const LaserEditor = require(path.join(STATIC, "editor.js"));
const LaserStarters = require(path.join(STATIC, "starters.js"));

const fonts = require("./fonts.cjs").loadAll();
const face = JSON.parse(process.argv[2]);
process.stdout.write(
  JSON.stringify(
    LaserStarters.map((starter) => {
      const built = starter.build(face);
      const design = { objects: built.objects.map((o, i) => Object.assign({ id: `s${i}` }, o)) };
      return {
        id: starter.id,
        name: starter.name,
        main: built.main,
        objects: design.objects,
        svg: LaserEditor.compose(design, face, fonts),
        outside: design.objects.map((o) => LaserEditor.isOutside(o, face, fonts)),
      };
    })
  )
);
