// Visual 2-axis Test Grid builder for the ComMarker B4 web UI.
// Plain JavaScript, no HTML strings, no eval, no inline style attributes.
"use strict";

window.LaserTestGrid = (() => {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const HIGH_DOSE_WARN = 1.5;

  const AXES = [
    ["speed_mm_s", "Speed (mm/s)"],
    ["power_pct", "Power (%)"],
    ["frequency_khz", "Frequency (kHz)"],
    ["line_spacing_mm", "Line spacing (mm)"],
  ];

  const TEMPLATES = [
    {
      id: "anodized",
      label: "Anodized Aluminum",
      grid_id: "ALUM-G1",
      material: "black",
      row_axis: "speed_mm_s",
      row_values: [800, 1000, 1200, 1500, 1800],
      col_axis: "power_pct",
      col_values: [30, 50, 70, 90],
      base: { power_pct: 70, speed_mm_s: 1200, frequency_khz: 60, line_spacing_mm: 0.03, angle_deg: 45, bidirectional: true },
      cross_hatch: false,
      cell_mm: 5,
      gap_mm: 1,
    },
    {
      id: "steel",
      label: "Stainless Steel",
      grid_id: "STEEL-G1",
      material: "steel",
      row_axis: "speed_mm_s",
      row_values: [400, 600, 800, 1000, 1200],
      col_axis: "frequency_khz",
      col_values: [25, 35, 45, 60],
      base: { power_pct: 80, speed_mm_s: 800, frequency_khz: 35, line_spacing_mm: 0.03, angle_deg: 45, bidirectional: true },
      cross_hatch: false,
      cell_mm: 5,
      gap_mm: 1,
    },
    {
      id: "brass",
      label: "Brass Deep Mark",
      grid_id: "BRASS-G1",
      material: "brass",
      row_axis: "speed_mm_s",
      row_values: [300, 500, 700, 900],
      col_axis: "power_pct",
      col_values: [60, 75, 90, 100],
      base: { power_pct: 85, speed_mm_s: 600, frequency_khz: 30, line_spacing_mm: 0.025, angle_deg: 45, bidirectional: true },
      cross_hatch: true,
      cell_mm: 5,
      gap_mm: 1,
    },
    {
      id: "freq",
      label: "Frequency Sweep",
      grid_id: "FREQ-G1",
      material: "steel",
      row_axis: "power_pct",
      row_values: [40, 60, 80, 100],
      col_axis: "frequency_khz",
      col_values: [20, 30, 45, 60, 80],
      base: { power_pct: 80, speed_mm_s: 1000, frequency_khz: 45, line_spacing_mm: 0.03, angle_deg: 45, bidirectional: true },
      cross_hatch: false,
      cell_mm: 5,
      gap_mm: 1,
    },
  ];

  let hooks = {
    api: null,
    toast: () => {},
    onQueued: () => {},
    paletteFor: () => ({ base: "#b7babd", light: "#e2e4e6", dark: "#868a8f", etched: "#34373b", mark: "dark" }),
  };

  let face = { width_mm: 90, height_mm: 90, window_mm: [1, 1, 89, 89] };
  let limits = { rated_power_w: 20, max_dose_j_mm2: 25, min_frequency_khz: 20, max_frequency_khz: 80 };
  let materials = [];
  let preview = null;
  let busy = false;
  let activeTemplate = "anodized";
  let cfg = cloneTemplate(TEMPLATES[0]);

  function cloneTemplate(tpl) {
    return {
      grid_id: tpl.grid_id,
      material: tpl.material,
      row_axis: tpl.row_axis,
      row_values: [...tpl.row_values],
      col_axis: tpl.col_axis,
      col_values: [...tpl.col_values],
      base: { ...tpl.base },
      cross_hatch: tpl.cross_hatch,
      cell_mm: tpl.cell_mm,
      gap_mm: tpl.gap_mm,
      auto_center: true,
      origin_mm: [10, 12],
    };
  }

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key === "value") node.value = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (value !== null && value !== undefined) node.setAttribute(key, String(value));
    }
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    return node;
  }

  function fmt(v, d) {
    const text = Number(v).toFixed(d);
    return d > 0 ? text.replace(/\.?0+$/, "") : text;
  }

  function parseValues(text) {
    return String(text || "")
      .split(/[,\s]+/)
      .map((s) => Number(s.trim()))
      .filter((n) => Number.isFinite(n) && n > 0);
  }

  function linspace(minVal, maxVal, steps) {
    const n = Math.max(1, Math.min(20, Math.round(steps)));
    if (n === 1) return [Number(minVal.toFixed(4))];
    const out = [];
    for (let i = 0; i < n; i += 1) {
      const val = minVal + ((maxVal - minVal) * i) / (n - 1);
      const rounded = Math.abs(val) >= 10 ? Math.round(val * 10) / 10 : Math.round(val * 1000) / 1000;
      out.push(rounded);
    }
    return out;
  }

  function cellDose(rowVal, colVal) {
    const p = { ...cfg.base };
    p[cfg.row_axis] = rowVal;
    p[cfg.col_axis] = colVal;
    const rated = Number(limits.rated_power_w) || 20;
    const watts = (rated * p.power_pct) / 100;
    const mult = cfg.cross_hatch ? 2 : 1;
    return (watts / (p.speed_mm_s * p.line_spacing_mm)) * mult;
  }

  function axisUnit(name) {
    if (name === "power_pct") return "%";
    if (name === "speed_mm_s") return "mm/s";
    if (name === "frequency_khz") return "kHz";
    return "mm";
  }

  function invalidatePreview() {
    preview = null;
    updateActions();
    renderCanvas();
  }

  function updateActions() {
    const qBtn = $("tg-queue");
    const pBtn = $("tg-preview");
    const meta = $("tg-meta");
    const warn = $("tg-warning");
    if (!qBtn || !pBtn) return;

    const rCount = cfg.row_values.length;
    const cCount = cfg.col_values.length;
    const total = rCount * cCount;

    let minD = Infinity;
    let maxD = 0;
    for (const rv of cfg.row_values) {
      for (const cv of cfg.col_values) {
        const d = cellDose(rv, cv);
        minD = Math.min(minD, d);
        maxD = Math.max(maxD, d);
      }
    }
    if (!total) minD = 0;

    pBtn.disabled = busy || !total || cfg.row_axis === cfg.col_axis;
    pBtn.textContent = busy ? "Checking grid…" : "Preview grid";
    qBtn.disabled = busy || !preview || !preview.sha256;

    if (meta) {
      const bits = [`${rCount} × ${cCount} = ${total} cells`];
      if (total) bits.push(`${minD.toFixed(2)} – ${maxD.toFixed(2)} J/mm²`);
      if (cfg.cross_hatch) bits.push("cross-hatch");
      if (preview && typeof preview.estimate_s === "number") {
        bits.push(`about ${Math.ceil(preview.estimate_s)} s`);
      }
      meta.textContent = bits.join(" · ");
    }

    if (warn) {
      if (preview && preview.refusal) {
        warn.hidden = false;
        warn.dataset.tone = "error";
        warn.textContent = preview.refusal;
      } else if (preview && preview.warnings && preview.warnings.length) {
        warn.hidden = false;
        warn.dataset.tone = "warn";
        warn.textContent = preview.warnings.join(" ");
      } else if (maxD > HIGH_DOSE_WARN) {
        warn.hidden = false;
        warn.dataset.tone = "warn";
        warn.textContent = `Peak cell dose is ${maxD.toFixed(2)} J/mm²: run with fume extraction and verify focus.`;
      } else {
        warn.hidden = true;
        warn.textContent = "";
      }
    }
  }

  function renderCanvas() {
    const svg = $("tg-canvas");
    if (!svg) return;
    const w = face.width_mm || 90;
    const h = face.height_mm || 90;
    const win = face.window_mm || [1, 1, w - 1, h - 1];
    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);

    const mat = materials.find((m) => m.name === cfg.material);
    const pal = hooks.paletteFor((mat && mat.surface) || cfg.material, mat && mat.display_name);

    const nodes = [
      svgEl("rect", { x: 0, y: 0, width: w, height: h, rx: 1.5, fill: pal.base }),
      svgEl("rect", {
        x: win[0],
        y: win[1],
        width: win[2] - win[0],
        height: win[3] - win[1],
        fill: "none",
        stroke: pal.dark,
        "stroke-width": 0.35,
        "stroke-dasharray": "1.6 1.2",
        opacity: 0.75,
      }),
    ];

    const pitch = cfg.cell_mm + cfg.gap_mm;
    const rows = cfg.row_values;
    const cols = cfg.col_values;

    let cellsToDraw = [];
    if (preview && Array.isArray(preview.cells) && preview.cells.length) {
      cellsToDraw = preview.cells;
    } else if (rows.length && cols.length) {
      const gridW = (cols.length - 1) * pitch + cfg.cell_mm;
      const gridH = (rows.length - 1) * pitch + cfg.cell_mm;
      const ox = cfg.auto_center ? (win[0] + win[2] - gridW) / 2 - 2.5 : cfg.origin_mm[0];
      const oy = cfg.auto_center ? (win[1] + win[3] - gridH) / 2 : cfg.origin_mm[1];
      for (let i = 0; i < rows.length; i += 1) {
        for (let j = 0; j < cols.length; j += 1) {
          cellsToDraw.push({
            row: i + 1,
            col: j + 1,
            row_value: rows[i],
            col_value: cols[j],
            x: ox + j * pitch,
            y: oy + i * pitch,
            size: cfg.cell_mm,
            dose_j_mm2: cellDose(rows[i], cols[j]),
          });
        }
      }
    }

    const maxDose = Math.max(0.01, ...cellsToDraw.map((c) => Number(c.dose_j_mm2) || 0));
    const minDose = Math.min(maxDose, ...cellsToDraw.map((c) => Number(c.dose_j_mm2) || 0));
    const span = Math.max(0.001, maxDose - minDose);

    for (const c of cellsToDraw) {
      const t = Math.min(1, Math.max(0, (c.dose_j_mm2 - minDose) / span));
      const opacity = 0.28 + 0.72 * t;
      const rect = svgEl("rect", {
        x: c.x,
        y: c.y,
        width: c.size,
        height: c.size,
        fill: pal.etched,
        opacity: opacity.toFixed(2),
        stroke: c.dose_j_mm2 > HIGH_DOSE_WARN ? "#e8590c" : pal.dark,
        "stroke-width": c.dose_j_mm2 > HIGH_DOSE_WARN ? 0.3 : 0.15,
        class: "tg-cell",
        tabindex: "0",
      });
      const inspectText = `Row ${c.row} (${fmt(c.row_value, 3)} ${axisUnit(cfg.row_axis)}) × Col ${c.col} (${fmt(c.col_value, 3)} ${axisUnit(cfg.col_axis)}) — ${Number(c.dose_j_mm2).toFixed(2)} J/mm²`;
      rect.addEventListener("pointerenter", () => setInspect(inspectText));
      rect.addEventListener("focus", () => setInspect(inspectText));
      rect.addEventListener("click", () => setInspect(inspectText));
      nodes.push(rect);
    }

    // Verified stroke-font labels from the station preview!
    if (preview && Array.isArray(preview.label_strokes) && preview.label_strokes.length) {
      for (const d of preview.label_strokes) {
        nodes.push(
          svgEl("path", {
            d,
            fill: "none",
            stroke: pal.etched,
            "stroke-width": 0.25,
            "stroke-linecap": "round",
            "stroke-linejoin": "round",
          }),
        );
      }
      if (Array.isArray(preview.bounds_mm) && preview.bounds_mm.length === 4) {
        const [bx0, by0, bx1, by1] = preview.bounds_mm;
        nodes.push(
          svgEl("rect", {
            x: bx0,
            y: by0,
            width: bx1 - bx0,
            height: by1 - by0,
            fill: "none",
            stroke: "#e8590c",
            "stroke-width": 0.3,
            "stroke-dasharray": "1.2 1",
          }),
        );
      }
    }

    svg.replaceChildren(...nodes);
  }

  function setInspect(text) {
    const out = $("tg-inspect");
    if (out) out.textContent = text;
  }

  function renderTemplates() {
    const box = $("tg-templates");
    if (!box) return;
    box.replaceChildren(
      ...TEMPLATES.map((tpl) =>
        el("button", {
          type: "button",
          class: "tpl-chip",
          text: tpl.label,
          "aria-pressed": String(activeTemplate === tpl.id),
          onclick: () => {
            activeTemplate = tpl.id;
            cfg = cloneTemplate(tpl);
            if (materials.length && !materials.some((m) => m.name === cfg.material)) {
              cfg.material = materials[0].name;
            }
            syncFormFromConfig();
            renderTemplates();
            invalidatePreview();
          },
        }),
      ),
    );
  }

  function renderMaterialOptions() {
    const sel = $("tg-material");
    if (!sel) return;
    const prev = sel.value || cfg.material;
    sel.replaceChildren(
      ...materials.map((m) => el("option", { value: m.name, text: m.display_name })),
    );
    if (materials.some((m) => m.name === prev)) {
      sel.value = prev;
      cfg.material = prev;
    } else if (materials.length) {
      sel.value = materials[0].name;
      cfg.material = materials[0].name;
    }
  }

  function syncFormFromConfig() {
    const set = (id, val) => {
      const n = $(id);
      if (n) n.value = String(val);
    };
    set("tg-grid-id", cfg.grid_id);
    set("tg-material", cfg.material);
    set("tg-row-axis", cfg.row_axis);
    set("tg-row-values", cfg.row_values.join(", "));
    set("tg-row-min", cfg.row_values[0] || "");
    set("tg-row-max", cfg.row_values[cfg.row_values.length - 1] || "");
    set("tg-row-steps", cfg.row_values.length);
    set("tg-col-axis", cfg.col_axis);
    set("tg-col-values", cfg.col_values.join(", "));
    set("tg-col-min", cfg.col_values[0] || "");
    set("tg-col-max", cfg.col_values[cfg.col_values.length - 1] || "");
    set("tg-col-steps", cfg.col_values.length);
    set("tg-power", cfg.base.power_pct);
    set("tg-speed", cfg.base.speed_mm_s);
    set("tg-freq", cfg.base.frequency_khz);
    set("tg-spacing", cfg.base.line_spacing_mm);
    set("tg-angle", cfg.base.angle_deg);
    set("tg-cell", cfg.cell_mm);
    set("tg-gap", cfg.gap_mm);
    set("tg-ox", cfg.origin_mm[0]);
    set("tg-oy", cfg.origin_mm[1]);
    const ch = $("tg-cross");
    if (ch) ch.setAttribute("aria-pressed", String(Boolean(cfg.cross_hatch)));
    const ac = $("tg-autocenter");
    if (ac) ac.setAttribute("aria-pressed", String(Boolean(cfg.auto_center)));
    const originRow = $("tg-origin-row");
    if (originRow) originRow.hidden = Boolean(cfg.auto_center);
    setInspect("Hover or tap any cell to inspect its exact settings and dose.");
    updateActions();
    renderCanvas();
  }

  function bindForm() {
    const rowSel = $("tg-row-axis");
    const colSel = $("tg-col-axis");
    if (rowSel && !rowSel.options.length) {
      rowSel.replaceChildren(...AXES.map(([v, t]) => el("option", { value: v, text: t })));
      colSel.replaceChildren(...AXES.map(([v, t]) => el("option", { value: v, text: t })));
    }

    const on = (id, ev, fn) => {
      const n = $(id);
      if (n) n.addEventListener(ev, fn);
    };

    on("tg-grid-id", "input", (e) => {
      cfg.grid_id = e.target.value.toUpperCase().replace(/[^A-Z0-9-]/g, "").slice(0, 32);
      activeTemplate = "";
      renderTemplates();
      invalidatePreview();
    });
    on("tg-material", "change", (e) => {
      cfg.material = e.target.value;
      invalidatePreview();
    });
    on("tg-row-axis", "change", (e) => {
      cfg.row_axis = e.target.value;
      if (cfg.col_axis === cfg.row_axis) {
        cfg.col_axis = AXES.find(([v]) => v !== cfg.row_axis)[0];
        if (colSel) colSel.value = cfg.col_axis;
      }
      activeTemplate = "";
      renderTemplates();
      invalidatePreview();
    });
    on("tg-col-axis", "change", (e) => {
      cfg.col_axis = e.target.value;
      if (cfg.row_axis === cfg.col_axis) {
        cfg.row_axis = AXES.find(([v]) => v !== cfg.col_axis)[0];
        if (rowSel) rowSel.value = cfg.row_axis;
      }
      activeTemplate = "";
      renderTemplates();
      invalidatePreview();
    });

    const bindRange = (prefix, key) => {
      const regen = () => {
        const mn = Number($(`${prefix}-min`).value);
        const mx = Number($(`${prefix}-max`).value);
        const st = Number($(`${prefix}-steps`).value);
        if (Number.isFinite(mn) && Number.isFinite(mx) && mn > 0 && mx > 0 && st >= 1) {
          cfg[key] = linspace(mn, mx, st);
          $(`${prefix}-values`).value = cfg[key].join(", ");
          activeTemplate = "";
          renderTemplates();
          invalidatePreview();
        }
      };
      on(`${prefix}-min`, "change", regen);
      on(`${prefix}-max`, "change", regen);
      on(`${prefix}-steps`, "change", regen);
      on(`${prefix}-values`, "input", (e) => {
        cfg[key] = parseValues(e.target.value);
        activeTemplate = "";
        renderTemplates();
        invalidatePreview();
      });
    };
    bindRange("tg-row", "row_values");
    bindRange("tg-col", "col_values");

    const bindBaseNum = (id, key) => {
      on(id, "input", (e) => {
        const v = Number(e.target.value);
        if (Number.isFinite(v)) {
          cfg.base[key] = v;
          invalidatePreview();
        }
      });
    };
    bindBaseNum("tg-power", "power_pct");
    bindBaseNum("tg-speed", "speed_mm_s");
    bindBaseNum("tg-freq", "frequency_khz");
    bindBaseNum("tg-spacing", "line_spacing_mm");
    bindBaseNum("tg-angle", "angle_deg");

    on("tg-cell", "input", (e) => {
      const v = Number(e.target.value);
      if (Number.isFinite(v) && v >= 1) {
        cfg.cell_mm = v;
        invalidatePreview();
      }
    });
    on("tg-gap", "input", (e) => {
      const v = Number(e.target.value);
      if (Number.isFinite(v) && v >= 0.5) {
        cfg.gap_mm = v;
        invalidatePreview();
      }
    });
    on("tg-ox", "input", (e) => {
      const v = Number(e.target.value);
      if (Number.isFinite(v)) {
        cfg.origin_mm[0] = v;
        invalidatePreview();
      }
    });
    on("tg-oy", "input", (e) => {
      const v = Number(e.target.value);
      if (Number.isFinite(v)) {
        cfg.origin_mm[1] = v;
        invalidatePreview();
      }
    });
    on("tg-cross", "click", () => {
      cfg.cross_hatch = !cfg.cross_hatch;
      $("tg-cross").setAttribute("aria-pressed", String(cfg.cross_hatch));
      invalidatePreview();
    });
    on("tg-autocenter", "click", () => {
      cfg.auto_center = !cfg.auto_center;
      $("tg-autocenter").setAttribute("aria-pressed", String(cfg.auto_center));
      $("tg-origin-row").hidden = cfg.auto_center;
      invalidatePreview();
    });
    on("tg-preview", "click", runGridPreview);
    on("tg-queue", "click", runGridQueue);
  }

  async function runGridPreview() {
    if (busy) return;
    busy = true;
    updateActions();
    try {
      const payload = {
        grid_id: cfg.grid_id || "GRID-1",
        material: cfg.material || "custom",
        row_axis: cfg.row_axis,
        row_values: cfg.row_values,
        col_axis: cfg.col_axis,
        col_values: cfg.col_values,
        base: cfg.base,
        cross_hatch: cfg.cross_hatch,
        cell_mm: cfg.cell_mm,
        gap_mm: cfg.gap_mm,
        auto_center: cfg.auto_center,
        origin_mm: cfg.origin_mm,
      };
      const answer = await hooks.api("POST", "/api/v1/testgrid/check", payload, undefined, 120000);
      preview = answer;
      if (answer.refusal) {
        hooks.toast(answer.refusal, "error");
      } else {
        if (Array.isArray(answer.origin_mm)) cfg.origin_mm = [...answer.origin_mm];
        setInspect(`Verified ${answer.cell_count} cells (${answer.grid_id}), about ${Math.ceil(answer.estimate_s)} s. Hover any cell for dose.`);
      }
    } catch (error) {
      preview = { refusal: error.message };
      hooks.toast(error.message, "error");
    } finally {
      busy = false;
      updateActions();
      renderCanvas();
    }
  }

  async function runGridQueue() {
    if (busy || !preview || !preview.sha256) return;
    busy = true;
    updateActions();
    try {
      const label = cfg.grid_id || "GRID-1";
      await hooks.api("POST", "/api/v1/testgrid/queue", {
        sha256: preview.sha256,
        material: cfg.material || "custom",
        label,
      });
      hooks.toast(`Queued test grid "${label}". Watch it in Engrave -> Waiting.`, "ok");
      preview = null;
      hooks.onQueued();
    } catch (error) {
      hooks.toast(error.message, "error");
    } finally {
      busy = false;
      updateActions();
      renderCanvas();
    }
  }

  return {
    init(nextHooks) {
      hooks = { ...hooks, ...nextHooks };
      bindForm();
      renderTemplates();
      syncFormFromConfig();
    },
    setContext(ctx) {
      if (ctx.face) face = ctx.face;
      if (ctx.limits && Object.keys(ctx.limits).length) limits = { ...limits, ...ctx.limits };
      if (Array.isArray(ctx.materials)) {
        materials = ctx.materials;
        renderMaterialOptions();
      }
      renderCanvas();
      updateActions();
    },
    refresh() {
      renderCanvas();
      updateActions();
    },
  };
})();
