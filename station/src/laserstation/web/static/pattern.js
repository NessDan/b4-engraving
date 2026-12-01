/* LaserPattern: where the tiles of a stamp pattern go. Pure, no DOM; runs in Node for tests.

   fill({window, size, spacing, stamps}) -> [{stamp, x, y}]
     window   [x0, y0, x1, y1], the engrave window in face millimetres
     size     the side of one stamp's square, in mm
     spacing  the gap between neighbouring squares, in mm
     stamps   1 to 5 stamp ids (more are cut to 5), used in turn

   The squares sit in a staggered grid: rows a step apart (step = size + spacing), every second
   row shifted by half a step. No two squares overlap or come closer than the spacing. Every
   whole square stays inside the window, and the grid is centred in it. At most MAX tiles. */
(function (root) {
  "use strict";

  const MAX = 150;
  const MAX_STAMPS = 5;

  function fill(options) {
    const win = options.window;
    const size = Number(options.size);
    const gap = Math.max(0, Number(options.spacing) || 0);
    const stamps = (options.stamps || []).slice(0, MAX_STAMPS);
    if (!stamps.length || !(size > 0)) return [];
    const step = size + gap;
    const rowStep = step; // rows a whole step apart, so no two squares overlap
    const left = win[0] + size / 2;
    const right = win[2] - size / 2;
    const top = win[1] + size / 2;
    const bottom = win[3] - size / 2;
    if (right < left || bottom < top) return [];
    const rows = Math.floor((bottom - top) / rowStep + 1e-9) + 1;
    // a row holds `cols` squares, a shifted row as many as fit after half a step
    const span = right - left;
    const cols = Math.floor(span / step + 1e-9) + 1;
    const shifted = rows > 1 ? Math.floor((span - step / 2) / step + 1e-9) + 1 : 0;
    const usedW = shifted > 0 && (shifted - 1) * step + step / 2 > (cols - 1) * step
      ? (shifted - 1) * step + step / 2
      : (cols - 1) * step;
    const x0 = left + (span - usedW) / 2;
    const y0 = top + (bottom - top - (rows - 1) * rowStep) / 2;
    const tiles = [];
    for (let r = 0; r < rows; r++) {
      const odd = r % 2 === 1;
      const count = odd ? shifted : cols;
      for (let c = 0; c < count; c++) {
        if (tiles.length >= MAX) return tiles;
        const x = x0 + c * step + (odd ? step / 2 : 0);
        const y = y0 + r * rowStep;
        // the stamps go in turn along a row and move on by one each row, so a stamp's
        // neighbours above and below are not the same stamp
        const stamp = stamps[(c + r) % stamps.length];
        tiles.push({ stamp, x, y });
      }
    }
    return tiles;
  }

  const LaserPattern = { fill, MAX, MAX_STAMPS };
  root.LaserPattern = LaserPattern;
  if (typeof module === "object" && module.exports) module.exports = LaserPattern;
})(typeof window !== "undefined" ? window : globalThis);
