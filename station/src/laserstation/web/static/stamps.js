/* LaserStamps: bold, simple marks for the editor, in three groups (Basics, Nature, Objects),
   each drawn inside a 24 x 24 box with at least one unit of margin, and thick enough to read
   when engraved 8 mm tall.

   [{id, name, d, evenodd}]: d is absolute path data (M L C Z only), so every point and control
   point lies inside the box and the curve with it. evenodd marks stamps with holes cut by
   even-odd filling; the others hold their holes by drawing them the other way round. */
(function (root) {
  "use strict";

  const K = 0.5523; // a quarter circle as one cubic

  function n(v) {
    const text = (Math.round(v * 1000) / 1000).toFixed(3).replace(/\.?0+$/, "");
    return text === "-0" ? "0" : text;
  }

  function poly(points) {
    return "M" + points.map((p) => n(p[0]) + " " + n(p[1])).join("L") + "Z";
  }

  /* An ellipse as four cubics, clockwise on screen, or the other way when reverse. */
  function ellipse(cx, cy, rx, ry, reverse) {
    const kx = rx * K;
    const ky = ry * K;
    const p = (x, y) => n(x) + " " + n(y);
    if (!reverse) {
      return (
        "M" + p(cx + rx, cy) +
        "C" + p(cx + rx, cy + ky) + " " + p(cx + kx, cy + ry) + " " + p(cx, cy + ry) +
        "C" + p(cx - kx, cy + ry) + " " + p(cx - rx, cy + ky) + " " + p(cx - rx, cy) +
        "C" + p(cx - rx, cy - ky) + " " + p(cx - kx, cy - ry) + " " + p(cx, cy - ry) +
        "C" + p(cx + kx, cy - ry) + " " + p(cx + rx, cy - ky) + " " + p(cx + rx, cy) + "Z"
      );
    }
    return (
      "M" + p(cx + rx, cy) +
      "C" + p(cx + rx, cy - ky) + " " + p(cx + kx, cy - ry) + " " + p(cx, cy - ry) +
      "C" + p(cx - kx, cy - ry) + " " + p(cx - rx, cy - ky) + " " + p(cx - rx, cy) +
      "C" + p(cx - rx, cy + ky) + " " + p(cx - kx, cy + ry) + " " + p(cx, cy + ry) +
      "C" + p(cx + kx, cy + ry) + " " + p(cx + rx, cy + ky) + " " + p(cx + rx, cy) + "Z"
    );
  }

  function circle(cx, cy, r, reverse) {
    return ellipse(cx, cy, r, r, reverse);
  }

  /* A rounded rectangle, clockwise on screen, or the other way when reverse. */
  function roundRect(x0, y0, x1, y1, r, reverse) {
    const k = r * (1 - K);
    const p = (x, y) => n(x) + " " + n(y);
    const cw =
      "M" + p(x0 + r, y0) + "L" + p(x1 - r, y0) +
      "C" + p(x1 - k, y0) + " " + p(x1, y0 + k) + " " + p(x1, y0 + r) +
      "L" + p(x1, y1 - r) +
      "C" + p(x1, y1 - k) + " " + p(x1 - k, y1) + " " + p(x1 - r, y1) +
      "L" + p(x0 + r, y1) +
      "C" + p(x0 + k, y1) + " " + p(x0, y1 - k) + " " + p(x0, y1 - r) +
      "L" + p(x0, y0 + r) +
      "C" + p(x0, y0 + k) + " " + p(x0 + k, y0) + " " + p(x0 + r, y0) + "Z";
    if (!reverse) return cw;
    return (
      "M" + p(x0 + r, y0) +
      "C" + p(x0 + k, y0) + " " + p(x0, y0 + k) + " " + p(x0, y0 + r) +
      "L" + p(x0, y1 - r) +
      "C" + p(x0, y1 - k) + " " + p(x0 + k, y1) + " " + p(x0 + r, y1) +
      "L" + p(x1 - r, y1) +
      "C" + p(x1 - k, y1) + " " + p(x1, y1 - k) + " " + p(x1, y1 - r) +
      "L" + p(x1, y0 + r) +
      "C" + p(x1, y0 + k) + " " + p(x1 - k, y0) + " " + p(x1 - r, y0) + "Z"
    );
  }

  function rect(x0, y0, x1, y1) {
    return poly([[x0, y0], [x1, y0], [x1, y1], [x0, y1]]);
  }

  function star() {
    const points = [];
    for (let i = 0; i < 10; i++) {
      const a = ((-90 + i * 36) * Math.PI) / 180;
      const r = i % 2 ? 4.2 : 10.5;
      points.push([12 + r * Math.cos(a), 12.6 + r * Math.sin(a)]);
    }
    return poly(points);
  }

  function sun() {
    let d = circle(12, 12, 4.6);
    for (let i = 0; i < 8; i++) {
      const a = (i * 45 * Math.PI) / 180;
      const c = Math.cos(a);
      const s = Math.sin(a);
      const w = 1.25;
      const at = (r, side) => [12 + r * c - side * w * s, 12 + r * s + side * w * c];
      d += poly([at(6.6, -1), at(10.4, -1), at(10.4, 1), at(6.6, 1)]);
    }
    return d;
  }

  // ------------------------------------------------------------- helpers for the other marks

  function area(points) {
    let a = 0;
    for (let i = 0; i < points.length; i++) {
      const p = points[i];
      const q = points[(i + 1) % points.length];
      a += p[0] * q[1] - q[0] * p[1];
    }
    return a;
  }

  /* A polygon clockwise on screen (filled under nonzero), or the other way (a hole) when hole. */
  function shape(points, hole) {
    const cw = area(points) > 0;
    return poly(cw !== Boolean(hole) ? points : points.slice().reverse());
  }

  /* A straight stroke from a to b, w wide, with square ends reaching w / 2 past each point, so
     strokes that meet at a point join without a notch. Clockwise: strokes overlap as a union. */
  function stroke(a, b, w) {
    const dx = b[0] - a[0];
    const dy = b[1] - a[1];
    const len = Math.hypot(dx, dy);
    const ux = (dx / len) * (w / 2);
    const uy = (dy / len) * (w / 2);
    const p = [a[0] - ux, a[1] - uy];
    const q = [b[0] + ux, b[1] + uy];
    return shape([[p[0] - uy, p[1] + ux], [q[0] - uy, q[1] + ux], [q[0] + uy, q[1] - ux], [p[0] + uy, p[1] - ux]]);
  }

  function strokes(points, w, at) {
    let d = "";
    for (let i = 0; i + 1 < points.length; i++) {
      const a = [at[0] + points[i][0], at[1] + points[i][1]];
      const b = [at[0] + points[i + 1][0], at[1] + points[i + 1][1]];
      d += stroke(a, b, w);
    }
    return d;
  }

  /* A wavy band from x0 to x1: its centre line at y, swinging amp up and down twice, w thick. */
  function wave(y, amp, w, x0, x1) {
    const top = [];
    const bottom = [];
    for (let i = 0; i <= 24; i++) {
      const x = x0 + ((x1 - x0) * i) / 24;
      const c = y - amp * Math.sin((i / 24) * 4 * Math.PI);
      top.push([x, c - w / 2]);
      bottom.push([x, c + w / 2]);
    }
    return shape(top.concat(bottom.reverse()));
  }

  /* Six arms through the centre, each with a small V near its end. */
  function snowflake() {
    let d = "";
    for (let i = 0; i < 6; i++) {
      const a = ((-90 + i * 60) * Math.PI) / 180;
      const end = [12 + 9.4 * Math.cos(a), 12 + 9.4 * Math.sin(a)];
      d += stroke([12, 12], end, 2.2);
      const fork = [12 + 5.4 * Math.cos(a), 12 + 5.4 * Math.sin(a)];
      for (const side of [-1, 1]) {
        const b = a + (side * 50 * Math.PI) / 180;
        d += stroke(fork, [fork[0] + 3.4 * Math.cos(b), fork[1] + 3.4 * Math.sin(b)], 1.9);
      }
    }
    return d;
  }

  function ring(cx, cy, r0, r1, from, to, steps) {
    const outer = [];
    const inner = [];
    for (let i = 0; i <= steps; i++) {
      const a = ((from + ((to - from) * i) / steps) * Math.PI) / 180;
      outer.push([cx + r1 * Math.cos(a), cy + r1 * Math.sin(a)]);
      inner.push([cx + r0 * Math.cos(a), cy + r0 * Math.sin(a)]);
    }
    return shape(outer.concat(inner.reverse()));
  }

  function smallStar(cx, cy, r0, r1) {
    const points = [];
    for (let i = 0; i < 10; i++) {
      const a = ((-90 + i * 36) * Math.PI) / 180;
      const r = i % 2 ? r0 : r1;
      points.push([cx + r * Math.cos(a), cy + r * Math.sin(a)]);
    }
    return shape(points);
  }

  function petals() {
    let d = circle(12, 12, 1.9);
    for (let i = 0; i < 5; i++) {
      const a = ((-90 + i * 72) * Math.PI) / 180;
      d += circle(12 + 6.6 * Math.cos(a), 12 + 6.6 * Math.sin(a), 3.8);
    }
    return d;
  }

  const BASICS = [
    { id: "star", name: "Star", d: star(), evenodd: false },
    {
      id: "heart",
      name: "Heart",
      d:
        "M12 21.3C5.5 16.5 2 13 2 8.6C2 5.5 4.4 3.2 7.3 3.2C9.2 3.2 11 4.3 12 6" +
        "C13 4.3 14.8 3.2 16.7 3.2C19.6 3.2 22 5.5 22 8.6C22 13 18.5 16.5 12 21.3Z",
      evenodd: false,
    },
    { id: "diamond", name: "Diamond", d: poly([[12, 2], [20, 12], [12, 22], [4, 12]]), evenodd: false },
    {
      id: "spade",
      name: "Spade",
      d:
        "M12 2C9 6.5 3.5 9.5 3.5 14C3.5 17 5.8 18.8 8.2 18.8C9.6 18.8 10.6 18.2 11.2 17.3" +
        "C11 19 10.2 20.6 8.8 22L15.2 22C13.8 20.6 13 19 12.8 17.3" +
        "C13.4 18.2 14.4 18.8 15.8 18.8C18.2 18.8 20.5 17 20.5 14C20.5 9.5 15 6.5 12 2Z",
      evenodd: false,
    },
    {
      id: "club",
      name: "Club",
      d:
        circle(12, 6.8, 4.4) +
        circle(6.6, 13.2, 4.4) +
        circle(17.4, 13.2, 4.4) +
        circle(12, 12, 2.6) +
        "M11 13C11 17 10 19.5 8 22L16 22C14 19.5 13 17 13 13Z",
      evenodd: false,
    },
    {
      id: "crown",
      name: "Crown",
      d:
        poly([[2.5, 7.5], [7.5, 12], [12, 3.5], [16.5, 12], [21.5, 7.5], [19.5, 17.5], [4.5, 17.5]]) +
        rect(4.5, 19, 19.5, 21.5),
      evenodd: false,
    },
    {
      id: "bolt",
      name: "Bolt",
      d: poly([[14, 2], [4.5, 14], [11, 14], [9, 22], [19.5, 9.8], [13, 9.8], [16, 2]]),
      evenodd: false,
    },
    {
      id: "arrow",
      name: "Arrow",
      d: poly([[2.5, 9.3], [12.5, 9.3], [12.5, 4], [21.5, 12], [12.5, 20], [12.5, 14.7], [2.5, 14.7]]),
      evenodd: false,
    },
    {
      id: "check",
      name: "Check",
      d: poly([[2.5, 12.5], [5.8, 9.2], [9.8, 13.2], [18.2, 4.8], [21.5, 8.1], [9.8, 19.8]]),
      evenodd: false,
    },
    {
      id: "crosshair",
      name: "Target",
      d:
        circle(12, 12, 9) +
        circle(12, 12, 6.8, true) +
        rect(10.9, 1.5, 13.1, 9) +
        rect(10.9, 15, 13.1, 22.5) +
        rect(1.5, 10.9, 9, 13.1) +
        rect(15, 10.9, 22.5, 13.1) +
        circle(12, 12, 1.5),
      evenodd: false,
    },
    {
      id: "smiley",
      name: "Smiley",
      d:
        circle(12, 12, 10) +
        ellipse(8.6, 9.2, 1.6, 2.1) +
        ellipse(15.4, 9.2, 1.6, 2.1) +
        "M6.6 13.4C7.8 18.2 16.2 18.2 17.4 13.4C14.6 15.1 9.4 15.1 6.6 13.4Z",
      evenodd: true,
    },
    {
      id: "note",
      name: "Music note",
      d:
        ellipse(7, 18.5, 3.3, 2.6) +
        ellipse(17, 16.5, 3.3, 2.6) +
        rect(8.8, 6.2, 10.3, 18.5) +
        rect(18.8, 3.4, 20.3, 16.5) +
        poly([[8.8, 6.2], [20.3, 3.2], [20.3, 6.4], [8.8, 9.4]]),
      evenodd: false,
    },
  ];

  const NATURE = [
    { id: "sun", name: "Sun", d: sun(), evenodd: false },
    {
      id: "moon",
      name: "Moon",
      d:
        "M14 2.5C8 2.5 3 7 3 12.5C3 18 7.5 21.5 13 21.5C16.5 21.5 19.5 19.8 21 17" +
        "C14.5 18.2 9 14.5 9 9C9 6.2 11 3.8 14 2.5Z",
      evenodd: false,
    },
    {
      id: "flame",
      name: "Flame",
      d:
        "M12 2C13 6 18.5 8.5 18.5 14.5C18.5 18.8 15.6 22 12 22C8.4 22 5.5 18.8 5.5 14.8" +
        "C5.5 11.5 7.5 9.5 8.5 7.5C9 10 10 11.3 11.2 11.8C11.2 8 10.5 5 12 2Z",
      evenodd: false,
    },
    { id: "flower", name: "Flower", d: petals(), evenodd: false },
    {
      id: "paw",
      name: "Paw",
      d:
        "M12 11.5C15.6 11.5 18.6 14.6 18.6 17.6C18.6 20.2 16.6 21.5 14.6 21.5C13.4 21.5 12.8 20.8 12 20.8" +
        "C11.2 20.8 10.6 21.5 9.4 21.5C7.4 21.5 5.4 20.2 5.4 17.6C5.4 14.6 8.4 11.5 12 11.5Z" +
        ellipse(4.6, 10.4, 2.3, 2.9) +
        ellipse(9.2, 5.6, 2.4, 3) +
        ellipse(14.8, 5.6, 2.4, 3) +
        ellipse(19.4, 10.4, 2.3, 2.9),
      evenodd: false,
    },
    {
      id: "cat",
      name: "Cat",
      d:
        "M4 9L4.5 2.3L9.6 6.4C11.2 5.9 12.8 5.9 14.4 6.4L19.5 2.3L20 9" +
        "C21.3 10.8 21.6 12.8 21.6 14.6C21.6 19 17.6 21.6 12 21.6C6.4 21.6 2.4 19 2.4 14.6" +
        "C2.4 12.8 2.7 10.8 4 9Z" +
        ellipse(8.6, 13, 1.5, 2, true) +
        ellipse(15.4, 13, 1.5, 2, true) +
        shape([[10.6, 16.4], [13.4, 16.4], [12, 18.2]], true),
      evenodd: false,
    },
    {
      id: "leaf",
      name: "Leaf",
      d:
        "M3.5 20.5C3.5 10 10 3.5 20.5 3.5C20.5 14 14 20.5 3.5 20.5Z" +
        shape([[5.9, 17.1], [16.1, 6.9], [17.1, 7.9], [6.9, 18.1]], true) +
        stroke([2.4, 21.6], [5.6, 18.4], 1.8),
      evenodd: false,
    },
    {
      id: "tree",
      name: "Tree",
      d:
        shape([[12, 1.5], [17.2, 8.2], [6.8, 8.2]]) +
        shape([[12, 5], [19.4, 13.2], [4.6, 13.2]]) +
        shape([[12, 9], [21.5, 18.2], [2.5, 18.2]]) +
        rect(10.2, 17.5, 13.8, 22.5),
      evenodd: false,
    },
    {
      id: "mountain",
      name: "Mountain",
      d:
        shape([[9, 3.5], [17.6, 20.5], [1.5, 20.5]]) +
        // the snow line: a zigzag cut across the big peak
        shape([[7.2, 8.8], [8.1, 9.8], [9, 8.8], [9.9, 9.8], [10.8, 8.8], [10.8, 10.4], [9.9, 11.4], [9, 10.4], [8.1, 11.4], [7.2, 10.4]], true) +
        shape([[16, 8.5], [22.5, 20.5], [12.4, 20.5], [14.5, 11.2]]),
      evenodd: false,
    },
    { id: "snowflake", name: "Snowflake", d: snowflake(), evenodd: false },
    { id: "wave", name: "Wave", d: wave(8.2, 2.2, 3.2, 2, 22) + wave(15.8, 2.2, 3.2, 2, 22), evenodd: false },
  ];

  const OBJECTS = [
    {
      id: "trophy",
      name: "Trophy",
      d:
        "M6 3L18 3L18 7.5C18 11.3 15.5 14 12 14C8.5 14 6 11.3 6 7.5Z" +
        ellipse(5.8, 7.6, 3.6, 3.4) +
        ellipse(5.8, 7.6, 1.9, 1.7, true) +
        ellipse(18.2, 7.6, 3.6, 3.4) +
        ellipse(18.2, 7.6, 1.9, 1.7, true) +
        rect(10.7, 13, 13.3, 18) +
        roundRect(7.5, 17.5, 16.5, 19.8, 0.8) +
        roundRect(5.5, 19.4, 18.5, 21.8, 0.8),
      evenodd: false,
    },
    {
      id: "dice",
      name: "Dice",
      d:
        roundRect(2.5, 2.5, 21.5, 21.5, 4) +
        circle(7.6, 7.6, 1.9, true) +
        circle(16.4, 7.6, 1.9, true) +
        circle(12, 12, 1.9, true) +
        circle(7.6, 16.4, 1.9, true) +
        circle(16.4, 16.4, 1.9, true),
      evenodd: false,
    },
    {
      id: "rocket",
      name: "Rocket",
      d:
        "M12 1.5C15.6 4.5 16.6 9 16.6 13L16.6 17.2L7.4 17.2L7.4 13C7.4 9 8.4 4.5 12 1.5Z" +
        circle(12, 9.4, 2.2, true) +
        shape([[7.4, 11.5], [7.4, 17.2], [3.6, 20.5], [3.6, 15.2]]) +
        shape([[16.6, 11.5], [20.4, 15.2], [20.4, 20.5], [16.6, 17.2]]) +
        shape([[9.4, 18.4], [14.6, 18.4], [12, 22.6]]),
      evenodd: false,
    },
    {
      id: "sword",
      name: "Sword",
      d:
        shape([[12, 1.5], [14.1, 4.6], [14.1, 15.2], [9.9, 15.2], [9.9, 4.6]]) +
        roundRect(5.5, 15, 18.5, 17.6, 1.1) +
        rect(10.8, 17.4, 13.2, 20.4) +
        circle(12, 20.9, 1.7),
      evenodd: false,
    },
    {
      id: "shield",
      name: "Shield",
      d:
        "M12 2L20.5 5L20.5 11C20.5 16 17 19.8 12 22C7 19.8 3.5 16 3.5 11L3.5 5Z" +
        "M12 4.5L18.2 6.7L18.2 11C18.2 14.8 15.6 17.7 12 19.5C8.4 17.7 5.8 14.8 5.8 11L5.8 6.7Z" +
        smallStar(12, 11.6, 1.9, 4.6),
      evenodd: true,
    },
    {
      id: "skull",
      name: "Skull",
      d:
        "M12 2C6.8 2 3 5.8 3 10.5C3 13.5 4.5 15.6 7 16.8L7 20.4C7 21.1 7.5 21.6 8.2 21.6" +
        "L15.8 21.6C16.5 21.6 17 21.1 17 20.4L17 16.8C19.5 15.6 21 13.5 21 10.5C21 5.8 17.2 2 12 2Z" +
        circle(8.4, 10.6, 2.5) +
        circle(15.6, 10.6, 2.5) +
        poly([[12, 13.6], [13.4, 16.2], [10.6, 16.2]]) +
        rect(9.5, 18.3, 10.7, 20.6) +
        rect(13.3, 18.3, 14.5, 20.6),
      evenodd: true,
    },
    {
      id: "ghost",
      name: "Ghost",
      d:
        "M3.8 21.8L3.8 10.2C3.8 5.6 7.5 2 12 2C16.5 2 20.2 5.6 20.2 10.2L20.2 21.8" +
        "L17.5 19.2L14.7 21.8L12 19.2L9.3 21.8L6.5 19.2Z" +
        ellipse(9, 10.4, 1.7, 2.3, true) +
        ellipse(15, 10.4, 1.7, 2.3, true),
      evenodd: false,
    },
    {
      id: "anchor",
      name: "Anchor",
      d:
        circle(12, 4.6, 3.2) +
        circle(12, 4.6, 1.5, true) +
        rect(10.8, 7.4, 13.2, 20.6) +
        roundRect(6.2, 9.2, 17.8, 11.6, 1.1) +
        ring(12, 12.4, 7.2, 9.6, 15, 165, 24) +
        shape([[1.6, 16.6], [6.6, 14.2], [3, 11]]) +
        shape([[22.4, 16.6], [21, 11], [17.4, 14.2]]),
      evenodd: false,
    },
    {
      id: "key",
      name: "Key",
      d:
        circle(7.2, 12, 5.6) +
        circle(7.2, 12, 2.3, true) +
        rect(11.8, 10.6, 22.5, 13.4) +
        rect(16.6, 13.2, 18.8, 17) +
        rect(20.2, 13.2, 22.5, 18.4),
      evenodd: false,
    },
  ];

  /* Three groups, shown as tabs in the Stamps sheet: [{id, name, group}] in this order. */
  const GROUPS = [
    { id: "basics", name: "Basics", stamps: BASICS },
    { id: "nature", name: "Nature", stamps: NATURE },
    { id: "objects", name: "Objects", stamps: OBJECTS },
  ];
  const STAMPS = [];
  for (const g of GROUPS) for (const stamp of g.stamps) STAMPS.push(Object.assign({ group: g.id }, stamp));
  Object.defineProperty(STAMPS, "groups", { value: GROUPS.map((g) => ({ id: g.id, name: g.name })) });

  root.LaserStamps = STAMPS;
  if (typeof module === "object" && module.exports) module.exports = STAMPS;
})(typeof window !== "undefined" ? window : globalThis);
