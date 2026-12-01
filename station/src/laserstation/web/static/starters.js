/* LaserStarters: four one-tap starting designs for an empty work area: Text, Title and subtitle,
   Monogram and Border. Pure, no DOM; runs in Node for tests.

   Each starter is {id, name, build(face) -> {objects, main}}:
     face     {width_mm, height_mm, window_mm: [x0, y0, x1, y1]}
     objects  editor objects without ids (LaserEditor's JSON), in drawing order
     main     the index of the text a person will want to retype first

   Sizes come from the engrave area, so a starter fits whatever work area the station's settings
   give. Starters use Plex Mono, which is loaded at start-up: a monospaced font, its advance
   0.6 em, so a line's width is known without the font. */
(function (root) {
  "use strict";

  const ADVANCE = 0.6; // Plex Mono's advance, in em
  const WORDS = "Your text";
  const SUBTITLE = "Subtitle";

  function windowOf(face) {
    return face.window_mm || [0, 0, face.width_mm, face.height_mm];
  }

  function round(v) {
    return Math.round(v * 10) / 10;
  }

  function frame(face) {
    const [x0, y0, x1, y1] = windowOf(face);
    return { x0, y0, x1, y1, w: x1 - x0, h: y1 - y0, cx: (x0 + x1) / 2, cy: (y0 + y1) / 2 };
  }

  /* The em size at which `text` takes `share` of the window's width, at most `cap`. */
  function sizeFor(text, width, share, cap) {
    return round(Math.min(cap, (width * share) / (ADVANCE * text.length)));
  }

  function text(x, y, words, font, size) {
    return { type: "text", x: round(x), y: round(y), rot: 0, text: words, font, size };
  }

  const STARTERS = [
    {
      id: "text",
      name: "Text",
      build(face) {
        const f = frame(face);
        return { objects: [text(f.cx, f.cy, WORDS, "plex-bold", sizeFor(WORDS, f.w, 0.74, f.h * 0.4))], main: 0 };
      },
    },
    {
      id: "title",
      name: "Title and subtitle",
      build(face) {
        const f = frame(face);
        const size = sizeFor(WORDS, f.w, 0.62, f.h * 0.24);
        const width = round(ADVANCE * WORDS.length * size);
        const sub = round(Math.max(3.6, size * 0.42));
        // the capitals are about 0.7 em tall; the group sits centred on the engrave area
        const gap = 1.8;
        const top = f.cy - (0.7 * size + 2 * gap + 0.7 * sub) / 2;
        const titleY = top + 0.35 * size;
        const lineY = top + 0.7 * size + gap;
        const subY = lineY + gap + 0.35 * sub;
        return {
          objects: [
            text(f.cx, titleY, WORDS, "plex-bold", size),
            { type: "shape", x: round(f.cx), y: round(lineY), rot: 0, kind: "line", w: width, h: 0.5, filled: false, stroke: 0.5 },
            text(f.cx, subY, SUBTITLE, "plex", sub),
          ],
          main: 0,
        };
      },
    },
    {
      id: "monogram",
      name: "Monogram",
      build(face) {
        const f = frame(face);
        const ring = round(Math.min(f.w, f.h) * 0.82);
        const stroke = round(Math.max(0.6, ring * 0.03));
        // two capitals take a little over half the ring's width
        const size = round(Math.min((ring * 0.5) / (ADVANCE * 2), ring * 0.62));
        return {
          objects: [
            { type: "shape", x: round(f.cx), y: round(f.cy), rot: 0, kind: "ellipse", w: ring, h: ring, filled: false, stroke },
            text(f.cx, f.cy, "AB", "plex-bold", size),
          ],
          main: 1,
        };
      },
    },
    {
      id: "border",
      name: "Border",
      build(face) {
        const f = frame(face);
        const inset = round(Math.max(1, Math.min(f.w, f.h) * 0.04));
        const size = sizeFor(WORDS, f.w - 4 * inset, 0.72, f.h * 0.3);
        return {
          objects: [
            {
              type: "shape", x: round(f.cx), y: round(f.cy), rot: 0, kind: "round",
              w: round(f.w - 2 * inset), h: round(f.h - 2 * inset), filled: false, stroke: 0.6,
            },
            text(f.cx, f.cy, WORDS, "plex-bold", size),
          ],
          main: 1,
        };
      },
    },
  ];

  const LaserStarters = STARTERS;
  root.LaserStarters = LaserStarters;
  if (typeof module === "object" && module.exports) module.exports = LaserStarters;
})(typeof window !== "undefined" ? window : globalThis);
