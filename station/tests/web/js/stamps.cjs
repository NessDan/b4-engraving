// Prints LaserStamps as JSON.
"use strict";
const path = require("path");
const stamps = require(path.resolve(__dirname, "../../../src/laserstation/web/static/stamps.js"));
process.stdout.write(JSON.stringify(stamps));
