/* LaserEditor: the design editor drawn on the work area, and the composer that turns a design into
   the SVG file the station converts.

   Objects are plain JSON; x and y are the centre in face millimetres, rot is degrees clockwise.
   Each object has one box, centred on (x, y) in its own turned frame, and the same box is used
   for the selection, the "outside the engrave window" check and the composed file:
     text   the ink of its outlines             shape  w x h, the stroke's outer edge included
     stamp  size x size (the stamp's 24 box)     draw   the points, plus the pen
     import w x h
   compose() is pure and runs in Node. create() draws in a given <svg> and needs a browser.
   Dragging changes only transform attributes; the geometry is rebuilt when a gesture ends. */
(function (root) {
  "use strict";

  const LaserFont = root.LaserFont || (typeof require === "function" ? require("./font.js") : null);
  const LaserStamps =
    root.LaserStamps || (typeof require === "function" ? require("./stamps.js") : null);

  const NS = "http://www.w3.org/2000/svg";
  const INK = "#000000";
  const SHAPES = ["rect", "round", "ellipse", "line", "triangle", "star", "heart", "hexagon"];
  const LIMITS = {
    stroke: [0.3, 3], pen: [0.4, 2.5], capMm: 2, textMax: 80, sizeMin: 1,
    arc: [-300, 300], spacing: [-0.05, 0.4], linePen: [0.3, 1.2],
    // what a design read from elsewhere may hold: far off the work area, but finite and bounded
    far: 1000, sizeMax: 1000, textChars: 200, points: 10000, svgChars: 5000000,
  };
  /* The faces a design may name: "<family>" or "<family>-bold" from fonts/fonts.json, and
     "line". The page sets the list from the manifest (installFonts); a font need not be loaded
     to be known. A name not on the list falls back to Plex Mono, the face always installed. */
  const DEFAULT_FONT = "plex";
  const TEXT_FONT = "plex-bold"; // new text: bold reads best
  let installedFonts = ["plex", "plex-bold", "line"];
  function installFonts(ids) {
    const plain = (Array.isArray(ids) ? ids : []).filter((id) => typeof id === "string" && /^[a-z0-9-]{1,40}$/.test(id));
    installedFonts = Array.from(new Set(["plex", "plex-bold", "line"].concat(plain)));
    return installedFonts.slice();
  }
  function knownFont(id, fonts) {
    return (
      typeof id === "string" &&
      (installedFonts.includes(id) || Boolean(fonts && Object.prototype.hasOwnProperty.call(fonts, id)))
    );
  }
  /* The face ids of a design's text, as written, for loading them before the design opens. */
  function fontsOf(value) {
    const list = value && typeof value === "object" && Array.isArray(value.objects) ? value.objects : [];
    const ids = new Set();
    for (const o of list) if (o && o.type === "text" && typeof o.font === "string") ids.add(o.font);
    return Array.from(ids);
  }
  const UPLOAD_ID = /^u[0-9a-f]{16}$/;
  const OBJECT_ID = /^[A-Za-z0-9_-]{1,40}$/;
  function plainId(value) {
    return typeof value === "string" && OBJECT_ID.test(value);
  }
  const MAX_OBJECTS = 300; // a pattern is at most 150; more would make dragging and converting slow
  const ALIGNS = ["left", "center", "right"];
  const HISTORY = 100;
  const HISTORY_CHARS = 20000000;
  const SNAP_MM = 1;
  const SNAP_INSET = 1.5;
  const TURN_STEP = 15;
  const TURN_SNAP = 3;
  const HIT_MM = 6;
  const HIT_PX = 44;
  const ZOOM_MAX = 6;
  const ZOOM_STEP = 1.5;
  const GRID_MM = 5; // the grid's lines; labelled every 2 of them
  const SEL_MIN_PX = 56; // neighbouring handles are never closer than this on screen
  const SEL_PAD_PX = 6;
  const HANDLE_PX = 12; // the visible square at each corner; its half is the box's padding
  const KNOB_GAP_PX = 50; // with a half-width of 28 px, the knob is 57 px from a top handle

  // ------------------------------------------------------------------------- small helpers

  function n(v) {
    const text = (Math.round(v * 1000) / 1000).toFixed(3).replace(/\.?0+$/, "");
    return text === "-0" ? "0" : text;
  }
  function clamp(v, lo, hi) {
    return Math.min(hi, Math.max(lo, v));
  }
  function finite(v, fallback) {
    return typeof v === "number" && isFinite(v) ? v : fallback;
  }
  function turn(deg) {
    let d = deg % 360;
    if (d > 180) d -= 360;
    if (d <= -180) d += 360;
    return d;
  }
  function copy(value) {
    return JSON.parse(JSON.stringify(value));
  }
  function esc(text) {
    return String(text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/["]/g, "&quot;");
  }

  /* A node is {tag, attrs, children} or {raw}; serialised for compose, built for the canvas. */
  function node(tag, attrs, children) {
    return { tag, attrs: attrs || {}, children: children || [] };
  }
  function serialise(item) {
    if (item.raw !== undefined) return item.raw;
    const attrs = Object.keys(item.attrs)
      .map((k) => " " + k + '="' + esc(item.attrs[k]) + '"')
      .join("");
    if (!item.children.length) return "<" + item.tag + attrs + " />";
    return "<" + item.tag + attrs + ">" + item.children.map(serialise).join("") + "</" + item.tag + ">";
  }

  // ---------------------------------------------------------------------------- geometry

  function fit(points, w, h) {
    const xs = points.map((p) => p[0]);
    const ys = points.map((p) => p[1]);
    const x0 = Math.min(...xs);
    const y0 = Math.min(...ys);
    const sx = w / (Math.max(...xs) - x0);
    const sy = h / (Math.max(...ys) - y0);
    return points.map((p) => [(p[0] - x0) * sx - w / 2, (p[1] - y0) * sy - h / 2]);
  }

  function unitPolygon(kind) {
    const points = [];
    if (kind === "triangle") return [[0, -1], [1, 1], [-1, 1]];
    if (kind === "hexagon") {
      for (let i = 0; i < 6; i++) {
        const a = (i * 60 * Math.PI) / 180;
        points.push([Math.cos(a), Math.sin(a)]);
      }
      return points;
    }
    for (let i = 0; i < 10; i++) {
      const a = ((-90 + i * 36) * Math.PI) / 180;
      const r = i % 2 ? 0.381966 : 1;
      points.push([r * Math.cos(a), r * Math.sin(a)]);
    }
    return points;
  }

  /* The heart in a 24 box; its extremes are on-curve points with flat tangents, so the box of
     its control points is the box of the curve. */
  const HEART = [
    ["M", 12, 21.3], ["C", 5.5, 16.5, 2, 13, 2, 8.6], ["C", 2, 5.5, 4.4, 3.2, 7.3, 3.2],
    ["C", 9.2, 3.2, 11, 4.3, 12, 6], ["C", 13, 4.3, 14.8, 3.2, 16.7, 3.2],
    ["C", 19.6, 3.2, 22, 5.5, 22, 8.6], ["C", 22, 13, 18.5, 16.5, 12, 21.3],
  ];

  function heartD(w, h) {
    const X = (x) => n(((x - 2) / 20) * w - w / 2);
    const Y = (y) => n(((y - 3.2) / 18.1) * h - h / 2);
    let d = "";
    for (const cmd of HEART) {
      d += cmd[0];
      const pairs = [];
      for (let i = 1; i < cmd.length; i += 2) pairs.push(X(cmd[i]) + " " + Y(cmd[i + 1]));
      d += pairs.join(" ");
    }
    return d + "Z";
  }

  function shapeNode(o) {
    const line = o.kind === "line";
    const outline = line || !o.filled;
    const s = clamp(finite(o.stroke, 0.8), LIMITS.stroke[0], LIMITS.stroke[1]);
    const w = outline ? Math.max(0.05, o.w - s) : o.w;
    const h = outline ? Math.max(0.05, o.h - s) : o.h;
    const paint = outline
      ? {
          fill: "none",
          stroke: INK,
          "stroke-width": n(s),
          "stroke-linejoin": o.kind === "rect" ? "miter" : "round",
        }
      : { fill: INK };
    switch (o.kind) {
      case "rect":
      case "round": {
        const attrs = { x: n(-w / 2), y: n(-h / 2), width: n(w), height: n(h) };
        if (o.kind === "round") {
          const r = Math.min(w, h) * 0.22;
          attrs.rx = n(r);
          attrs.ry = n(r);
        }
        return node("rect", Object.assign(attrs, paint));
      }
      case "ellipse":
        return node("ellipse", Object.assign({ cx: "0", cy: "0", rx: n(w / 2), ry: n(h / 2) }, paint));
      case "line":
        return node("line", {
          x1: n(-w / 2),
          y1: "0",
          x2: n(w / 2),
          y2: "0",
          fill: "none",
          stroke: INK,
          "stroke-width": n(s),
          "stroke-linecap": "round",
        });
      case "heart":
        return node("path", Object.assign({ d: heartD(w, h) }, paint));
      default: {
        const points = fit(unitPolygon(o.kind), w, h);
        return node(
          "polygon",
          Object.assign({ points: points.map((p) => n(p[0]) + "," + n(p[1])).join(" ") }, paint)
        );
      }
    }
  }

  function fontFor(o, fonts) {
    if (fonts && fonts[o.font]) return fonts[o.font];
    if (fonts && fonts[DEFAULT_FONT]) return fonts[DEFAULT_FONT];
    const ids = Object.keys(fonts || {});
    return ids.length ? fonts[ids[0]] : null;
  }

  const layoutCache = new Map();
  function textLayout(o, fonts) {
    const font = fontFor(o, fonts);
    if (!font) return null;
    const arc = finite(o.arc, 0);
    const tracking = finite(o.spacing, 0) * o.size;
    const align = ALIGNS.includes(o.align) ? o.align : "center";
    const key = [o.font, o.size, arc, tracking, align, o.text].join("\u0000");
    const cached = layoutCache.get(key);
    if (cached && cached.font === font) return cached.layout;
    const layout = LaserFont.layout(font, o.text, o.size, { align, arc, tracking });
    if (layoutCache.size > 200) layoutCache.clear();
    layoutCache.set(key, { font, layout });
    return layout;
  }

  /* The smallest em size at which this font's capitals are LIMITS.capMm tall. */
  function minTextSize(o, fonts) {
    const font = fontFor(o, fonts);
    if (!font) return 3;
    if (!font.capRatio) {
      const cap = LaserFont.layout(font, "H", font.unitsPerEm).bounds;
      font.capRatio = cap ? (cap[3] - cap[1]) / font.unitsPerEm : 0.7;
    }
    return LIMITS.capMm / font.capRatio;
  }

  function drawPoints(o) {
    const s = finite(o.scale, 1);
    return (o.points || []).map((p) => [p[0] * s, p[1] * s]);
  }

  /* The object's box in its own frame: {w, h, cx, cy} (cx, cy: where the box's centre is in the
     geometry's coordinates, which compose moves to the origin). */
  function box(o, fonts) {
    if (o.type === "text") {
      const lay = textLayout(o, fonts);
      const b = lay && lay.bounds;
      if (!b) return { w: 0, h: 0, cx: 0, cy: 0 };
      const pad = lay.stroke ? finite(o.pen, 0.5) : 0; // a stroke's round ends reach pen / 2 out
      return { w: b[2] - b[0] + pad, h: b[3] - b[1] + pad, cx: (b[0] + b[2]) / 2, cy: (b[1] + b[3]) / 2 };
    }
    if (o.type === "shape") return { w: o.w, h: o.kind === "line" ? o.stroke : o.h, cx: 0, cy: 0 };
    if (o.type === "stamp") return { w: o.size, h: o.size, cx: 0, cy: 0 };
    if (o.type === "draw") {
      const pts = drawPoints(o);
      if (!pts.length) return { w: 0, h: 0, cx: 0, cy: 0 };
      const xs = pts.map((p) => p[0]);
      const ys = pts.map((p) => p[1]);
      const x0 = Math.min(...xs);
      const x1 = Math.max(...xs);
      const y0 = Math.min(...ys);
      const y1 = Math.max(...ys);
      return { w: x1 - x0 + o.pen, h: y1 - y0 + o.pen, cx: (x0 + x1) / 2, cy: (y0 + y1) / 2 };
    }
    return { w: o.w, h: o.h, cx: 0, cy: 0 };
  }

  function drawD(points) {
    let d = "M" + n(points[0][0]) + " " + n(points[0][1]);
    if (points.length === 2) return d + "L" + n(points[1][0]) + " " + n(points[1][1]);
    for (let i = 1; i < points.length - 1; i++) {
      const p = points[i];
      const q = points[i + 1];
      const mid = i === points.length - 2 ? q : [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2];
      d += "Q" + n(p[0]) + " " + n(p[1]) + " " + n(mid[0]) + " " + n(mid[1]);
    }
    return d;
  }

  /* The object's geometry, in its own frame with its box centred on the origin, mirrored in
     that frame when flipX or flipY is set (compose, the canvas and the thumbnails all come
     through here, so they agree). The box is centred, so a mirror keeps it where it is. */
  function geometry(o, fonts, forCanvas) {
    const items = unflipped(o, fonts, forCanvas);
    if ((!o.flipX && !o.flipY) || !items.length) return items;
    const scale = "scale(" + (o.flipX ? "-1" : "1") + " " + (o.flipY ? "-1" : "1") + ")";
    return [node("g", { transform: scale }, items)];
  }

  function unflipped(o, fonts, forCanvas) {
    const b = box(o, fonts);
    const offset = (children) =>
      b.cx || b.cy ? [node("g", { transform: "translate(" + n(-b.cx) + " " + n(-b.cy) + ")" }, children)] : children;
    if (o.type === "text") {
      const lay = textLayout(o, fonts);
      if (!lay || !lay.d) return [];
      if (!lay.stroke) return offset([node("path", { d: lay.d, fill: INK })]);
      return offset([
        node("path", {
          d: lay.d,
          fill: "none",
          stroke: INK,
          "stroke-width": n(finite(o.pen, 0.5)),
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        }),
      ]);
    }
    if (o.type === "shape") return [shapeNode(o)];
    if (o.type === "stamp") {
      const stamp = (LaserStamps || []).find((s) => s.id === o.stamp);
      if (!stamp) return [];
      const attrs = { d: stamp.d, fill: INK };
      if (stamp.evenodd) attrs["fill-rule"] = "evenodd";
      const scale = "scale(" + n(o.size / 24) + ") translate(-12 -12)";
      return [node("g", { transform: scale }, [node("path", attrs)])];
    }
    if (o.type === "draw") {
      const pts = drawPoints(o);
      if (!pts.length) return [];
      if (pts.length === 1) {
        return offset([node("circle", { cx: n(pts[0][0]), cy: n(pts[0][1]), r: n(o.pen / 2), fill: INK })]);
      }
      return offset([
        node("path", {
          d: drawD(pts),
          fill: "none",
          stroke: INK,
          "stroke-width": n(o.pen),
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        }),
      ]);
    }
    if (o.type === "import") {
      const at = { x: n(-o.w / 2), y: n(-o.h / 2), width: n(o.w), height: n(o.h) };
      if (forCanvas) {
        // only the Pi's own form of id ever goes into the URL
        if (typeof o.upload_id !== "string" || !UPLOAD_ID.test(o.upload_id)) return [];
        at.href = `/api/v1/uploads/${o.upload_id}/original.svg`;
        return [node("image", at)];
      }
      const svg = String(o.svg || "").replace('width="__W__"', 'width="' + n(o.w) + '"').replace(
        'height="__H__"',
        'height="' + n(o.h) + '"'
      );
      return [node("g", { transform: "translate(" + at.x + " " + at.y + ")" }, [{ raw: svg }])];
    }
    return [];
  }

  function placeTransform(x, y, rot, fx, fy) {
    let t = "translate(" + n(x) + " " + n(y) + ")";
    if (rot) t += " rotate(" + n(rot) + ")";
    if (fx !== undefined && (fx !== 1 || fy !== 1)) t += " scale(" + n(fx) + " " + n(fy) + ")";
    return t;
  }

  function objectsOf(design) {
    if (Array.isArray(design)) return design;
    return (design && design.objects) || [];
  }

  function compose(design, face, fonts) {
    const W = face.width_mm;
    const H = face.height_mm;
    const parts = objectsOf(design).map((o) =>
      serialise(node("g", { transform: placeTransform(o.x, o.y, o.rot) }, geometry(o, fonts, false)))
    );
    return (
      '<svg xmlns="' + NS + '" width="' + n(W) + 'mm" height="' + n(H) + 'mm" viewBox="0 0 ' +
      n(W) + " " + n(H) + '">' + parts.join("") + "</svg>"
    );
  }

  function colours(design) {
    const found = new Set();
    for (const o of objectsOf(design)) {
      if (o.type === "import") for (const c of o.colours || []) found.add(String(c).toLowerCase());
    }
    found.delete(INK);
    return [INK].concat(Array.from(found).sort());
  }

  /* The four corners of the object's box on the face. */
  function corners(o, fonts, extra) {
    const b = box(o, fonts);
    const fx = (extra && extra.fx) || 1;
    const fy = (extra && extra.fy) || 1;
    const x = extra && extra.x !== undefined ? extra.x : o.x;
    const y = extra && extra.y !== undefined ? extra.y : o.y;
    const rot = extra && extra.rot !== undefined ? extra.rot : o.rot;
    const a = (rot * Math.PI) / 180;
    const c = Math.cos(a);
    const s = Math.sin(a);
    const hw = (b.w * fx) / 2;
    const hh = (b.h * fy) / 2;
    return [[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]].map((p) => [
      x + p[0] * c - p[1] * s,
      y + p[0] * s + p[1] * c,
    ]);
  }

  function isOutside(o, face, fonts, extra) {
    const win = face.window_mm || [0, 0, face.width_mm, face.height_mm];
    const e = 1e-6;
    return corners(o, fonts, extra).some(
      (p) => p[0] < win[0] - e || p[0] > win[2] + e || p[1] < win[1] - e || p[1] > win[3] + e
    );
  }

  /* The lines a dragged object snaps to, worked out once when the drag starts:
     {x: [{v, to}], y: [...]}, where to says which of the object's lines may snap there:
     "centre" (the face's centre lines), "edge" (the engrave window's edges, inset by
     SNAP_INSET mm, the margin the design guidance asks for) or "any" (another object's edges
     and centre, from the box around its turned box). */
  function snapCandidates(objects, movingId, face, fonts) {
    const W = face.width_mm;
    const H = face.height_mm;
    const win = face.window_mm || [0, 0, W, H];
    const x = [{ v: W / 2, to: "centre" }, { v: win[0] + SNAP_INSET, to: "edge" }, { v: win[2] - SNAP_INSET, to: "edge" }];
    const y = [{ v: H / 2, to: "centre" }, { v: win[1] + SNAP_INSET, to: "edge" }, { v: win[3] - SNAP_INSET, to: "edge" }];
    for (const o of objects) {
      if (o.id === movingId) continue;
      const b = extent(corners(o, fonts));
      x.push({ v: b[0], to: "any" }, { v: (b[0] + b[2]) / 2, to: "any" }, { v: b[2], to: "any" });
      y.push({ v: b[1], to: "any" }, { v: (b[1] + b[3]) / 2, to: "any" }, { v: b[3], to: "any" });
    }
    return { x, y };
  }

  function extent(points) {
    const xs = points.map((p) => p[0]);
    const ys = points.map((p) => p[1]);
    return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
  }

  /* Where a dragged object's centre goes while the grid is on: a guide's snap (r, from snap())
     wins on its axis; otherwise the centre goes to a whole millimetre. */
  function snapGrid(x, y, r) {
    return {
      x: r && r.gx !== null && r.gx !== undefined ? x + r.dx : Math.round(x),
      y: r && r.gy !== null && r.gy !== undefined ? y + r.dy : Math.round(y),
    };
  }

  const ALIGNS_TO = ["left", "centre", "right", "top", "middle", "bottom"];

  /* Where an object goes to line up with the engrave area: its turned box's left, right, top or
     bottom edge on the engrave window inset by SNAP_INSET mm (the margin snapping keeps), or its
     centre on the face's centre line ("centre" across, "middle" down). {x, y}: its new centre;
     the other way it stays put. */
  function alignTo(o, face, fonts, where) {
    const W = face.width_mm;
    const H = face.height_mm;
    const win = face.window_mm || [0, 0, W, H];
    const b = extent(corners(o, fonts));
    let dx = 0;
    let dy = 0;
    if (where === "left") dx = win[0] + SNAP_INSET - b[0];
    else if (where === "right") dx = win[2] - SNAP_INSET - b[2];
    else if (where === "centre") dx = W / 2 - (b[0] + b[2]) / 2;
    else if (where === "top") dy = win[1] + SNAP_INSET - b[1];
    else if (where === "bottom") dy = win[3] - SNAP_INSET - b[3];
    else if (where === "middle") dy = H / 2 - (b[1] + b[3]) / 2;
    return { x: Math.round((o.x + dx) * 1000) / 1000, y: Math.round((o.y + dy) * 1000) / 1000 };
  }

  /* Moves (and uniformly scales down, only if larger than the engrave window) an object so its
     entire rotated box lies inside the face's engrave window. Preserves o.id. */
  function fitInsideFace(o, face, fonts) {
    const W = face.width_mm;
    const H = face.height_mm;
    const win = face.window_mm || [0, 0, W, H];
    const winW = Math.max(0.1, win[2] - win[0]);
    const winH = Math.max(0.1, win[3] - win[1]);
    const inset = Math.min(SNAP_INSET, winW / 4, winH / 4);
    const padded = [win[0] + inset, win[1] + inset, win[2] - inset, win[3] - inset];
    const tight = [
      win[0] + Math.min(0.01, winW / 10),
      win[1] + Math.min(0.01, winH / 10),
      win[2] - Math.min(0.01, winW / 10),
      win[3] - Math.min(0.01, winH / 10),
    ];
    const padW = Math.max(0.1, padded[2] - padded[0]);
    const padH = Math.max(0.1, padded[3] - padded[1]);
    const tightW = Math.max(0.1, tight[2] - tight[0]);
    const tightH = Math.max(0.1, tight[3] - tight[1]);

    let next = normalise(o, fonts);
    next.id = o.id;
    let ext = extent(corners(next, fonts));
    let bw = ext[2] - ext[0];
    let bh = ext[3] - ext[1];

    if (bw > padW || bh > padH) {
      const scale = Math.min(padW / Math.max(bw, 0.01), padH / Math.max(bh, 0.01));
      if (isFinite(scale) && scale > 0 && scale < 1) {
        next = resized(next, scale, scale, fonts);
        next.id = o.id;
        ext = extent(corners(next, fonts));
        bw = ext[2] - ext[0];
        bh = ext[3] - ext[1];
      }
    }
    if (bw > tightW || bh > tightH) {
      const scale2 = Math.min(tightW / Math.max(bw, 0.01), tightH / Math.max(bh, 0.01));
      if (isFinite(scale2) && scale2 > 0 && scale2 < 1) {
        next = resized(next, scale2, scale2, fonts);
        next.id = o.id;
        ext = extent(corners(next, fonts));
        bw = ext[2] - ext[0];
        bh = ext[3] - ext[1];
      }
    }

    const lim = bw <= padW + 1e-6 && bh <= padH + 1e-6 ? padded : tight;
    let dx = 0;
    if (bw > lim[2] - lim[0]) dx = (lim[0] + lim[2]) / 2 - (ext[0] + ext[2]) / 2;
    else if (ext[0] < lim[0]) dx = lim[0] - ext[0];
    else if (ext[2] > lim[2]) dx = lim[2] - ext[2];

    let dy = 0;
    if (bh > lim[3] - lim[1]) dy = (lim[1] + lim[3]) / 2 - (ext[1] + ext[3]) / 2;
    else if (ext[1] < lim[1]) dy = lim[1] - ext[1];
    else if (ext[3] > lim[3]) dy = lim[3] - ext[3];

    next.x = Math.round((next.x + dx) * 1000) / 1000;
    next.y = Math.round((next.y + dy) * 1000) / 1000;
    return next;
  }

  /* Brings any objects outside the face's engrave window into view inside it (leaving objects
     already inside untouched, even if moved objects end up overlapping another object). */
  function fitObjectsToFace(list, face, fonts) {
    let moved = 0;
    const next = list.map((o) => {
      if (!isOutside(o, face, fonts)) return o;
      moved += 1;
      return fitInsideFace(o, face, fonts);
    });
    return { objects: next, moved };
  }

  /* The nearest snap, each way, of a box [x0, y0, x1, y1] within tolerance mm:
     {dx, dy, gx, gy}, where gx, gy are the guide lines to show (null when not snapped). */
  function snap(b, candidates, tolerance) {
    const tol = tolerance === undefined ? SNAP_MM : tolerance;
    function axis(lo, hi, list) {
      const lines = { edge: [lo, hi], centre: [(lo + hi) / 2], any: [lo, (lo + hi) / 2, hi] };
      let best = null;
      for (const c of list) {
        for (const at of lines[c.to]) {
          const d = c.v - at;
          if (Math.abs(d) <= tol + 1e-9 && (!best || Math.abs(d) < Math.abs(best.d))) best = { d, v: c.v };
        }
      }
      return best;
    }
    const sx = axis(b[0], b[2], candidates.x);
    const sy = axis(b[1], b[3], candidates.y);
    return { dx: sx ? sx.d : 0, dy: sy ? sy.d : 0, gx: sx ? sx.v : null, gy: sy ? sy.v : null };
  }

  /* The selection box drawn round a w x h box (mm) at px mm per screen pixel: padded outwards by
     SEL_PAD_PX, and never under SEL_MIN_PX across, so neighbouring handles are at least that far
     apart on screen; gap is how far the turn knob stands off the box, far enough that the knob
     is SEL_MIN_PX or more from every handle. {hw, hh, gap}, in mm. Only the drawing is padded:
     the outside check, snapping and aligning use the object's own box. */
  function selectionFrame(w, h, px) {
    const p = px > 0 ? px : 0.25;
    const half = (v) => Math.max(Math.max(v, 0) / 2 + SEL_PAD_PX * p, (SEL_MIN_PX / 2) * p);
    return { hw: half(w), hh: half(h), gap: KNOB_GAP_PX * p };
  }

  /* A corner handle's hit area, in the handle's own place (the corner at 0, 0), for the corner
     on side sign [sx, sy] at px mm per screen pixel: a square of HIT_PX that reaches outwards
     from the box, and back in only as far as the visible handle (HANDLE_PX / 2, the box's own
     padding), so a drag that starts on the object always moves it. {x, y, width, height}, mm. */
  function handleHit(sign, px) {
    const p = px > 0 ? px : 0.25;
    const back = (HANDLE_PX / 2) * p;
    const size = HIT_PX * p;
    return {
      x: sign[0] > 0 ? -back : back - size,
      y: sign[1] > 0 ? -back : back - size,
      width: size,
      height: size,
    };
  }

  /* The turn while the knob is dragged: rot, the object's turn when the drag began, plus how far
     the pointer has gone round the object's centre since then (from and to are the pointer
     relative to that centre), so the knob works the same above the box or below it. */
  function knobTurn(rot, from, to) {
    const a0 = (Math.atan2(from[1], from[0]) * 180) / Math.PI;
    const a1 = (Math.atan2(to[1], to[0]) * 180) / Math.PI;
    return turn(rot + a1 - a0);
  }

  /* The next whole step of TURN_STEP degrees from rot, up (by > 0) or down. */
  function turnStep(rot, by) {
    const k = rot / TURN_STEP;
    const next = by > 0 ? Math.floor(k + 1e-6) + 1 : Math.ceil(k - 1e-6) - 1;
    return turn(next * TURN_STEP);
  }

  // ------------------------------------------------------------------- the rough time

  /* What a picture of the design covers, seen along hatch lines at angleDeg (the face's x
     axis turned clockwise, y down). mask: {data, width, height, mm (per pixel), stride (1, or 4
     for RGBA with the alpha last)}; a pixel counts when its alpha is 128 or more. The pixels
     are sorted into strips one pixel wide across the lines. Returns, in mm and mm²:
     area     what is covered
     span     each strip from its first covered pixel to its last: what the hatch lines cross,
              gaps included
     across   from the first covered strip to the last
     ends     how far the ends of the covered stretch move from one strip to the next */
  function coverage(mask, angleDeg) {
    const W = mask.width;
    const H = mask.height;
    const mm = mask.mm;
    const stride = mask.stride || 1;
    const at = stride === 4 ? 3 : 0;
    const a = (angleDeg * Math.PI) / 180;
    const c = Math.cos(a);
    const s = Math.sin(a);
    const xs = [0, W, 0, W];
    const ys = [0, 0, H, H];
    let min = Infinity;
    let max = -Infinity;
    for (let i = 0; i < 4; i++) {
      const v = -xs[i] * s + ys[i] * c;
      min = Math.min(min, v);
      max = Math.max(max, v);
    }
    const bins = Math.ceil(max - min) + 2;
    const lo = new Float64Array(bins).fill(Infinity);
    const hi = new Float64Array(bins).fill(-Infinity);
    let count = 0;
    const data = mask.data;
    for (let y = 0; y < H; y++) {
      const row = y * W;
      for (let x = 0; x < W; x++) {
        if (data[(row + x) * stride + at] < 128) continue;
        count += 1;
        const px = x + 0.5;
        const py = y + 0.5;
        const k = Math.floor(-px * s + py * c - min);
        const along = px * c + py * s;
        if (along < lo[k]) lo[k] = along;
        if (along > hi[k]) hi[k] = along;
      }
    }
    let span = 0;
    let ends = 0;
    let first = -1;
    let last = -1;
    let prev = -1;
    for (let k = 0; k < bins; k++) {
      if (hi[k] < lo[k]) continue;
      span += hi[k] - lo[k] + 1;
      if (prev >= 0) ends += (Math.abs(hi[k] - hi[prev]) + Math.abs(lo[k] - lo[prev])) / 2;
      if (first < 0) first = k;
      last = k;
      prev = k;
    }
    return {
      area: count * mm * mm,
      span: span * mm * mm,
      across: first < 0 ? 0 : (last - first + 1) * mm,
      ends: ends * mm,
    };
  }

  const ROUGH_MOVES_MM = 60; // from the middle of the field to the design and back

  /* A rough time, in seconds, to engrave what mask covers with these passes (the setup's
     station.materials[].passes) within these limits (station.plan_limits): for each hatch
     pass, the length of hatch line, area / line_spacing_mm, over its speed, plus the moves with
     the laser off over jump_speed_mm_s: the gaps a line crosses, the step from one line to the
     next, and, one way only, the run back to the start of every line. null for anything it
     cannot judge (a contour pass, an unknown kind, a missing number), never a wrong figure. */
  function roughSeconds(mask, passes, limits) {
    const jump = limits && limits.jump_speed_mm_s;
    if (!Array.isArray(passes) || !passes.length || !(jump > 0) || !isFinite(jump)) return null;
    const ok = (v) => typeof v === "number" && isFinite(v) && v > 0;
    for (const p of passes) {
      if (!p || p.kind !== "hatch" || !ok(p.line_spacing_mm) || !ok(p.speed_mm_s)) return null;
      if (typeof p.angle_deg !== "number" || !isFinite(p.angle_deg)) return null;
    }
    const seen = new Map();
    let total = 0;
    for (const p of passes) {
      const key = p.angle_deg % 180;
      if (!seen.has(key)) seen.set(key, coverage(mask, p.angle_deg));
      const cov = seen.get(key);
      if (!cov.area) continue;
      const spacing = p.line_spacing_mm;
      let moves = (cov.span - cov.area) / spacing + cov.across + cov.ends + ROUGH_MOVES_MM;
      if (p.bidirectional === false) moves += cov.span / spacing;
      total += cov.area / spacing / p.speed_mm_s + moves / jump;
    }
    return total;
  }

  /* An uploaded SVG made ready to nest: no prolog or doctype, a viewBox, no x, y, width or
     height of its own, and width="__W__" height="__H__" for compose to fill in. */
  function prepareImport(text, widthMm, heightMm) {
    let s = String(text).replace(/^﻿/, "");
    s = s
      .replace(/<\?xml[\s\S]*?\?>/g, "")
      .replace(/<!DOCTYPE[^>[]*(\[[\s\S]*?\])?\s*>/gi, "")
      .replace(/<!--[\s\S]*?-->/g, "");
    const start = s.search(/<svg[\s>/]/);
    if (start < 0) throw new Error("The file is not an SVG drawing.");
    s = s.slice(start);
    const tag = /^<svg((?:\s+[^\s=>/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'))?)*)\s*(\/?)>/.exec(s);
    if (!tag) throw new Error("The file's <svg> tag could not be read.");
    const attrs = [];
    let hasViewBox = false;
    let hasNs = false;
    const each = /([^\s=>/]+)(?:\s*=\s*("[^"]*"|'[^']*'))?/g;
    let m;
    while ((m = each.exec(tag[1])) !== null) {
      const name = m[1];
      if (["width", "height", "x", "y"].includes(name)) continue;
      if (name === "viewBox") hasViewBox = true;
      if (name === "xmlns") hasNs = true;
      attrs.push(m[0]);
    }
    if (!hasNs) attrs.unshift('xmlns="' + NS + '"');
    if (!hasViewBox) {
      attrs.push('viewBox="0 0 ' + n((widthMm * 96) / 25.4) + " " + n((heightMm * 96) / 25.4) + '"');
    }
    const head = '<svg x="0" y="0" width="__W__" height="__H__" ' + attrs.join(" ");
    const rest = s.slice(tag[0].length);
    if (tag[2]) return head + " />";
    const end = rest.lastIndexOf("</svg>");
    return head + ">" + (end >= 0 ? rest.slice(0, end) : rest) + "</svg>";
  }

  // ------------------------------------------------------------------------- normalising

  let idCounter = 0;
  function newId(taken) {
    let id;
    do {
      idCounter += 1;
      id = "o" + idCounter;
    } while (taken.has(id));
    return id;
  }

  /* A clean copy of an object in the spec's shape, with every number in its limits. */
  function normalise(raw, fonts) {
    const o = copy(raw);
    o.x = clamp(finite(o.x, 40), -LIMITS.far, LIMITS.far);
    o.y = clamp(finite(o.y, 30.5), -LIMITS.far, LIMITS.far);
    o.rot = turn(finite(o.rot, 0));
    if (o.type === "text") {
      o.text = typeof o.text === "string" ? Array.from(o.text).slice(0, LIMITS.textChars).join("") : "Your text";
      if (!knownFont(o.font, fonts)) o.font = /-bold$/.test(String(o.font)) ? "plex-bold" : DEFAULT_FONT;
      o.size = clamp(finite(o.size, 8), minTextSize(o, fonts), LIMITS.textMax);
      o.arc = Math.round(clamp(finite(o.arc, 0), LIMITS.arc[0], LIMITS.arc[1]) * 10) / 10;
      o.spacing = Math.round(clamp(finite(o.spacing, 0), LIMITS.spacing[0], LIMITS.spacing[1]) * 1000) / 1000;
      o.align = ALIGNS.includes(o.align) ? o.align : "center";
      // a Line text is drawn with a pen; the outlined styles have none
      o.pen = o.font === "line" ? clamp(finite(o.pen, 0.5), LIMITS.linePen[0], LIMITS.linePen[1]) : undefined;
    } else if (o.type === "shape") {
      o.kind = SHAPES.includes(o.kind) ? o.kind : "rect";
      o.filled = o.kind === "line" ? false : o.filled !== false;
      o.stroke = clamp(finite(o.stroke, 0.8), LIMITS.stroke[0], LIMITS.stroke[1]);
      o.w = clamp(finite(o.w, 20), LIMITS.sizeMin, LIMITS.sizeMax);
      o.h = o.kind === "line" ? o.stroke : clamp(finite(o.h, 20), LIMITS.sizeMin, LIMITS.sizeMax);
      o.w = Math.max(o.w, o.stroke);
    } else if (o.type === "stamp") {
      o.stamp = typeof o.stamp === "string" ? o.stamp : "star";
      o.size = clamp(finite(o.size, 16), LIMITS.sizeMin, LIMITS.sizeMax);
    } else if (o.type === "draw") {
      o.pen = clamp(finite(o.pen, 0.8), LIMITS.pen[0], LIMITS.pen[1]);
      o.scale = clamp(finite(o.scale, 1), 0.01, 100);
      o.points = (Array.isArray(o.points) ? o.points : [])
        .filter((p) => Array.isArray(p) && isFinite(p[0]) && isFinite(p[1]))
        .slice(0, LIMITS.points)
        .map((p) => [clamp(Number(p[0]), -LIMITS.far, LIMITS.far), clamp(Number(p[1]), -LIMITS.far, LIMITS.far)]);
      if (!o.points.length) o.points = [[0, 0]];
    } else if (o.type === "import") {
      o.w = clamp(finite(o.w, 20), LIMITS.sizeMin, LIMITS.sizeMax);
      o.h = clamp(finite(o.h, 20), LIMITS.sizeMin, LIMITS.sizeMax);
      o.name = typeof o.name === "string" ? Array.from(o.name).slice(0, 200).join("") : "Imported file";
      o.colours = Array.isArray(o.colours) ? o.colours.filter((c) => /^#[0-9a-f]{6}$/.test(c)) : [];
      // every colour the file paints, so the page can offer them again after a reload
      o.found_colours = Array.isArray(o.found_colours)
        ? o.found_colours.filter((c) => /^#[0-9a-f]{6}$/.test(c))
        : o.colours.slice();
    } else {
      throw new Error("An object's type must be text, shape, stamp, draw or import.");
    }
    // a mirror is kept only when set, so designs without one stay as they were
    o.flipX = o.flipX === true ? true : undefined;
    o.flipY = o.flipY === true ? true : undefined;
    const kept = { id: o.id, type: o.type };
    for (const key of ["x", "y", "rot"].concat(FIELDS[o.type], ["flipX", "flipY"])) kept[key] = o[key];
    for (const key of Object.keys(kept)) if (kept[key] === undefined) delete kept[key];
    return kept;
  }

  /* The fields each type keeps, besides id, type, x, y and rot: what the spec lists. */
  const FIELDS = {
    text: ["text", "font", "size", "arc", "spacing", "align", "pen"],
    shape: ["kind", "w", "h", "filled", "stroke"],
    stamp: ["stamp", "size"],
    draw: ["scale", "pen", "points"],
    import: ["w", "h", "upload_id", "name", "svg", "colours", "found_colours"],
  };

  /* A design read from elsewhere (this browser's storage, a saved design, a job's design: any of
     them may be old, damaged or written by something else) made safe to load:
     {objects, dropped, damaged, stamps, fonts}. An object whose type or kind is unknown, whose
     text or file is not a string, or whose upload id is not the Pi's own form is left out and
     counted in dropped; a stamp this page no longer offers is left out and counted in stamps; a
     text naming a font that is not installed is kept in Plex Mono and counted in fonts. Every
     number is bounded by normalise; ids are kept when plain and unique, else made anew.
     damaged: the value is not a design at all. At most MAX_OBJECTS objects are kept. */
  function validate(value, fonts) {
    const list = value && typeof value === "object" && !Array.isArray(value) ? value.objects : null;
    if (!Array.isArray(list)) return { objects: [], dropped: 0, damaged: true, stamps: 0, fonts: 0 };
    const stampIds = new Set((LaserStamps || []).map((s) => s.id));
    const taken = new Set(list.map((raw) => (raw && plainId(raw.id) ? raw.id : null)));
    const used = new Set();
    const objects = [];
    let dropped = 0;
    let stamps = 0;
    let replaced = 0;
    for (const raw of list) {
      if (raw && raw.type === "stamp" && typeof raw.stamp === "string" && !stampIds.has(raw.stamp)) {
        stamps += 1;
        continue;
      }
      const fits =
        raw && typeof raw === "object" && !Array.isArray(raw) &&
        ((raw.type === "text" && typeof raw.text === "string") ||
          (raw.type === "shape" && SHAPES.includes(raw.kind)) ||
          (raw.type === "stamp" && stampIds.has(raw.stamp)) ||
          raw.type === "draw" ||
          (raw.type === "import" && typeof raw.upload_id === "string" && UPLOAD_ID.test(raw.upload_id) &&
            typeof raw.svg === "string" && raw.svg.length <= LIMITS.svgChars));
      if (!fits || objects.length >= MAX_OBJECTS) {
        dropped += 1;
        continue;
      }
      let o;
      try {
        o = normalise(raw, fonts);
      } catch (error) {
        dropped += 1;
        continue;
      }
      if (o.type === "text" && typeof raw.font === "string" && o.font !== raw.font) replaced += 1;
      o.id = plainId(raw.id) && !used.has(raw.id) ? raw.id : newId(new Set([...taken, ...used]));
      used.add(o.id);
      objects.push(o);
    }
    return { objects, dropped, damaged: false, stamps, fonts: replaced };
  }

  /* What validate() changed that a person should know, one sentence each: stamps left out
     because this page no longer offers them, and text moved to Plex Mono. */
  function loadNotes(result) {
    const notes = [];
    const stamps = (result && result.stamps) || 0;
    const fonts = (result && result.fonts) || 0;
    if (stamps === 1) notes.push("One stamp in this design is no longer offered, so it was left out.");
    else if (stamps > 1) notes.push(stamps + " stamps in this design are no longer offered, so they were left out.");
    if (fonts === 1) notes.push("One text names a font this station does not have, so it is shown in Plex Mono.");
    else if (fonts > 1) notes.push(fonts + " texts name a font this station does not have, so they are shown in Plex Mono.");
    return notes;
  }

  /* A label the station takes (1 to 80 printable ASCII characters, see the server's _label) from
     any text: accents come off their letters, a few letters that do not decompose are spelt out,
     anything else goes, lines and runs of spaces become one space. "" when nothing is left. */
  const SPELT = {
    "ß": "ss", "ẞ": "SS", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O",
    "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th", "ı": "i",
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...",
  };
  function asciiLabel(text) {
    return Array.from(String(text === undefined || text === null ? "" : text).normalize("NFKD"))
      .map((c) => (SPELT[c] !== undefined ? SPELT[c] : c))
      .join("")
      .replace(/[^\x20-\x7e\s]+/g, "")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 80)
      .trim();
  }

  /* The object resized by fx, fy in its own frame (uniform types use fx). */
  function resized(o, fx, fy, fonts) {
    const r = copy(o);
    if (r.type === "text") r.size = r.size * fx;
    else if (r.type === "stamp") r.size = r.size * fx;
    else if (r.type === "draw") r.scale = r.scale * fx;
    else if (r.type === "import") {
      r.w *= fx;
      r.h *= fx;
    } else {
      r.w *= fx;
      if (r.kind !== "line") r.h *= fy;
    }
    return normalise(r, fonts);
  }

  function uniform(o) {
    return o.type !== "shape";
  }

  // ===================================================================== the editor (DOM)

  function el(tag, attrs, parent) {
    const e = document.createElementNS(NS, tag);
    for (const k of Object.keys(attrs || {})) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }

  function build(item, parent, paint) {
    const attrs = {};
    for (const k of Object.keys(item.attrs)) {
      const v = item.attrs[k];
      attrs[k] = (k === "fill" || k === "stroke") && v === INK ? paint : v;
    }
    const e = el(item.tag, attrs, parent);
    for (const child of item.children) build(child, e, paint);
    return e;
  }

  const DEFAULT_PALETTE = { base: "#c3c7cc", light: "#eceef0", dark: "#8f959c", etched: "#f7f8f9" };
  const COLOURS = { select: "#e8590c", danger: "#c92a2a", guide: "#e8590c", glow: "#fff3bf" };
  let instances = 0;

  function create(options) {
    const svg = options.svg;
    const fonts = options.fonts || {};
    const onChange = options.onChange || function () {};
    const onSnap = options.onSnap || null; // called when a dragged object snaps to a centre line
    const onDoubleTap = options.onDoubleTap || null; // called with an object's id, on the second tap's lift
    let storageKey = options.storageKey || null;
    // called with one plain sentence when the editor refuses or loses something
    const onNote = options.onNote || null;
    function tell(sentence) {
      if (!onNote) return;
      try {
        onNote(sentence);
      } catch (error) {
        // the page's own trouble
      }
    }
    const uid = "le" + ++instances;
    let face = Object.assign({ width_mm: 80, height_mm: 61, window_mm: [2, 9, 78, 52] }, options.face);
    let palette = Object.assign({}, DEFAULT_PALETTE, options.palette);
    let objects = [];
    let selectedId = null;
    let tool = "select";
    let grid = Boolean(options.grid);
    const onView = options.onView || null; // called with the zoom after it changes
    // the view: zoomed z times (1 to ZOOM_MAX) about (cx, cy) on the face; base is the whole work area
    const view = { z: 1, cx: 0, cy: 0 };
    let base = [-6, -6, 92, 73];
    const screen = new Map(); // the pointers in client pixels, for panning and pinching the view
    let pen = 0.8;
    let undoStack = [];
    let redoStack = [];
    let batching = 0;
    let batchBefore = null;
    let preview = null;
    let gesture = null;
    const pointers = new Map();

    svg.classList.add("laser-editor");
    svg.style.touchAction = "none";
    svg.style.userSelect = "none";
    svg.style.webkitUserSelect = "none";
    if (!svg.hasAttribute("tabindex")) svg.setAttribute("tabindex", "0");
    svg.setAttribute("role", "application");
    svg.setAttribute("aria-label", "Design on the work area");
    while (svg.firstChild) svg.removeChild(svg.firstChild);

    const defs = el("defs", {}, svg);
    const partLayer = el("g", {}, svg);
    const gridLayer = el("g", { "pointer-events": "none", class: "laser-grid" }, svg);
    const objectLayer = el("g", {}, svg);
    const inkLayer = el("g", { "pointer-events": "none" }, svg);
    const previewLayer = el("g", { "pointer-events": "none" }, svg);
    const frameLayer = el("g", { "pointer-events": "none" }, svg);
    const alertLayer = el("g", { "pointer-events": "none" }, svg);
    const guideLayer = el("g", { "pointer-events": "none" }, svg);
    const selectionLayer = el("g", {}, svg);
    let guideX = null;
    let guideY = null;
    let selectionParts = null;

    // ------------------------------------------------------------------ drawing the work area

    function drawPart() {
      while (defs.firstChild) defs.removeChild(defs.firstChild);
      while (partLayer.firstChild) partLayer.removeChild(partLayer.firstChild);
      while (frameLayer.firstChild) frameLayer.removeChild(frameLayer.firstChild);
      while (guideLayer.firstChild) guideLayer.removeChild(guideLayer.firstChild);
      const W = face.width_mm;
      const H = face.height_mm;
      const m = 6;
      base = [-m, -m, W + 2 * m, H + 2 * m];
      applyView();
      const metal = el("linearGradient", { id: uid + "-metal", x1: "0", y1: "0", x2: "0", y2: "1" }, defs);
      [[0, palette.light], [0.18, palette.base], [0.62, palette.base], [1, palette.dark]].forEach(
        (s) => el("stop", { offset: String(s[0]), "stop-color": s[1] }, metal)
      );
      const sheen = el(
        "linearGradient",
        { id: uid + "-sheen", x1: "0", y1: "0", x2: "1", y2: "0.35" },
        defs
      );
      [[0, 0], [0.3, 0.22], [0.5, 0.04], [0.74, 0.16], [1, 0]].forEach((s) =>
        el("stop", { offset: String(s[0]), "stop-color": "#ffffff", "stop-opacity": String(s[1]) }, sheen)
      );
      const etch = el("filter", { id: uid + "-etch", "color-interpolation-filters": "sRGB" }, defs);
      el("feColorMatrix", {
        in: "SourceGraphic",
        type: "matrix",
        values: "0 0 0 0 0  0 0 0 0 0  0 0 0 0 0  -0.333 -0.333 -0.333 0 1",
        result: "dark",
      }, etch);
      el("feComposite", { in: "dark", in2: "SourceAlpha", operator: "in", result: "mask" }, etch);
      el("feFlood", { "flood-color": palette.etched, result: "tone" }, etch);
      el("feComposite", { in: "tone", in2: "mask", operator: "in" }, etch);
      const r = 2.2;
      el("rect", { x: "0", y: "0", width: n(W), height: n(H), rx: n(r), fill: "url(#" + uid + "-metal)" }, partLayer);
      el("rect", { x: "0", y: "0", width: n(W), height: n(H), rx: n(r), fill: "url(#" + uid + "-sheen)" }, partLayer);
      el("rect", {
        x: "0.2", y: "0.2", width: n(W - 0.4), height: n(H - 0.4), rx: n(r - 0.2),
        fill: "none", stroke: palette.light, "stroke-width": "0.3", "stroke-opacity": "0.9",
      }, partLayer);
      el("rect", {
        x: "0", y: "0", width: n(W), height: n(H), rx: n(r),
        fill: "none", stroke: palette.dark, "stroke-width": "0.25",
      }, partLayer);
      // the dimmed band outside the engrave area
      const w = face.window_mm || [0, 0, W, H];
      const outer = "M0 0H" + n(W) + "V" + n(H) + "H0Z";
      const inner = "M" + n(w[0]) + " " + n(w[1]) + "V" + n(w[3]) + "H" + n(w[2]) + "V" + n(w[1]) + "Z";
      el("path", { d: outer + inner, fill: "#000000", "fill-opacity": "0.34", "fill-rule": "evenodd" }, frameLayer);
      el("rect", {
        x: n(w[0]), y: n(w[1]), width: n(w[2] - w[0]), height: n(w[3] - w[1]),
        fill: "none", stroke: palette.light, "stroke-opacity": "0.7", "stroke-width": "1",
        "stroke-dasharray": "4 3", "vector-effect": "non-scaling-stroke",
      }, frameLayer);
      const guide = { stroke: COLOURS.guide, "stroke-width": "1", "vector-effect": "non-scaling-stroke", display: "none" };
      guideX = el("line", Object.assign({ x1: n(W / 2), y1: "-3", x2: n(W / 2), y2: n(H + 3) }, guide), guideLayer);
      guideY = el("line", Object.assign({ x1: "-3", y1: n(H / 2), x2: n(W + 3), y2: n(H / 2) }, guide), guideLayer);
      shownX = null;
      shownY = null;
    }

    // ------------------------------------------------------------------------- the view

    /* Sets the viewBox from the view: the whole work area at 1x, else a piece of it, never past its
       edges. Everything on the work area keeps its millimetres; handles, hit areas and snaps are
       sized from mmPerPx() or divided by the zoom, so they keep their size on screen. */
    function applyView() {
      view.z = clamp(finite(view.z, 1), 1, ZOOM_MAX);
      if (view.z <= 1 + 1e-9) {
        view.z = 1;
        view.cx = base[0] + base[2] / 2;
        view.cy = base[1] + base[3] / 2;
        svg.setAttribute("viewBox", base.map(n).join(" "));
        return;
      }
      const w = base[2] / view.z;
      const h = base[3] / view.z;
      view.cx = clamp(view.cx, base[0] + w / 2, base[0] + base[2] - w / 2);
      view.cy = clamp(view.cy, base[1] + h / 2, base[1] + base[3] - h / 2);
      svg.setAttribute("viewBox", [view.cx - w / 2, view.cy - h / 2, w, h].map(n).join(" "));
    }

    function tellView() {
      if (!onView) return;
      try {
        onView(view.z);
      } catch (error) {
        // the page's own trouble
      }
    }

    /* Zooms to z, keeping the face point at (the pointer, or the middle of the view) still. */
    function zoomTo(z, at) {
      const before = view.z;
      const next = clamp(z, 1, ZOOM_MAX);
      if (Math.abs(next - before) < 1e-6) return;
      const f = at || { x: view.cx, y: view.cy };
      view.cx = f.x + (view.cx - f.x) * (before / next);
      view.cy = f.y + (view.cy - f.y) * (before / next);
      view.z = next;
      applyView();
      render();
      tellView();
    }

    function clientToFace(x, y) {
      return toFace({ clientX: x, clientY: y });
    }

    /* Millimetres per screen pixel, from the drawn size (the viewBox is fitted, "meet"). */
    function mmPerPx() {
      const r = svg.getBoundingClientRect();
      const vb = svg.viewBox && svg.viewBox.baseVal;
      if (!r.width || !r.height || !vb || !vb.width) return 0.25;
      return 1 / Math.min(r.width / vb.width, r.height / vb.height);
    }
    let drawnWidth = 0;
    let drawnHeight = 0;
    if (root.ResizeObserver) {
      new root.ResizeObserver(() => {
        const r = svg.getBoundingClientRect();
        if ((Math.abs(r.width - drawnWidth) < 1 && Math.abs(r.height - drawnHeight) < 1) || gesture) return;
        drawnWidth = r.width;
        drawnHeight = r.height;
        render(); // handles and hit areas keep their size on screen
      }).observe(svg);
    }

    function hitSize() {
      return Math.max(HIT_MM / view.z, HIT_PX * mmPerPx());
    }

    // --------------------------------------------------------------- drawing the objects

    const nodes = new Map();

    function renderObjects() {
      while (objectLayer.firstChild) objectLayer.removeChild(objectLayer.firstChild);
      nodes.clear();
      const hit = hitSize();
      for (const o of objects) {
        const g = el("g", { transform: placeTransform(o.x, o.y, o.rot), "data-id": o.id }, objectLayer);
        const b = box(o, fonts);
        const hw = Math.max(b.w, hit);
        const hh = Math.max(b.h, hit);
        el("rect", {
          x: n(-hw / 2), y: n(-hh / 2), width: n(hw), height: n(hh),
          fill: "transparent", "data-role": "object",
        }, g);
        const art = el("g", { "pointer-events": "none" }, g);
        if (o.type === "import") art.setAttribute("filter", "url(#" + uid + "-etch)");
        for (const item of geometry(o, fonts, true)) build(item, art, palette.etched);
        nodes.set(o.id, g);
      }
      renderAlerts();
    }

    function renderAlerts() {
      while (alertLayer.firstChild) alertLayer.removeChild(alertLayer.firstChild);
      for (const o of objects) {
        if (o.id === selectedId || !isOutside(o, face, fonts)) continue;
        const b = box(o, fonts);
        const g = el("g", { transform: placeTransform(o.x, o.y, o.rot) }, alertLayer);
        el("rect", {
          x: n(-b.w / 2), y: n(-b.h / 2), width: n(b.w), height: n(b.h),
          fill: COLOURS.danger, "fill-opacity": "0.12", stroke: COLOURS.danger,
          "stroke-width": "1.5", "stroke-dasharray": "5 3", "vector-effect": "non-scaling-stroke",
        }, g);
      }
    }

    function renderSelection() {
      while (selectionLayer.firstChild) selectionLayer.removeChild(selectionLayer.firstChild);
      selectionParts = null;
      const o = find(selectedId);
      if (!o || preview) return;
      const b = box(o, fonts);
      const px = mmPerPx();
      const hit = hitSize() / 2;
      const f0 = selectionFrame(b.w, b.h, px);
      // the knob goes below the box when above it would leave the drawing
      const vb = svg.viewBox && svg.viewBox.baseVal;
      const top = vb && vb.height ? vb.y : -6;
      const reach = f0.hh + f0.gap;
      const side = o.y - reach * Math.cos((o.rot * Math.PI) / 180) - hit < top ? 1 : -1;
      const g = el("g", { transform: placeTransform(o.x, o.y, o.rot), "data-id": o.id }, selectionLayer);
      const frame = el("g", {}, g);
      // the inside of the roomier box moves the object, as the object itself does
      const grab = el("rect", { fill: "transparent", "data-role": "object" }, frame);
      const under = el("rect", {
        fill: "none", stroke: "#000000", "stroke-opacity": "0.35", "stroke-width": "3.5",
        "vector-effect": "non-scaling-stroke", "pointer-events": "none",
      }, frame);
      const outline = el("rect", {
        fill: "none", stroke: COLOURS.select, "stroke-width": "1.5", "stroke-dasharray": "6 4",
        "vector-effect": "non-scaling-stroke", "pointer-events": "none",
      }, frame);
      const stem = el("g", {}, g);
      el("line", {
        x1: "0", y1: "0", x2: "0", y2: n(-side * f0.gap), stroke: "#000000", "stroke-opacity": "0.35",
        "stroke-width": "3.5", "vector-effect": "non-scaling-stroke", "pointer-events": "none",
      }, stem);
      const stemLine = el("line", {
        x1: "0", y1: "0", x2: "0", y2: n(-side * f0.gap), stroke: COLOURS.select, "stroke-width": "1.5",
        "vector-effect": "non-scaling-stroke", "pointer-events": "none",
      }, stem);
      const knob = el("g", { "data-role": "knob", cursor: "grab" }, stem);
      // sized as at 1x on screen, whatever the zoom (px * view.z is the 1x mm per pixel)
      const z = view.z;
      el("circle", { r: n((HIT_PX / 2) * px), fill: "transparent", "data-role": "knob" }, knob);
      el("circle", {
        r: n(Math.max(1.3, 7 * px * z) / z), fill: "#ffffff", stroke: COLOURS.select, "stroke-width": "2",
        "vector-effect": "non-scaling-stroke", "pointer-events": "none",
      }, knob);
      el("path", {
        d: "M-0.7 -0.2 A0.8 0.8 0 1 1 0.2 0.75", fill: "none", stroke: COLOURS.select,
        "stroke-width": "1.5", "vector-effect": "non-scaling-stroke", "pointer-events": "none",
        transform: "scale(" + n(Math.max(1, 5 * px * z) / z) + ")",
      }, knob);
      const handles = [];
      [[-1, -1], [1, -1], [1, 1], [-1, 1]].forEach((sign, i) => {
        const h = el("g", { "data-role": "handle", "data-corner": String(i), cursor: "nwse-resize" }, g);
        if (sign[0] !== sign[1]) h.setAttribute("cursor", "nesw-resize");
        // the hit area reaches outwards: a drag that starts on the object moves it
        const area = handleHit(sign, px);
        el("rect", {
          x: n(area.x), y: n(area.y), width: n(area.width), height: n(area.height),
          fill: "transparent", "data-role": "handle", "data-corner": String(i),
        }, h);
        const size = HANDLE_PX * px;
        el("rect", {
          x: n(-size / 2), y: n(-size / 2), width: n(size), height: n(size), rx: n(size * 0.25),
          fill: "#ffffff", stroke: COLOURS.select, "stroke-width": "2.5",
          "vector-effect": "non-scaling-stroke", "pointer-events": "none",
        }, h);
        handles.push({ g: h, sign });
      });
      selectionParts = { g, frame, rects: [grab, under, outline], outline, stem, stemLine, handles, side, px, b };
      placeSelection(o.x, o.y, o.rot, 1, 1);
      markOutside(isOutside(o, face, fonts));
    }

    function markOutside(outside) {
      if (!selectionParts) return;
      const colour = outside ? COLOURS.danger : COLOURS.select;
      if (selectionParts.outline.getAttribute("stroke") !== colour) {
        selectionParts.outline.setAttribute("stroke", colour);
      }
    }

    /* Moves the selection to a live placement: transform attributes only. */
    function placeSelection(x, y, rot, fx, fy) {
      const s = selectionParts;
      if (!s) return;
      s.g.setAttribute("transform", placeTransform(x, y, rot));
      const f = selectionFrame(s.b.w * fx, s.b.h * fy, s.px);
      for (const r of s.rects) {
        r.setAttribute("x", n(-f.hw));
        r.setAttribute("y", n(-f.hh));
        r.setAttribute("width", n(2 * f.hw));
        r.setAttribute("height", n(2 * f.hh));
      }
      for (const h of s.handles) {
        h.g.setAttribute("transform", "translate(" + n(h.sign[0] * f.hw) + " " + n(h.sign[1] * f.hh) + ")");
      }
      s.stem.setAttribute("transform", "translate(0 " + n(s.side * (f.hh + f.gap)) + ")");
    }

    function placeLive(o, live) {
      const g = nodes.get(o.id);
      if (g) g.setAttribute("transform", placeTransform(live.x, live.y, live.rot, live.fx, live.fy));
      placeSelection(live.x, live.y, live.rot, live.fx, live.fy);
      markOutside(isOutside(o, face, fonts, live));
    }

    /* The guide lines at x and y (null hides one); onSnap only when a new snap starts. */
    let shownX = null;
    let shownY = null;
    function showGuides(x, y) {
      let snapped = false;
      for (const [line, at, was, a, b] of [[guideX, x, shownX, "x1", "x2"], [guideY, y, shownY, "y1", "y2"]]) {
        if (!line) continue;
        const value = at === null || at === undefined || at === false ? null : at;
        if (value === was) continue;
        if (value === null) {
          line.setAttribute("display", "none");
        } else {
          line.setAttribute(a, n(value));
          line.setAttribute(b, n(value));
          line.setAttribute("display", "inline");
          snapped = true;
        }
      }
      shownX = x === false || x === undefined ? null : x;
      shownY = y === false || y === undefined ? null : y;
      if (snapped && onSnap) {
        try {
          onSnap();
        } catch (error) {
          // the page's own trouble; the drag goes on
        }
      }
    }

    function render() {
      renderGrid();
      renderObjects();
      renderSelection();
    }

    /* The grid: a line every GRID_MM mm over the work area, a stronger one and a small label every
       two, along the top and the left; the labels keep their size on screen. */
    function renderGrid() {
      while (gridLayer.firstChild) gridLayer.removeChild(gridLayer.firstChild);
      if (!grid) return;
      const W = face.width_mm;
      const H = face.height_mm;
      const px = mmPerPx();
      // the labels sit just off the work area, or at the edge of the view when zoomed past it
      const vb = svg.viewBox.baseVal;
      const topY = Math.max(-2.5 * px, vb.y + 11 * px);
      const leftX = Math.max(-3 * px, vb.x + 18 * px);
      const line = (x1, y1, x2, y2, major) =>
        el("line", {
          x1: n(x1), y1: n(y1), x2: n(x2), y2: n(y2), stroke: palette.dark,
          "stroke-opacity": major ? "0.75" : "0.4", "stroke-width": major ? "1" : "0.6",
          "vector-effect": "non-scaling-stroke",
        }, gridLayer);
      const label = (x, y, text, anchor) => {
        const t = el("text", {
          x: n(x), y: n(y), "font-size": n(10 * px), "text-anchor": anchor, class: "laser-grid-label",
        }, gridLayer);
        t.textContent = text;
      };
      for (let v = GRID_MM, i = 1; v < W - 1e-6; v += GRID_MM, i++) {
        line(v, 0, v, H, i % 2 === 0);
        if (i % 2 === 0) label(v, topY, String(Math.round(v)), "middle");
      }
      for (let v = GRID_MM, i = 1; v < H - 1e-6; v += GRID_MM, i++) {
        line(0, v, W, v, i % 2 === 0);
        if (i % 2 === 0) label(leftX, v + 3.5 * px, String(Math.round(v)), "end");
      }
    }

    // ------------------------------------------------------------------ state and history

    function find(id) {
      return objects.find((o) => o.id === id) || null;
    }

    function snapshot() {
      return JSON.stringify({ objects, selectedId });
    }

    function restore(text) {
      const s = JSON.parse(text);
      objects = s.objects;
      selectedId = s.selectedId;
    }

    function outsideCount() {
      return objects.filter((o) => isOutside(o, face, fonts)).length;
    }

    function selectedInfo() {
      const o = find(selectedId);
      if (!o) return null;
      const b = box(o, fonts);
      return Object.assign(copy(o), { w: b.w, h: b.h, outside: isOutside(o, face, fonts) });
    }

    function state() {
      return {
        count: objects.length,
        empty: objects.length === 0,
        selected: selectedInfo(),
        canUndo: undoStack.length > 0,
        canRedo: redoStack.length > 0,
        outside: outsideCount(),
        tool,
        preview: preview !== null,
      };
    }

    let saveFailed = false;
    function save() {
      if (!storageKey) return;
      try {
        root.localStorage.setItem(storageKey, JSON.stringify(design()));
        saveFailed = false;
      } catch (error) {
        // a private window or full storage: the design lives on in the page; said once
        if (!saveFailed) {
          saveFailed = true;
          tell("This browser cannot keep the design, so a reload would lose it. Save it in Designs to keep it on the Pi.");
        }
      }
    }

    let ready = false; // no onChange until create() has returned the editor
    function notify() {
      if (ready) onChange(state());
    }

    /* Runs one edit as one undo step. Any edit leaves the preview. Edits that carry the same
       merge key one after another (typing in one field, one slider drag) share one step. */
    let lastMerge = null;
    function change(fn, merge) {
      const before = snapshot();
      batching += 1;
      let result;
      try {
        result = fn();
      } finally {
        batching -= 1;
      }
      if (batching > 0) return result;
      finish(before, merge);
      return result;
    }

    function finish(before, merge) {
      if (snapshot() !== before) {
        if (!(merge && merge === lastMerge && undoStack.length)) undoStack.push(before);
        lastMerge = merge || null;
        redoStack = [];
        // 100 steps, but not 100 copies of a large import: a phone would run out of memory
        while (undoStack.length > HISTORY || (undoStack.length > 1 && historyChars() > HISTORY_CHARS)) {
          undoStack.shift();
        }
        leavePreview();
        render();
        save();
      } else {
        renderSelection();
      }
      notify();
    }

    function historyChars() {
      let total = 0;
      for (const s of undoStack) total += s.length;
      for (const s of redoStack) total += s.length;
      return total;
    }

    function batch(fn) {
      if (batching > 0) return fn();
      batchBefore = snapshot();
      batching += 1;
      let result;
      try {
        result = fn();
      } finally {
        batching -= 1;
      }
      finish(batchBefore);
      return result;
    }

    function select(id) {
      if (selectedId === id) return;
      selectedId = id;
      render();
      notify();
    }

    function insert(raw, selectIt) {
      if (objects.length >= MAX_OBJECTS) {
        tell("The work area holds at most " + MAX_OBJECTS + " things: delete some first.");
        return null;
      }
      const o = normalise(raw, fonts);
      o.id = newId(new Set(objects.map((x) => x.id)));
      return change(() => {
        objects.push(o);
        if (selectIt) selectedId = o.id;
        else if (selectIt === false) selectedId = null;
        return copy(o);
      });
    }

    function centreOfFace() {
      return { x: face.width_mm / 2, y: face.height_mm / 2 };
    }

    /* Picks a clean insertion spot: exact centre when free, otherwise stepped vertically
       (centered, so a second text line lands neatly below the first) or offset inside the
       engrave window so newly added items never land blindly on top of existing ones. */
    function nextInsertPoint(halfW, halfH) {
      const c = centreOfFace();
      const win = face.window_mm || [0, 0, face.width_mm, face.height_mm];
      const pad = 1.5;
      const minX = Math.min(c.x, win[0] + (halfW || 0) + pad);
      const maxX = Math.max(c.x, win[2] - (halfW || 0) - pad);
      const minY = Math.min(c.y, win[1] + (halfH || 0) + pad);
      const maxY = Math.max(c.y, win[3] - (halfH || 0) - pad);
      const stepY = Math.max(9, Math.ceil((halfH || 4) * 2 + 2.5));
      const minDistY = Math.max(6, (halfH || 4) * 1.4);
      const isFree = (x, y) =>
        !objects.some(
          (o) =>
            (Math.abs(o.x - x) < 4 && Math.abs(o.y - y) < minDistY) ||
            Math.hypot(o.x - x, o.y - y) < 4.5,
        );
      const inWindow = (x, y) => x >= minX && x <= maxX && y >= minY && y <= maxY;

      if (isFree(c.x, c.y)) return c;
      for (let k = 1; k <= 6; k += 1) {
        for (const sign of [1, -1]) {
          const y = c.y + sign * k * stepY;
          if (inWindow(c.x, y) && isFree(c.x, y)) return { x: c.x, y: Number(y.toFixed(2)) };
        }
      }
      for (let k = 1; k <= 8; k += 1) {
        const dx = ((k % 4) - 1.5) * 8;
        const dy = (Math.floor((k - 1) / 4) * 2 - 1) * 8;
        const x = Math.min(maxX, Math.max(minX, c.x + dx));
        const y = Math.min(maxY, Math.max(minY, c.y + dy));
        if (isFree(x, y)) return { x: Number(x.toFixed(2)), y: Number(y.toFixed(2)) };
      }
      return c;
    }

    // ----------------------------------------------------------------------- the preview

    let previewParts = null;

    function leavePreview() {
      if (preview === null) return;
      preview = null;
      while (previewLayer.firstChild) previewLayer.removeChild(previewLayer.firstChild);
      previewParts = null;
      objectLayer.removeAttribute("display");
      alertLayer.removeAttribute("display");
    }

    function showPreview(paths) {
      if (!paths) {
        const was = preview !== null;
        leavePreview();
        renderSelection();
        if (was) notify();
        return;
      }
      leavePreview();
      preview = paths.map((p) => ({ d: String(p.d), fill_rule: p.fill_rule === "evenodd" ? "evenodd" : "nonzero" }));
      objectLayer.setAttribute("display", "none");
      alertLayer.setAttribute("display", "none");
      renderSelection();
      const clipId = uid + "-burn";
      const bandId = uid + "-band";
      const clip = el("clipPath", { id: clipId }, previewLayer);
      // a clipPath holds shapes only, so each rect carries the 45-degree turn itself
      const front = el("rect", { x: "-1000", y: "-1000", width: "1000", height: "2000" }, clip);
      const band = el("clipPath", { id: bandId }, previewLayer);
      const glowRect = el("rect", { x: "-2.4", y: "-1000", width: "2.4", height: "2000" }, band);
      const paint = (parent, colour, opacity) => {
        for (const p of preview) {
          el("path", { d: p.d, "fill-rule": p.fill_rule, fill: colour, "fill-opacity": opacity }, parent);
        }
      };
      const faint = el("g", {}, previewLayer);
      paint(faint, palette.etched, "0.3");
      const burnt = el("g", {}, previewLayer);
      paint(burnt, palette.etched, "1");
      const glow = el("g", { "clip-path": "url(#" + bandId + ")", display: "none" }, previewLayer);
      paint(glow, COLOURS.glow, "1");
      let range = [0, (face.width_mm + face.height_mm) / Math.SQRT2];
      try {
        const bb = burnt.getBBox();
        if (bb.width || bb.height) {
          range = [(bb.x + bb.y) / Math.SQRT2, (bb.x + bb.width + bb.y + bb.height) / Math.SQRT2];
        }
      } catch (error) {
        // not laid out yet: sweep the whole face
      }
      previewParts = { faint, burnt, glow, front, glowRect, clipId, range };
      setBurnProgress(null);
      notify();
    }

    function setBurnProgress(p) {
      const s = previewParts;
      if (!s) return;
      if (p === null || p === undefined) {
        s.burnt.removeAttribute("clip-path");
        s.faint.setAttribute("display", "none");
        s.glow.setAttribute("display", "none");
        return;
      }
      const t = clamp(Number(p) || 0, 0, 1);
      const u = s.range[0] - 0.5 + (s.range[1] - s.range[0] + 1) * t;
      s.burnt.setAttribute("clip-path", "url(#" + s.clipId + ")");
      s.faint.removeAttribute("display");
      s.glow.setAttribute("display", t > 0 && t < 1 ? "inline" : "none");
      s.front.setAttribute("transform", "rotate(45) translate(" + n(u) + " 0)");
      s.glowRect.setAttribute("transform", "rotate(45) translate(" + n(u) + " 0)");
    }

    // ---------------------------------------------------------------------- the pointer

    function toFace(e) {
      const ctm = svg.getScreenCTM();
      if (!ctm) return { x: 0, y: 0 };
      const p = svg.createSVGPoint();
      p.x = e.clientX;
      p.y = e.clientY;
      const q = p.matrixTransform(ctm.inverse());
      return { x: q.x, y: q.y };
    }

    function local(o, p, live) {
      const a = (-(live ? live.rot : o.rot) * Math.PI) / 180;
      const dx = p.x - (live ? live.x : o.x);
      const dy = p.y - (live ? live.y : o.y);
      return { x: dx * Math.cos(a) - dy * Math.sin(a), y: dx * Math.sin(a) + dy * Math.cos(a) };
    }

    function roleOf(target) {
      let t = target;
      while (t && t !== svg) {
        if (t.getAttribute && t.getAttribute("data-role")) {
          const g = t.closest ? t.closest("[data-id]") : null;
          return {
            role: t.getAttribute("data-role"),
            corner: Number(t.getAttribute("data-corner")),
            id: g ? g.getAttribute("data-id") : null,
          };
        }
        t = t.parentNode;
      }
      return { role: null };
    }

    function capture(e) {
      try {
        svg.setPointerCapture(e.pointerId);
      } catch (error) {
        // a synthetic pointer cannot be captured; the events still arrive
      }
    }

    function onDown(e) {
      if (e.button !== undefined && e.button > 0) return;
      if (preview) {
        showPreview(null);
        return;
      }
      try {
        svg.focus({ preventScroll: true });
      } catch (error) {
        svg.focus();
      }
      e.preventDefault();
      capture(e);
      const p = toFace(e);
      pointers.set(e.pointerId, p);
      screen.set(e.pointerId, { x: e.clientX, y: e.clientY });
      const o = find(selectedId);
      // two fingers that start on the empty work area zoom the view
      // a second finger while drawing: a pinch, never a stroke; the stroke begun is dropped
      if (pointers.size === 2 && gesture && gesture.kind === "draw") {
        if (gesture.path) inkLayer.removeChild(gesture.path);
        startViewPinch();
        return;
      }
      if (pointers.size === 2 && gesture && (gesture.kind === "pan" || gesture.kind === "viewpinch")) {
        startViewPinch();
        return;
      }
      if (pointers.size === 2 && o && (!gesture || gesture.kind !== "draw")) {
        startPinch(o);
        return;
      }
      if (pointers.size > 1) return;
      const hit = roleOf(e.target);
      // a text with no ink (empty, or only letters the style lacks) has a box of nothing: its
      // corners sit on its centre, and sizing from there would jump to the largest size
      const flat = o && o.type === "text" && box(o, fonts).w < 0.05 && box(o, fonts).h < 0.05;
      if (hit.role === "handle" && o && flat) {
        gesture = { kind: "move", id: o.id, from: p, live: liveOf(o), at: Date.now() };
      } else if (hit.role === "handle" && o) {
        gesture = { kind: "size", id: o.id, corner: hit.corner, start: local(o, p), live: liveOf(o) };
      } else if (hit.role === "knob" && o) {
        gesture = { kind: "turn", id: o.id, live: liveOf(o), from: [p.x - o.x, p.y - o.y] };
      } else if (tool === "draw") {
        gesture = { kind: "draw", points: [[p.x, p.y]], path: null };
      } else if (hit.role === "object" && hit.id) {
        select(hit.id);
        const picked = find(hit.id);
        gesture = { kind: "move", id: picked.id, from: p, live: liveOf(picked), at: Date.now() };
      } else {
        select(null);
        // the empty work area: a drag pans the view while zoomed, a second finger zooms it
        gesture = { kind: "pan", start: { x: e.clientX, y: e.clientY }, from: { x: view.cx, y: view.cy } };
      }
    }

    function startViewPinch() {
      const [a, b] = Array.from(screen.values());
      const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      gesture = {
        kind: "viewpinch",
        z: view.z,
        dist: Math.max(10, Math.hypot(b.x - a.x, b.y - a.y)),
        at: clientToFace(mid.x, mid.y),
      };
    }

    function movePan(e) {
      const g = gesture;
      if (view.z <= 1) return;
      const px = mmPerPx();
      view.cx = g.from.x - (e.clientX - g.start.x) * px;
      view.cy = g.from.y - (e.clientY - g.start.y) * px;
      applyView();
      if (grid) renderGrid();
    }

    function moveViewPinch() {
      const [a, b] = Array.from(screen.values());
      const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      view.z = clamp(gesture.z * (Math.hypot(b.x - a.x, b.y - a.y) / gesture.dist), 1, ZOOM_MAX);
      applyView();
      // the face point that was under the fingers stays under them
      const now = clientToFace(mid.x, mid.y);
      view.cx += gesture.at.x - now.x;
      view.cy += gesture.at.y - now.y;
      applyView();
      if (grid) renderGrid();
    }

    function liveOf(o) {
      return { x: o.x, y: o.y, rot: o.rot, fx: 1, fy: 1, base: { x: o.x, y: o.y, rot: o.rot } };
    }

    function startPinch(o) {
      const [a, b] = Array.from(pointers.values());
      const live = gesture && gesture.live && gesture.id === o.id ? gesture.live : liveOf(o);
      gesture = {
        kind: "pinch",
        id: o.id,
        live,
        from: { x: live.x, y: live.y, rot: live.rot, f: live.fx },
        mid: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 },
        dist: Math.max(0.5, Math.hypot(b.x - a.x, b.y - a.y)),
        angle: (Math.atan2(b.y - a.y, b.x - a.x) * 180) / Math.PI,
      };
      if (gesture.live.fx !== gesture.live.fy) gesture.live.fy = gesture.live.fx;
    }

    /* Snaps a moving object's box to the lines worked out at the start of the drag. */
    function snapMove(o, live, free) {
      if (free || !o) {
        showGuides(null, null);
        return;
      }
      if (!gesture.snap) gesture.snap = snapCandidates(objects, o.id, face, fonts);
      const r = snap(extent(corners(o, fonts, live)), gesture.snap, SNAP_MM / view.z);
      if (grid) {
        const at = snapGrid(live.x, live.y, r);
        live.x = at.x;
        live.y = at.y;
      } else {
        live.x += r.dx;
        live.y += r.dy;
      }
      showGuides(r.gx, r.gy);
    }

    function snapTurn(rot, free) {
      if (free) return turn(rot);
      const nearest = Math.round(rot / TURN_STEP) * TURN_STEP;
      return turn(Math.abs(rot - nearest) <= TURN_SNAP ? nearest : rot);
    }

    function onMove(e) {
      if (!pointers.has(e.pointerId)) return;
      const p = toFace(e);
      pointers.set(e.pointerId, p);
      screen.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (!gesture) return;
      e.preventDefault();
      if (gesture.kind === "pan") {
        if (pointers.size === 1) movePan(e);
        return;
      }
      if (gesture.kind === "viewpinch") {
        if (screen.size >= 2) moveViewPinch();
        return;
      }
      if (gesture.kind === "draw") {
        const last = gesture.points[gesture.points.length - 1];
        if (Math.hypot(p.x - last[0], p.y - last[1]) < 0.25 / view.z) return;
        gesture.points.push([p.x, p.y]);
        if (!gesture.path) {
          gesture.path = el("path", {
            fill: "none", stroke: palette.etched, "stroke-width": n(pen),
            "stroke-linecap": "round", "stroke-linejoin": "round",
          }, inkLayer);
        }
        gesture.path.setAttribute("d", drawD(gesture.points));
        return;
      }
      const o = find(gesture.id);
      if (!o) {
        gesture = null;
        showGuides(null, null);
        return;
      }
      const live = gesture.live;
      const free = e.altKey;
      if (gesture.kind === "move") {
        live.x = live.base.x + p.x - gesture.from.x;
        live.y = live.base.y + p.y - gesture.from.y;
        snapMove(o, live, free);
        placeLive(o, live);
      } else if (gesture.kind === "size") {
        const q = local(o, p, live);
        const b = box(o, fonts);
        const min = 0.5;
        // a corner sizes evenly; Shift frees a shape's width and height from each other
        if (uniform(o) || !e.shiftKey || o.kind === "line") {
          const f = Math.hypot(q.x, q.y) / Math.max(0.01, Math.hypot(gesture.start.x, gesture.start.y));
          live.fx = Math.max(min / Math.max(b.w, 0.01), f);
          live.fy = o.kind === "line" ? 1 : live.fx;
        } else {
          live.fx = Math.max(min / b.w, Math.abs(q.x) / Math.max(0.01, Math.abs(gesture.start.x)));
          live.fy = Math.max(min / b.h, Math.abs(q.y) / Math.max(0.01, Math.abs(gesture.start.y)));
        }
        placeLive(o, live);
      } else if (gesture.kind === "turn") {
        // by the pointer's change of angle round the centre: the knob may be above or below
        live.rot = snapTurn(knobTurn(live.base.rot, gesture.from, [p.x - live.x, p.y - live.y]), free);
        placeLive(o, live);
      } else if (gesture.kind === "pinch" && pointers.size >= 2) {
        const [a, b] = Array.from(pointers.values());
        const dist = Math.max(0.5, Math.hypot(b.x - a.x, b.y - a.y));
        const angle = (Math.atan2(b.y - a.y, b.x - a.x) * 180) / Math.PI;
        const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
        live.fx = live.fy = Math.max(0.05, gesture.from.f * (dist / gesture.dist));
        live.rot = snapTurn(gesture.from.rot + angle - gesture.angle, free);
        live.x = gesture.from.x + mid.x - gesture.mid.x;
        live.y = gesture.from.y + mid.y - gesture.mid.y;
        snapMove(o, live, free);
        placeLive(o, live);
      }
    }

    function onUp(e) {
      if (!pointers.has(e.pointerId)) return;
      pointers.delete(e.pointerId);
      screen.delete(e.pointerId);
      const g = gesture;
      if (!g) return;
      if (g.kind === "pan" || g.kind === "viewpinch") {
        if (pointers.size === 1) {
          // one finger lifted: the other pans on from where it is
          const rest = Array.from(screen.values())[0];
          gesture = { kind: "pan", start: { x: rest.x, y: rest.y }, from: { x: view.cx, y: view.cy } };
        } else if (pointers.size === 0) {
          gesture = null;
        }
        if (g.kind === "viewpinch") {
          render(); // handles and hit areas take their size at the new zoom
          tellView();
        }
        return;
      }
      if (e.type === "pointercancel") {
        if (g.kind === "draw" && g.path) inkLayer.removeChild(g.path);
        gesture = null;
        showGuides(null, null);
        render();
        return;
      }
      if (g.kind === "pinch" && pointers.size === 1) {
        // one finger lifted: keep what the pinch did, carry on moving with the other
        commitLive(g);
        const o = find(g.id);
        const rest = Array.from(pointers.values())[0];
        gesture = o ? { kind: "move", id: o.id, from: rest, live: liveOf(o) } : null;
        return;
      }
      if (pointers.size > 0) return;
      gesture = null;
      showGuides(null, null);
      if (g.kind === "draw") {
        if (g.path) inkLayer.removeChild(g.path);
        finishStroke(g.points);
        return;
      }
      commitLive(g);
      if (g.kind === "move") noteTap(g, toFace(e));
    }

    /* Two short taps on the same object, close in time and place: a double tap. Told on the
       second lift, as a phone lets the page focus a field (and open its keyboard) only then. */
    let lastTap = null;
    function noteTap(g, p) {
      const still = Math.hypot(p.x - g.from.x, p.y - g.from.y) < 2 / view.z && Date.now() - g.at < 350;
      if (!still) {
        lastTap = null;
        return;
      }
      const now = Date.now();
      const again = lastTap && lastTap.id === g.id && now - lastTap.at < 450;
      lastTap = again ? null : { id: g.id, at: now };
      if (again && onDoubleTap) onDoubleTap(g.id);
    }

    function commitLive(g) {
      const o = find(g.id);
      if (!o || !g.live) return;
      const live = g.live;
      const moved =
        live.x !== o.x || live.y !== o.y || live.rot !== o.rot || live.fx !== 1 || live.fy !== 1;
      if (!moved) return;
      change(() => {
        const i = objects.indexOf(o);
        let next = live.fx !== 1 || live.fy !== 1 ? resized(o, live.fx, live.fy, fonts) : copy(o);
        next = Object.assign(next, { id: o.id, x: live.x, y: live.y, rot: turn(live.rot) });
        objects[i] = next;
      });
    }

    function finishStroke(points) {
      const xs = points.map((p) => p[0]);
      const ys = points.map((p) => p[1]);
      const cx = (Math.min(...xs) + Math.max(...xs)) / 2;
      const cy = (Math.min(...ys) + Math.max(...ys)) / 2;
      const rel = points.map((p) => [Math.round((p[0] - cx) * 1000) / 1000, Math.round((p[1] - cy) * 1000) / 1000]);
      insert({ type: "draw", x: cx, y: cy, rot: 0, scale: 1, pen, points: rel }, false);
    }

    // --------------------------------------------------------------------------- keys

    function onKey(e) {
      const ctrl = e.ctrlKey || e.metaKey;
      const key = e.key;
      if (ctrl && (key === "z" || key === "Z")) {
        if (e.shiftKey) redo();
        else undo();
      } else if (ctrl && (key === "y" || key === "Y")) {
        redo();
      } else if (ctrl && (key === "d" || key === "D")) {
        duplicate();
      } else if (key === "Delete" || key === "Backspace") {
        remove();
      } else if (key === "Escape") {
        select(null);
      } else if (key.startsWith("Arrow") && find(selectedId)) {
        const step = e.shiftKey ? 1 : 0.1;
        const o = find(selectedId);
        const dx = key === "ArrowLeft" ? -step : key === "ArrowRight" ? step : 0;
        const dy = key === "ArrowUp" ? -step : key === "ArrowDown" ? step : 0;
        update({ x: Math.round((o.x + dx) * 1000) / 1000, y: Math.round((o.y + dy) * 1000) / 1000 });
      } else if (key.startsWith("Arrow") && view.z > 1) {
        // nothing selected and zoomed in: the arrows pan the view, a tenth of it (Shift: half)
        const f = e.shiftKey ? 0.5 : 0.1;
        view.cx += (key === "ArrowLeft" ? -1 : key === "ArrowRight" ? 1 : 0) * (base[2] / view.z) * f;
        view.cy += (key === "ArrowUp" ? -1 : key === "ArrowDown" ? 1 : 0) * (base[3] / view.z) * f;
        applyView();
        if (grid) renderGrid();
      } else {
        return;
      }
      e.preventDefault();
    }

    svg.addEventListener("pointerdown", onDown);
    svg.addEventListener("pointermove", onMove);
    svg.addEventListener("pointerup", onUp);
    svg.addEventListener("pointercancel", onUp);
    svg.addEventListener("keydown", onKey);
    // Ctrl and the wheel (a trackpad's pinch comes the same way) zoom about the pointer
    svg.addEventListener(
      "wheel",
      (e) => {
        if (!e.ctrlKey) return;
        e.preventDefault();
        zoomTo(view.z * Math.exp(-clamp(e.deltaY, -100, 100) * 0.01), toFace(e));
      },
      { passive: false }
    );

    // ---------------------------------------------------------------------- the methods

    function update(props, how) {
      const o = find(selectedId);
      if (!o || !props) return null;
      const merge = how && how.merge ? String(how.merge) + "\u0000" + o.id : null;
      return change(() => {
        let next = copy(o);
        const p = Object.assign({}, props);
        delete p.id;
        delete p.type;
        if ((p.w !== undefined || p.h !== undefined) && o.type !== "shape") {
          const b = box(o, fonts);
          const f = p.w !== undefined ? p.w / Math.max(b.w, 0.01) : p.h / Math.max(b.h, 0.01);
          if (isFinite(f) && f > 0) next = resized(next, f, f, fonts);
          delete p.w;
          delete p.h;
        }
        Object.assign(next, p);
        next = normalise(next, fonts);
        next.id = o.id;
        objects[objects.indexOf(o)] = next;
        return copy(next);
      }, merge);
    }

    function remove() {
      const o = find(selectedId);
      if (!o) return;
      change(() => {
        objects = objects.filter((x) => x !== o);
        selectedId = null;
      });
    }

    function duplicate() {
      const o = find(selectedId);
      if (!o) return null;
      return insert(Object.assign(copy(o), { x: o.x + 2, y: o.y + 2 }), true);
    }

    function restack(front) {
      const o = find(selectedId);
      if (!o) return;
      change(() => {
        objects = objects.filter((x) => x !== o);
        if (front) objects.push(o);
        else objects.unshift(o);
      });
    }

    /* Moves an object, selected or not, one place nearer the front (by 1) or the back (by -1). */
    function moveLayer(id, by) {
      const i = objects.findIndex((o) => o.id === id);
      const j = i + (by > 0 ? 1 : -1);
      if (i < 0 || j < 0 || j >= objects.length) return;
      change(() => {
        const list = objects.slice();
        [list[i], list[j]] = [list[j], list[i]];
        objects = list;
      });
    }

    function removeObject(id) {
      if (!find(id)) return;
      change(() => {
        objects = objects.filter((o) => o.id !== id);
        if (selectedId === id) selectedId = null;
      });
    }

    function centre(axis) {
      const c = centreOfFace();
      if (axis === "x") return update({ x: c.x });
      if (axis === "y") return update({ y: c.y });
      return update({ x: c.x, y: c.y });
    }

    function undo() {
      if (!undoStack.length) return;
      lastMerge = null;
      redoStack.push(snapshot());
      restore(undoStack.pop());
      leavePreview();
      render();
      save();
      notify();
    }

    function redo() {
      if (!redoStack.length) return;
      lastMerge = null;
      undoStack.push(snapshot());
      restore(redoStack.pop());
      leavePreview();
      render();
      save();
      notify();
    }

    function design() {
      return { version: 1, objects: copy(objects) };
    }

    /* Puts a design read from elsewhere on the work area, in place of what is there, and clears
       Undo. Returns validate()'s {kept, dropped, damaged, stamps, fonts} so the page can say
       what happened. */
    function load(value) {
      const checked = validate(value, fonts);
      objects = fitObjectsToFace(checked.objects, face, fonts).objects;
      selectedId = null;
      undoStack = [];
      redoStack = [];
      leavePreview();
      // a design opened shows whole: a zoomed view could leave it off the screen
      const zoomed = view.z > 1;
      view.z = 1;
      applyView();
      render();
      save();
      notify();
      if (zoomed) tellView();
      return {
        kept: objects.length, dropped: checked.dropped, damaged: checked.damaged,
        stamps: checked.stamps, fonts: checked.fonts,
      };
    }

    function addImport(found) {
      const fitIn = face.window_mm || [0, 0, face.width_mm, face.height_mm];
      let w = found.width_mm;
      let h = found.height_mm;
      const room = Math.min(((fitIn[2] - fitIn[0]) * 0.9) / w, ((fitIn[3] - fitIn[1]) * 0.9) / h, 1);
      w *= room;
      h *= room;
      const c = nextInsertPoint(w / 2, h / 2);
      return insert(
        {
          type: "import", x: c.x, y: c.y, rot: 0, w, h,
          upload_id: found.upload_id, name: found.name,
          svg: prepareImport(found.text, found.width_mm, found.height_mm),
          colours: (found.default_colours || found.colours || []).slice(),
          found_colours: (found.colours || []).slice(),
        },
        true
      );
    }

    function loadFromStorage(key) {
      if (!key) return;
      let kept = null;
      try {
        kept = root.localStorage.getItem(key);
      } catch (error) {
        // storage is blocked: the design lives in the page only
      }
      if (!kept) return;
      let parsed;
      let result = { kept: 0, dropped: 0, damaged: true };
      try {
        parsed = JSON.parse(kept);
      } catch (error) {
        parsed = undefined;
      }
      if (parsed !== undefined) result = load(parsed);
      if (result.damaged) {
        tell("The design kept in this browser could not be read, so the work area starts empty.");
      } else {
        const notes = loadNotes(result);
        if (result.dropped) {
          notes.unshift(
            result.dropped === 1
              ? "One thing of the design kept in this browser could not be read, so it was left out."
              : result.dropped + " things of the design kept in this browser could not be read, so they were left out."
          );
        }
        if (notes.length) tell(notes.join(" "));
      }
    }

    function openStorage(nextKey) {
      storageKey = nextKey || null;
      if (storageKey) loadFromStorage(storageKey);
    }

    function setStorageKey(nextKey) {
      storageKey = nextKey || null;
      if (storageKey) save();
    }

    function bringInside() {
      const outsideIds = objects.filter((o) => isOutside(o, face, fonts)).map((o) => o.id);
      if (!outsideIds.length) return 0;
      const targetSet = new Set(outsideIds);
      change(() => {
        objects = objects.map((o) => (targetSet.has(o.id) ? fitInsideFace(o, face, fonts) : o));
        if (outsideIds.length === 1) selectedId = outsideIds[0];
      });
      return outsideIds.length;
    }

    drawPart();
    if (storageKey) loadFromStorage(storageKey);
    render();

    ready = true;
    const editor = {
      setFace(value) {
        const prevKey = JSON.stringify(face);
        face = Object.assign({}, face, value);
        if (JSON.stringify(face) !== prevKey) {
          leavePreview();
          const zoomed = view.z > 1;
          view.z = 1;
          const fitted = fitObjectsToFace(objects, face, fonts);
          objects = fitted.objects;
          if (fitted.moved > 0) {
            undoStack = [];
            redoStack = [];
            save();
          }
          drawPart();
          render();
          notify();
          if (zoomed) tellView();
          return;
        }
        drawPart();
        render();
        notify();
      },
      setPalette(value) {
        palette = Object.assign({}, palette, value);
        drawPart();
        render();
        if (preview) showPreview(preview);
      },
      addText() {
        const c = nextInsertPoint(18, 4.5);
        return insert({ type: "text", x: c.x, y: c.y, rot: 0, text: "Your text", font: fonts[TEXT_FONT] ? TEXT_FONT : DEFAULT_FONT, size: 8 }, true);
      },
      addShape(kind) {
        const sizes = {
          rect: [30, 15], round: [30, 15], ellipse: [24, 16], line: [30, 0.8], triangle: [20, 18],
          star: [20, 19], heart: [20, 18], hexagon: [20, 17.3],
        };
        const k = SHAPES.includes(kind) ? kind : "rect";
        const c = nextInsertPoint(sizes[k][0] / 2, sizes[k][1] / 2);
        return insert(
          { type: "shape", x: c.x, y: c.y, rot: 0, kind: k, w: sizes[k][0], h: sizes[k][1], filled: k !== "line", stroke: 0.8 },
          true
        );
      },
      addStamp(id) {
        const c = nextInsertPoint(8, 8);
        return insert({ type: "stamp", x: c.x, y: c.y, rot: 0, stamp: id, size: 16 }, true);
      },
      addImport,
      add(object) {
        return insert(object, false);
      },
      batch,
      zoomIn: () => zoomTo(view.z * ZOOM_STEP),
      zoomOut: () => zoomTo(view.z / ZOOM_STEP),
      fit: () => zoomTo(1),
      zoom: () => view.z,
      /* Draws everything again: after the fonts the editor was given have arrived late. */
      refresh() {
        render();
        notify();
      },
      setGrid(on) {
        grid = Boolean(on);
        renderGrid();
      },
      grid: () => grid,
      setTool(value) {
        tool = value === "draw" ? "draw" : "select";
        svg.classList.toggle("laser-editor-draw", tool === "draw");
        notify();
      },
      setPen(mm) {
        pen = clamp(finite(mm, 0.8), LIMITS.pen[0], LIMITS.pen[1]);
        return pen;
      },
      select(id) {
        select(find(id) ? id : null);
      },
      selected: selectedInfo,
      update,
      remove,
      duplicate,
      toFront: () => restack(true),
      toBack: () => restack(false),
      layers: () => copy(objects).reverse(), // front first
      moveLayer,
      removeObject,
      centre,
      /* Lines the selected object up with the engrave area (see alignTo). */
      align(where) {
        const o = find(selectedId);
        if (!o || !ALIGNS_TO.includes(where)) return null;
        return update(alignTo(o, face, fonts, where));
      },
      /* Mirrors the selected object as it is seen on the work area: "x" left to right, "y" top to
         bottom. In the object's own frame that is its mirror flag, and its turn the other way. */
      flip(axis) {
        const o = find(selectedId);
        if (!o) return null;
        const key = axis === "y" ? "flipY" : "flipX";
        return update({ [key]: !o[key], rot: turn(-o.rot) });
      },
      turnBy(by) {
        const o = find(selectedId);
        return o ? update({ rot: turnStep(o.rot, by) }) : null;
      },
      undo,
      redo,
      clear() {
        change(() => {
          objects = [];
          selectedId = null;
        });
      },
      design,
      load,
      openStorage,
      setStorageKey,
      bringInside,
      toSVG: () => compose(design(), face, fonts),
      colours: () => colours(design()),
      showPreview,
      setBurnProgress,
      state,
    };
    return editor;
  }

  /* Draws one object, alone and fitted, inside a small <svg> (the tiles of the page's sheets). */
  function thumbnail(svg, object, fonts, paint) {
    const o = normalise(object, fonts);
    const b = box(o, fonts);
    const side = Math.max(b.w, b.h, 1) * 1.12;
    svg.setAttribute("viewBox", [-side / 2, -side / 2, side, side].map(n).join(" "));
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    const g = el("g", { transform: o.rot ? "rotate(" + n(o.rot) + ")" : "" }, svg);
    for (const item of geometry(o, fonts, true)) build(item, g, paint || "currentColor");
    return svg;
  }

  const LaserEditor = {
    thumbnail,
    compose,
    colours,
    create,
    prepareImport,
    box,
    isOutside,
    snapCandidates,
    snap,
    selectionFrame,
    handleHit,
    knobTurn,
    turnStep,
    coverage,
    roughSeconds,
    alignTo,
    fitInsideFace,
    fitObjectsToFace,
    snapGrid,
    GRID_MM,
    ZOOM_MAX,
    validate,
    loadNotes,
    installFonts,
    fontsOf,
    DEFAULT_FONT,
    asciiLabel,
    SHAPES,
    LIMITS,
    MAX_OBJECTS,
  };
  root.LaserEditor = LaserEditor;
  if (typeof module === "object" && module.exports) module.exports = LaserEditor;
})(typeof window !== "undefined" ? window : globalThis);
