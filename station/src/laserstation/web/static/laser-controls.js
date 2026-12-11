// Per-job laser settings (multi-pass stack, live physics, warnings) and editable material presets.
// Plain JavaScript, no HTML strings, no eval, no inline style attributes.
"use strict";

window.LaserControls = (() => {
  const HIGH_DOSE_WARN = 1.5;
  const SURFACES = [
    ["black", "Black / charcoal (light mark)"],
    ["brown", "Brown leather / walnut (dark mark)"],
    ["tan", "Tan leather / wood (dark mark)"],
    ["slate", "Dark slate / stone (light mark)"],
    ["white", "White / cream (dark mark)"],
    ["gold", "Gold tone (light mark)"],
    ["silver", "Silver / grey (light mark)"],
    ["aluminium", "Light silver (light mark)"],
    ["steel", "Brushed steel grey (dark mark)"],
    ["brass", "Warm brass tone (dark mark)"],
    ["copper", "Copper / terracotta (dark mark)"],
    ["titanium", "Titanium grey (dark mark)"],
    ["red", "Red (light mark)"],
    ["blue", "Blue (light mark)"],
    ["green", "Green (light mark)"],
    ["purple", "Purple (light mark)"],
    ["pink", "Pink (light mark)"],
    ["orange", "Orange (light mark)"],
  ];
  const SURFACE_HINTS = {
    black: "black",
    charcoal: "black",
    brown: "brown",
    leather: "brown",
    leatherette: "brown",
    leathersoft: "brown",
    walnut: "brown",
    tan: "tan",
    wood: "tan",
    cork: "tan",
    kraft: "tan",
    slate: "slate",
    stone: "slate",
    white: "white",
    cream: "white",
    gold: "gold",
    silver: "silver",
    grey: "silver",
    gray: "silver",
    aluminium: "aluminium",
    aluminum: "aluminium",
    stainless: "steel",
    steel: "steel",
    brass: "brass",
    copper: "copper",
    titanium: "titanium",
    red: "red",
    blue: "blue",
    green: "green",
    purple: "purple",
    pink: "pink",
    orange: "orange",
  };
  const QUICK_ANGLES = [0, 45, 90, 135];

  let hooks = {
    api: null,
    toast: () => {},
    askConfirm: async () => false,
    onPassesChange: () => {},
    onSelectMaterial: () => {},
    onPresetsChanged: () => {},
    paintPart: () => {},
    paletteFor: () => ({ base: "#c9c7c2", light: "#e6e4df", dark: "#9d9b96", etched: "#fbfaf7", mark: "light" }),
  };

  let limits = {
    min_power_pct: 1,
    max_power_pct: 100,
    min_speed_mm_s: 10,
    max_speed_mm_s: 20000,
    min_frequency_khz: 20,
    max_frequency_khz: 80,
    max_dose_j_mm2: 25,
    max_line_energy_j_mm: 2,
    rated_power_w: 20,
    max_seconds: 900,
  };
  let materials = [];
  let loadedMaterialName = "";
  let presetSnapshot = "[]";
  let passRows = [];
  let panelOpen = true;
  let dialogMode = "new"; // "new" | "edit" | "edit-builtin"
  let dialogPresetId = null;
  let dialogBuiltinName = null;
  let dialogPasses = [];
  let dialogOpener = null;
  let surfaceTouched = false;
  let openTipName = "";
  const SUGGESTED_TIP = "Starting estimate — run a quick Test Grid on your own material to dial it in.";

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key === "value") node.value = value;
      else if (key === "checked") node.checked = Boolean(value);
      else if (key === "disabled") node.disabled = Boolean(value);
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (value !== null && value !== undefined) node.setAttribute(key, String(value));
    }
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  }

  function fmt(value, digits) {
    const text = Number(value).toFixed(digits);
    return digits > 0 ? text.replace(/\.?0+$/, "") : text;
  }

  function defaultPass(kind, index) {
    if (kind === "contour") {
      return {
        name: index > 1 ? `outline-${index}` : "outline",
        kind: "contour",
        power_pct: 60,
        speed_mm_s: 1000,
        frequency_khz: Math.min(Math.max(45, limits.min_frequency_khz), limits.max_frequency_khz),
        line_spacing_mm: 0.03,
        angle_deg: 0,
        bidirectional: true,
        cross_hatch: false,
        repeats: 1,
      };
    }
    return {
      name: index > 1 ? `fill-${index}` : "fill",
      kind: "hatch",
      power_pct: 80,
      speed_mm_s: 1200,
      frequency_khz: Math.min(Math.max(60, limits.min_frequency_khz), limits.max_frequency_khz),
      line_spacing_mm: 0.03,
      angle_deg: 45,
      bidirectional: true,
      cross_hatch: false,
      repeats: 1,
    };
  }

  // Collapse raw backend passes (which may include cross-hatch pairs) into editable UI pass rows.
  function rowsFromBackendPasses(rawList) {
    if (!Array.isArray(rawList) || !rawList.length) return [defaultPass("hatch", 1)];
    const out = [];
    for (let i = 0; i < rawList.length; i += 1) {
      const p = rawList[i];
      const next = rawList[i + 1];
      const isCross =
        p.kind === "hatch" &&
        next &&
        next.kind === "hatch" &&
        next.name === `${p.name}-cross` &&
        Number(next.power_pct) === Number(p.power_pct) &&
        Number(next.speed_mm_s) === Number(p.speed_mm_s) &&
        Number(next.frequency_khz) === Number(p.frequency_khz) &&
        Number(next.line_spacing_mm) === Number(p.line_spacing_mm);
      out.push({
        name: String(p.name || `pass-${out.length + 1}`),
        kind: p.kind === "contour" ? "contour" : "hatch",
        power_pct: Number(p.power_pct) || 80,
        speed_mm_s: Number(p.speed_mm_s) || 1200,
        frequency_khz: Number(p.frequency_khz) || 45,
        line_spacing_mm: Number(p.line_spacing_mm) || 0.03,
        angle_deg: Number.isFinite(Number(p.angle_deg)) ? Number(p.angle_deg) : 45,
        bidirectional: p.bidirectional !== false,
        cross_hatch: Boolean(isCross),
        repeats: 1,
      });
      if (isCross) i += 1;
    }
    return out;
  }

  // Expand UI pass rows (including cross-hatch and repeats) into canonical spool/API passes.
  function expandRows(rows) {
    const out = [];
    const usedNames = new Set();
    const uniqueName = (base) => {
      const clean = String(base || "pass")
        .replace(/[^A-Za-z0-9 _-]/g, "")
        .trim()
        .slice(0, 32) || "pass";
      if (!usedNames.has(clean)) {
        usedNames.add(clean);
        return clean;
      }
      let n = 2;
      while (usedNames.has(`${clean}-${n}`)) n += 1;
      const picked = `${clean}-${n}`;
      usedNames.add(picked);
      return picked;
    };
    for (let i = 0; i < rows.length; i += 1) {
      const row = rows[i];
      const reps = Math.max(1, Math.min(10, Math.round(Number(row.repeats) || 1)));
      const baseName = row.name || (row.kind === "contour" ? `outline-${i + 1}` : `fill-${i + 1}`);
      for (let r = 1; r <= reps; r += 1) {
        const repBase = reps > 1 ? `${baseName}-${r}` : baseName;
        if (row.kind === "contour") {
          out.push({
            name: uniqueName(repBase),
            kind: "contour",
            power_pct: Number(row.power_pct),
            speed_mm_s: Number(row.speed_mm_s),
            frequency_khz: Number(row.frequency_khz),
          });
        } else {
          const angle = Number(row.angle_deg);
          const first = uniqueName(repBase);
          out.push({
            name: first,
            kind: "hatch",
            power_pct: Number(row.power_pct),
            speed_mm_s: Number(row.speed_mm_s),
            frequency_khz: Number(row.frequency_khz),
            line_spacing_mm: Number(row.line_spacing_mm),
            angle_deg: angle,
            bidirectional: Boolean(row.bidirectional),
          });
          if (row.cross_hatch) {
            const crossAngle = angle + 90 > 360 ? angle - 270 : angle + 90;
            out.push({
              name: uniqueName(`${first}-cross`),
              kind: "hatch",
              power_pct: Number(row.power_pct),
              speed_mm_s: Number(row.speed_mm_s),
              frequency_khz: Number(row.frequency_khz),
              line_spacing_mm: Number(row.line_spacing_mm),
              angle_deg: crossAngle,
              bidirectional: Boolean(row.bidirectional),
            });
          }
        }
      }
    }
    return out;
  }

  function analyzePasses(expanded) {
    const ratedW = Number(limits.rated_power_w) || 20;
    const minP = Number(limits.min_power_pct) || 1;
    const maxP = Number(limits.max_power_pct) || 100;
    const minS = Number(limits.min_speed_mm_s) || 10;
    const maxS = Number(limits.max_speed_mm_s) || 20000;
    const minF = Number(limits.min_frequency_khz) || 1;
    const maxF = Number(limits.max_frequency_khz) || 4000;
    const maxLE = Number(limits.max_line_energy_j_mm) || 2;
    const maxDose = Number(limits.max_dose_j_mm2) || 25;

    let maxPulseMj = 0;
    let maxLineE = 0;
    let totalDose = 0;
    let error = "";

    if (!expanded.length) {
      error = "Add at least one laser pass.";
    } else if (expanded.length > 32) {
      error = `Too many total passes (${expanded.length}): keep repeats and passes at 32 or fewer.`;
    }

    for (const p of expanded) {
      const power = Number(p.power_pct);
      const speed = Number(p.speed_mm_s);
      const freq = Number(p.frequency_khz);
      if (!Number.isFinite(power) || power < minP || power > maxP) {
        error = error || `Power must be between ${fmt(minP, 1)} and ${fmt(maxP, 1)} %.`;
        continue;
      }
      if (!Number.isFinite(speed) || speed < minS || speed > maxS) {
        error = error || `Speed must be between ${fmt(minS, 0)} and ${fmt(maxS, 0)} mm/s.`;
        continue;
      }
      if (!Number.isFinite(freq) || freq < minF || freq > maxF) {
        error = error || `Frequency must be between ${fmt(minF, 1)} and ${fmt(maxF, 1)} kHz.`;
        continue;
      }
      const watts = (ratedW * power) / 100;
      const pulseMj = watts / freq; // W / kHz == mJ per pulse
      const le = watts / speed; // J/mm
      maxPulseMj = Math.max(maxPulseMj, pulseMj);
      maxLineE = Math.max(maxLineE, le);
      if (le > maxLE) {
        error = error || `Line energy (${le.toFixed(3)} J/mm) exceeds the station limit of ${fmt(maxLE, 2)} J/mm.`;
      }
      const lineDose = maxLE > 0 ? le * (maxDose / maxLE) : 0;
      if (p.kind === "hatch") {
        const spacing = Number(p.line_spacing_mm);
        if (!Number.isFinite(spacing) || spacing < 0.001 || spacing > 10) {
          error = error || "Line spacing must be between 0.001 and 10 mm.";
          continue;
        }
        const dose = le / spacing;
        if (dose > maxDose) {
          error = error || `Dose (${dose.toFixed(2)} J/mm²) exceeds the station limit of ${fmt(maxDose, 1)} J/mm².`;
        }
        totalDose += Math.max(dose, lineDose);
      } else {
        totalDose += lineDose;
      }
    }
    if (!error && expanded.length >= 2 && totalDose > maxDose) {
      error = `Combined dose (${totalDose.toFixed(2)} J/mm²) across ${expanded.length} passes exceeds the station limit of ${fmt(maxDose, 1)} J/mm².`;
    }
    const warning =
      !error && totalDose > HIGH_DOSE_WARN
        ? `High energy (${totalDose.toFixed(2)} J/mm²): marks deep or dark. Run with fume extraction and verify focus.`
        : "";
    return {
      passCount: expanded.length,
      maxPulseMj,
      maxLineE,
      totalDose,
      error,
      warning,
    };
  }

  function summaryText(rawPasses) {
    const list = Array.isArray(rawPasses) ? rawPasses : expandRows(passRows);
    if (!list.length) return "No passes";
    const first = list[0];
    const parts = [`${fmt(first.power_pct, 1)}%`, `${fmt(first.speed_mm_s, 0)} mm/s`, `${fmt(first.frequency_khz, 1)} kHz`];
    if (first.kind === "hatch" && first.line_spacing_mm) parts.push(`${fmt(first.line_spacing_mm, 3)} mm`);
    if (first.kind === "contour") parts.push("outline");
    if (list.length > 1) parts.push(`${list.length} passes`);
    return parts.join(" · ");
  }

  function buildPassCards(container, rows, onMutate) {
    const children = rows.map((row, idx) => {
      const kindSeg = el(
        "div",
        { class: "seg seg-compact", role: "group", "aria-label": `Pass ${idx + 1} mode` },
        el("button", {
          type: "button",
          text: "Fill",
          "aria-pressed": String(row.kind === "hatch"),
          onclick: () => {
            if (row.kind === "hatch") return;
            row.kind = "hatch";
            if (!row.line_spacing_mm) row.line_spacing_mm = 0.03;
            onMutate(true);
          },
        }),
        el("button", {
          type: "button",
          text: "Outline",
          "aria-pressed": String(row.kind === "contour"),
          onclick: () => {
            if (row.kind === "contour") return;
            row.kind = "contour";
            row.cross_hatch = false;
            onMutate(true);
          },
        }),
      );

      const repOut = el("output", { text: `${row.repeats}×` });
      const repeatsBox = el(
        "div",
        { class: "stepper stepper-sm", role: "group", "aria-label": "Repeats" },
        el("span", { class: "stepper-tag", text: "Pass" }),
        el("button", {
          type: "button",
          class: "icon-only",
          "aria-label": "Fewer repeats",
          title: "Fewer repeats",
          disabled: row.repeats <= 1,
          onclick: () => {
            row.repeats = Math.max(1, row.repeats - 1);
            onMutate(true);
          },
          text: "−",
        }),
        repOut,
        el("button", {
          type: "button",
          class: "icon-only",
          "aria-label": "More repeats",
          title: "More repeats",
          disabled: row.repeats >= 10,
          onclick: () => {
            row.repeats = Math.min(10, row.repeats + 1);
            onMutate(true);
          },
          text: "+",
        }),
      );

      const headRight = el("div", { class: "pass-head-right" }, repeatsBox);
      if (rows.length > 1) {
        headRight.append(
          el("button", {
            type: "button",
            class: "small danger pass-del",
            text: "Remove",
            onclick: () => {
              rows.splice(idx, 1);
              onMutate(true);
            },
          }),
        );
      }

      const header = el(
        "div",
        { class: "pass-head" },
        el("span", { class: "pass-idx", text: `Pass ${idx + 1}` }),
        kindSeg,
        headRight,
      );

      const numField = (labelText, value, attrs, setter) => {
        const input = el("input", { type: "number", inputmode: "decimal", value: String(value), ...attrs });
        input.addEventListener("input", () => {
          const v = Number(input.value);
          if (Number.isFinite(v)) {
            setter(v);
            onMutate(false);
          }
        });
        input.addEventListener("change", () => {
          const v = Number(input.value);
          if (Number.isFinite(v)) {
            setter(v);
            onMutate(false);
          }
        });
        return el("label", { class: "lp-field" }, el("span", { text: labelText }), input);
      };

      const mainGrid = el(
        "div",
        { class: "lp-grid" },
        numField(
          "Power (%)",
          row.power_pct,
          { min: limits.min_power_pct, max: limits.max_power_pct, step: "1" },
          (v) => {
            row.power_pct = v;
          },
        ),
        numField(
          "Speed (mm/s)",
          row.speed_mm_s,
          { min: limits.min_speed_mm_s, max: limits.max_speed_mm_s, step: "50" },
          (v) => {
            row.speed_mm_s = v;
          },
        ),
        numField(
          "Freq (kHz)",
          row.frequency_khz,
          { min: limits.min_frequency_khz, max: limits.max_frequency_khz, step: "1" },
          (v) => {
            row.frequency_khz = v;
          },
        ),
      );

      const card = el("div", { class: "pass-card" }, header, mainGrid);

      if (row.kind === "hatch") {
        const angleBtns = el(
          "div",
          { class: "angle-chips", role: "group", "aria-label": "Quick hatch angles" },
          ...QUICK_ANGLES.map((deg) =>
            el("button", {
              type: "button",
              class: "angle-chip",
              text: `${deg}°`,
              "aria-pressed": String(Math.abs(row.angle_deg - deg) < 0.01),
              onclick: () => {
                row.angle_deg = deg;
                onMutate(true);
              },
            }),
          ),
        );

        const toggles = el(
          "div",
          { class: "lp-toggles" },
          el("button", {
            type: "button",
            class: "toggle-pill",
            "aria-pressed": String(Boolean(row.cross_hatch)),
            text: "Cross-hatch (+90°)",
            onclick: () => {
              row.cross_hatch = !row.cross_hatch;
              onMutate(true);
            },
          }),
          el("button", {
            type: "button",
            class: "toggle-pill",
            "aria-pressed": String(Boolean(row.bidirectional)),
            text: "Bidirectional",
            onclick: () => {
              row.bidirectional = !row.bidirectional;
              onMutate(true);
            },
          }),
        );

        const hatchRow = el(
          "div",
          { class: "lp-hatch-row" },
          numField(
            "Line spacing (mm)",
            row.line_spacing_mm,
            { min: "0.005", max: "2", step: "0.005" },
            (v) => {
              row.line_spacing_mm = v;
            },
          ),
          numField(
            "Angle (°)",
            row.angle_deg,
            { min: "-180", max: "180", step: "5" },
            (v) => {
              row.angle_deg = v;
              QUICK_ANGLES.forEach((deg, chipIdx) => {
                const chip = angleBtns.children[chipIdx];
                if (chip) chip.setAttribute("aria-pressed", String(Math.abs(v - deg) < 0.01));
              });
            },
          ),
          angleBtns,
        );
        card.append(hatchRow, toggles);
      }

      return card;
    });
    container.replaceChildren(...children);
  }

  function renderJobPanel(rebuildCards) {
    const panel = $("laser-panel");
    if (!panel) return;
    const expanded = expandRows(passRows);
    const stats = analyzePasses(expanded);
    const customized = isCustomized();

    const summary = $("laser-summary");
    if (summary) summary.textContent = summaryText(expanded);
    const customBadge = $("laser-custom-badge");
    if (customBadge) customBadge.hidden = !customized;
    const resetBtn = $("laser-reset");
    if (resetBtn) resetBtn.hidden = !customized;
    const updateBtn = $("laser-update-preset");
    if (updateBtn) {
      const hasTarget = Boolean(materials.find((m) => m.name === loadedMaterialName));
      updateBtn.hidden = !customized || !hasTarget;
      updateBtn.disabled = Boolean(stats.error);
    }

    const toggle = $("laser-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", String(panelOpen));
    const body = $("laser-body");
    if (body) body.hidden = !panelOpen;

    if (rebuildCards && $("laser-passes")) {
      buildPassCards($("laser-passes"), passRows, (full) => {
        renderJobPanel(full);
        hooks.onPassesChange();
      });
    }

    // Live physics readout
    const phys = $("laser-physics");
    if (phys) {
      phys.replaceChildren(
        el("span", { class: "phys-item" }, el("strong", { text: `${stats.maxPulseMj.toFixed(2)} mJ` }), el("span", { text: "pulse" })),
        el("span", { class: "phys-item" }, el("strong", { text: `${stats.maxLineE.toFixed(3)} J/mm` }), el("span", { text: "line" })),
        el(
          "span",
          { class: stats.error ? "phys-item bad" : stats.warning ? "phys-item warn" : "phys-item" },
          el("strong", { text: `${stats.totalDose.toFixed(2)} J/mm²` }),
          el("span", { text: "dose" }),
        ),
        el("span", { class: "phys-item" }, el("strong", { text: String(stats.passCount) }), el("span", { text: stats.passCount === 1 ? "pass" : "passes" })),
      );
    }

    const banner = $("laser-banner");
    if (banner) {
      if (stats.error) {
        banner.hidden = false;
        banner.dataset.tone = "error";
        banner.textContent = stats.error;
      } else if (stats.warning) {
        banner.hidden = false;
        banner.dataset.tone = "warn";
        banner.textContent = stats.warning;
      } else {
        banner.hidden = true;
        banner.textContent = "";
      }
    }
  }

  function isCustomized() {
    return JSON.stringify(expandRows(passRows)) !== presetSnapshot;
  }

  function loadMaterial(material) {
    if (!material) return;
    loadedMaterialName = material.name;
    passRows = rowsFromBackendPasses(material.passes);
    presetSnapshot = JSON.stringify(expandRows(passRows));
    renderJobPanel(true);
  }

  // ------------------------------------------------------------------ presets manager & dialog

  function renderPresetsManager() {
    const list = $("presets-list");
    if (!list) return;
    const cards = materials.map((m) => {
      const swatch = el("span", { class: "swatch swatch-lg", "aria-hidden": "true" });
      hooks.paintPart(swatch, hooks.paletteFor(m.surface || m.name, m.display_name));

      const badges = el("div", { class: "preset-badges" });
      if (m.builtin) {
        badges.append(el("span", { class: "badge", text: "Built-in" }));
        if (m.edited) badges.append(el("span", { class: "badge custom", text: "Edited" }));
      } else {
        badges.append(el("span", { class: "badge custom", text: "Custom" }));
      }
      if (m.calibrated) {
        badges.append(
          el("span", {
            class: "badge verified",
            text: "Verified",
            title: "Verified on your laser.",
          }),
        );
      } else {
        badges.append(
          el(
            "button",
            {
              type: "button",
              class: "badge suggested",
              title: SUGGESTED_TIP,
              "aria-expanded": String(openTipName === m.name),
              "aria-label": `Suggested preset: ${SUGGESTED_TIP}`,
              onclick: () => {
                openTipName = openTipName === m.name ? "" : m.name;
                renderPresetsManager();
              },
            },
            el("span", { text: "Suggested" }),
            el("span", { class: "badge-info", "aria-hidden": "true", text: "i" }),
          ),
        );
      }

      const actions = el(
        "div",
        { class: "preset-actions" },
        el("button", {
          type: "button",
          class: "small primary",
          text: "Use",
          onclick: () => hooks.onSelectMaterial(m.name),
        }),
        el("button", {
          type: "button",
          class: "small",
          text: "Edit",
          onclick: (e) =>
            openPresetDialog({
              mode: m.builtin ? "edit-builtin" : "edit",
              id: m.id || null,
              name: m.name,
              displayName: m.display_name,
              surface: m.surface || m.name || "aluminium",
              note: m.note || "",
              calibrated: Boolean(m.calibrated),
              passes: m.passes || [],
              opener: e.currentTarget,
            }),
        }),
        el("button", {
          type: "button",
          class: "small",
          text: "Duplicate",
          onclick: (e) =>
            openPresetDialog({
              mode: "new",
              displayName: `${m.display_name} copy`,
              surface: m.surface || m.name,
              note: m.note || "",
              calibrated: false,
              passes: m.passes || [],
              opener: e.currentTarget,
            }),
        }),
      );
      if (m.builtin && m.edited) {
        actions.append(
          el("button", {
            type: "button",
            class: "small danger",
            text: "Reset",
            title: "Restore the shipped suggested default from station.toml",
            onclick: () => resetBuiltinPreset(m),
          }),
        );
      } else if (!m.builtin && m.id) {
        actions.append(
          el("button", {
            type: "button",
            class: "small danger",
            text: "Delete",
            onclick: () => deletePreset(m),
          }),
        );
      }

      const tipLine =
        !m.calibrated && openTipName === m.name
          ? el("p", { class: "preset-tip", text: SUGGESTED_TIP })
          : null;

      const info = el(
        "div",
        { class: "preset-body" },
        el("div", { class: "preset-head" }, el("strong", { text: m.display_name }), badges),
        tipLine,
        el("p", { class: "preset-summary", text: summaryText(m.passes || []) }),
        m.note ? el("p", { class: "preset-note", text: m.note }) : null,
        actions,
      );
      return el("li", { class: "preset-card" }, swatch, info);
    });
    list.replaceChildren(...cards);
  }

  function renderDialogPasses(rebuildCards) {
    const expanded = expandRows(dialogPasses);
    const stats = analyzePasses(expanded);
    if (rebuildCards && $("preset-passes")) {
      buildPassCards($("preset-passes"), dialogPasses, (full) => renderDialogPasses(full));
    }
    const err = $("preset-error");
    if (err) {
      if (stats.error) {
        err.textContent = stats.error;
        err.dataset.tone = "error";
      } else if (stats.warning) {
        err.textContent = stats.warning;
        err.dataset.tone = "warn";
      } else {
        err.textContent = "";
        err.dataset.tone = "";
      }
    }
    const saveBtn = $("preset-save");
    if (saveBtn) saveBtn.disabled = Boolean(stats.error);
  }

  function updateSurfaceSwatch() {
    const sel = $("preset-surface");
    const swatch = $("preset-surface-swatch");
    if (!sel || !swatch) return;
    hooks.paintPart(swatch, hooks.paletteFor(sel.value, ""));
  }

  function guessSurfaceFromName(text) {
    const words = String(text || "")
      .toLowerCase()
      .split(/[^a-z]+/);
    for (const word of words) {
      if (Object.prototype.hasOwnProperty.call(SURFACE_HINTS, word)) return SURFACE_HINTS[word];
    }
    return null;
  }

  function openPresetDialog(opts) {
    const dlg = $("preset-dialog");
    if (!dlg) return;
    dialogMode = opts.mode || "new";
    dialogPresetId = opts.id || null;
    dialogBuiltinName = opts.name || null;
    dialogOpener = opts.opener || null;
    surfaceTouched = dialogMode !== "new";
    dialogPasses = rowsFromBackendPasses(opts.passes && opts.passes.length ? opts.passes : expandRows(passRows));

    $("preset-dialog-title").textContent =
      dialogMode === "edit-builtin"
        ? "Edit built-in preset"
        : dialogMode === "edit"
          ? "Edit material preset"
          : "Save material preset";
    $("preset-save").textContent = dialogMode === "new" ? "Save preset" : "Save changes";
    $("preset-name").value = opts.displayName || "";
    $("preset-note").value = opts.note || "";
    const calBox = $("preset-calibrated");
    if (calBox) calBox.checked = Boolean(opts.calibrated);
    const sel = $("preset-surface");
    if (sel && !sel.options.length) {
      sel.replaceChildren(...SURFACES.map(([val, lbl]) => el("option", { value: val, text: lbl })));
    }
    if (sel) sel.value = SURFACES.some(([v]) => v === opts.surface) ? opts.surface : "aluminium";
    updateSurfaceSwatch();
    renderDialogPasses(true);
    if (!dlg.open) dlg.showModal();
    $("preset-name").focus();
  }

  function closePresetDialog() {
    const dlg = $("preset-dialog");
    if (dlg && dlg.open) dlg.close();
    if (dialogOpener) dialogOpener.focus({ preventScroll: true });
    dialogOpener = null;
  }

  async function submitPresetDialog() {
    const displayName = $("preset-name").value.trim();
    if (!displayName) {
      $("preset-error").textContent = "Give the preset a name first.";
      $("preset-error").dataset.tone = "error";
      $("preset-name").focus();
      return;
    }
    const expanded = expandRows(dialogPasses);
    const stats = analyzePasses(expanded);
    if (stats.error) {
      $("preset-error").textContent = stats.error;
      $("preset-error").dataset.tone = "error";
      return;
    }
    const calBox = $("preset-calibrated");
    const payload = {
      display_name: displayName,
      surface: $("preset-surface").value || "aluminium",
      note: $("preset-note").value.trim(),
      calibrated: Boolean(calBox && calBox.checked),
      passes: expanded,
    };
    const btn = $("preset-save");
    btn.disabled = true;
    try {
      let answer;
      if (dialogMode === "edit-builtin" && dialogBuiltinName) {
        answer = await hooks.api(
          "POST",
          `/api/v1/presets/builtin/${encodeURIComponent(dialogBuiltinName)}`,
          payload,
        );
        hooks.toast(`Updated "${displayName}". You can Reset back to default anytime.`, "ok");
      } else if (dialogMode === "edit" && dialogPresetId) {
        answer = await hooks.api("POST", `/api/v1/presets/${encodeURIComponent(dialogPresetId)}`, payload);
        hooks.toast(`Updated preset "${displayName}".`, "ok");
      } else {
        answer = await hooks.api("POST", "/api/v1/presets", payload);
        hooks.toast(`Saved preset "${displayName}".`, "ok");
      }
      closePresetDialog();
      hooks.onPresetsChanged(answer && answer.preset ? answer.preset.name : null);
    } catch (error) {
      $("preset-error").textContent = error.message;
      $("preset-error").dataset.tone = "error";
    } finally {
      btn.disabled = false;
    }
  }

  async function updateActivePreset() {
    const m = materials.find((x) => x.name === loadedMaterialName);
    if (!m) return;
    const expanded = expandRows(passRows);
    const stats = analyzePasses(expanded);
    if (stats.error) {
      hooks.toast(stats.error, "error");
      return;
    }
    const btn = $("laser-update-preset");
    if (btn) btn.disabled = true;
    try {
      const payload = {
        display_name: m.display_name,
        surface: m.surface || m.name || "aluminium",
        note: m.note || "",
        calibrated: Boolean(m.calibrated),
        passes: expanded,
      };
      if (m.builtin) {
        await hooks.api("POST", `/api/v1/presets/builtin/${encodeURIComponent(m.name)}`, payload);
        hooks.toast(`Updated "${m.display_name}". You can Reset back to default in Presets & Setup.`, "ok");
      } else if (m.id) {
        await hooks.api("POST", `/api/v1/presets/${encodeURIComponent(m.id)}`, payload);
        hooks.toast(`Updated preset "${m.display_name}".`, "ok");
      }
      presetSnapshot = JSON.stringify(expanded);
      renderJobPanel(false);
      hooks.onPresetsChanged(m.name);
    } catch (error) {
      hooks.toast(error.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function resetBuiltinPreset(m) {
    if (
      !(await hooks.askConfirm(
        `Reset "${m.display_name}" back to the shipped suggested default?`,
        "Reset",
      ))
    ) {
      return;
    }
    try {
      await hooks.api("POST", `/api/v1/presets/builtin/${encodeURIComponent(m.name)}/reset`, {});
      hooks.toast(`Reset "${m.display_name}" to default.`, "ok");
      hooks.onPresetsChanged(loadedMaterialName === m.name ? m.name : null);
    } catch (error) {
      hooks.toast(error.message, "error");
    }
  }

  async function deletePreset(m) {
    if (!(await hooks.askConfirm(`Delete custom preset "${m.display_name}"?`, "Delete"))) return;
    try {
      await hooks.api("POST", `/api/v1/presets/${encodeURIComponent(m.id)}/delete`, {});
      hooks.toast(`Deleted "${m.display_name}".`, "ok");
      hooks.onPresetsChanged(null);
    } catch (error) {
      hooks.toast(error.message, "error");
    }
  }

  function bindOnce() {
    const toggle = $("laser-toggle");
    if (toggle) {
      toggle.addEventListener("click", () => {
        panelOpen = !panelOpen;
        renderJobPanel(false);
      });
    }
    const addBtn = $("laser-add-pass");
    if (addBtn) {
      addBtn.addEventListener("click", () => {
        if (passRows.length >= 8) {
          hooks.toast("Up to 8 pass groups in one job.", "info");
          return;
        }
        const nextKind = passRows.length === 1 && passRows[0].kind === "hatch" ? "contour" : "hatch";
        passRows.push(defaultPass(nextKind, passRows.length + 1));
        panelOpen = true;
        renderJobPanel(true);
        hooks.onPassesChange();
      });
    }
    const resetBtn = $("laser-reset");
    if (resetBtn) {
      resetBtn.addEventListener("click", () => {
        const m = materials.find((x) => x.name === loadedMaterialName);
        if (m) {
          loadMaterial(m);
          hooks.onPassesChange();
        }
      });
    }
    const updatePresetBtn = $("laser-update-preset");
    if (updatePresetBtn) {
      updatePresetBtn.addEventListener("click", updateActivePreset);
    }
    const savePresetBtn = $("laser-save-preset");
    if (savePresetBtn) {
      savePresetBtn.addEventListener("click", (e) => {
        const m = materials.find((x) => x.name === loadedMaterialName);
        openPresetDialog({
          mode: "new",
          displayName: m ? `${m.display_name} custom` : "My preset",
          surface: (m && (m.surface || m.name)) || "aluminium",
          note: "",
          calibrated: false,
          passes: expandRows(passRows),
          opener: e.currentTarget,
        });
      });
    }
    const newPresetBtn = $("preset-new-btn");
    if (newPresetBtn) {
      newPresetBtn.addEventListener("click", (e) => {
        openPresetDialog({
          mode: "new",
          displayName: "",
          surface: "steel",
          note: "",
          calibrated: false,
          passes: [defaultPass("hatch", 1)],
          opener: e.currentTarget,
        });
      });
    }
    const dlgAdd = $("preset-add-pass");
    if (dlgAdd) {
      dlgAdd.addEventListener("click", () => {
        if (dialogPasses.length >= 8) return;
        const nextKind = dialogPasses.length === 1 && dialogPasses[0].kind === "hatch" ? "contour" : "hatch";
        dialogPasses.push(defaultPass(nextKind, dialogPasses.length + 1));
        renderDialogPasses(true);
      });
    }
    const dlgSurface = $("preset-surface");
    if (dlgSurface) {
      dlgSurface.addEventListener("change", () => {
        surfaceTouched = true;
        updateSurfaceSwatch();
      });
    }
    const dlgName = $("preset-name");
    if (dlgName) {
      dlgName.addEventListener("input", () => {
        if (dialogMode !== "new" || surfaceTouched) return;
        const guessed = guessSurfaceFromName(dlgName.value);
        const sel = $("preset-surface");
        if (guessed && sel && sel.value !== guessed) {
          sel.value = guessed;
          updateSurfaceSwatch();
        }
      });
    }
    const dlgSave = $("preset-save");
    if (dlgSave) dlgSave.addEventListener("click", submitPresetDialog);
    const dlgClose = $("preset-close");
    if (dlgClose) dlgClose.addEventListener("click", closePresetDialog);
    const dlgCancel = $("preset-cancel");
    if (dlgCancel) dlgCancel.addEventListener("click", closePresetDialog);
  }

  return {
    init(nextHooks) {
      hooks = { ...hooks, ...nextHooks };
      passRows = [defaultPass("hatch", 1)];
      presetSnapshot = JSON.stringify(expandRows(passRows));
      bindOnce();
      renderJobPanel(true);
    },
    setContext(ctx) {
      if (ctx.limits && Object.keys(ctx.limits).length) limits = { ...limits, ...ctx.limits };
      if (Array.isArray(ctx.materials)) {
        materials = ctx.materials;
        if (!loadedMaterialName && materials.length) {
          loadMaterial(materials[0]);
        } else if (loadedMaterialName && !isCustomized()) {
          const same = materials.find((m) => m.name === loadedMaterialName);
          if (same) {
            const nextSnap = JSON.stringify(expandRows(rowsFromBackendPasses(same.passes)));
            if (nextSnap !== presetSnapshot) loadMaterial(same);
          }
        }
        renderPresetsManager();
      }
      renderJobPanel(false);
    },
    loadMaterial,
    expandedPasses() {
      return expandRows(passRows);
    },
    isCustomized,
    hasLimitError() {
      return Boolean(analyzePasses(expandRows(passRows)).error);
    },
    limitError() {
      return analyzePasses(expandRows(passRows)).error;
    },
    summaryText,
    renderPresetsManager,
  };
})();
