// Prints LaserPattern.fill(JSON of argv[2]) as JSON.
"use strict";
const path = require("path");
const pattern = require(path.resolve(__dirname, "../../../src/laserstation/web/static/pattern.js"));
process.stdout.write(JSON.stringify(pattern.fill(JSON.parse(process.argv[2]))));
